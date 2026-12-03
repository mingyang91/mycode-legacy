#!/usr/bin/env python3
"""Run recognized local Orca terminal launches in a disposable hc session."""

import argparse
from contextlib import closing, contextmanager
import errno
import fcntl
import filecmp
import json
import os
from pathlib import Path
import re
import secrets
import select
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import syslog
import tempfile
import time


SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parent
HARD_LIMIT = 1024 * 1024
HC_TIMEOUT = 10
ADDRESS = re.compile(r"t[0-9a-z]{1,24}")
NAME = re.compile(r"orca-[0-9a-f]{24}")
SESSION_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
TERMINAL_HANDLE = re.compile("term_" + SESSION_ID.pattern)
DISPATCH_ID = re.compile(r"ctx_[0-9a-f]{12}")
HERDR_SPACE_ID = re.compile(rb"sp[0-9a-f]{32}")
HERDR_SPACE_FILE = "herdr-space"
STATE = ROOT / ".worker-state"
BOT_LABEL = "orca-bot"
ANCHOR_TAB = "Space anchor (keep open)"
WORKER_ENTRY = "orca-hc-worker-start"
# Darwin's <sys/un.h> exposes these options to C, but Python does not export them.
SOL_LOCAL = 0
LOCAL_PEERPID = 2

# Orca's terminal identity, CLI routing, and terminal agent hooks.
ORCA_KEYS = frozenset(b"""
    ORCA_TERMINAL_HANDLE ORCA_PANE_KEY ORCA_TAB_ID ORCA_WORKSPACE_ID ORCA_WORKTREE_ID
    ORCA_CLI_BIN_DIR ORCA_CLI_COMMAND ORCA_USER_DATA_PATH
    ORCA_AGENT_PANE ORCA_AGENT_LAUNCH ORCA_AGENT_LAUNCH_TOKEN
    ORCA_AGENT_SESSION_ID ORCA_AGENT_SESSION_SPAWN_TOKEN ORCA_STRUCTURED_SESSION
    ORCA_AGENT_HOOK_ENDPOINT ORCA_AGENT_HOOK_ENV ORCA_AGENT_HOOK_PORT
    ORCA_AGENT_HOOK_TOKEN ORCA_AGENT_HOOK_TRANSPORT ORCA_AGENT_HOOK_VERSION
    ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR ORCA_CLAUDE_HOOK_PLUGIN_DIR
    ORCA_CLAUDE_AGENT_STATUS_SETTINGS ORCA_CLAUDE_CONFIG_DIR
""".split())

# Orca's managed config paths and startup inputs belong to the agent process.
PI_KEYS = frozenset(b"PI_CODING_AGENT_DIR PI_CODING_AGENT_SESSION_DIR PI_PROGRAM_STATUS".split())
XDG_KEYS = frozenset(b"XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_CACHE_HOME".split())
INLINE_OPENCODE_CONFIG = {b"OPENCODE_AUTH_CONTENT", b"OPENCODE_CONFIG_CONTENT"}
AGENT_KEYS = {
    "pi": PI_KEYS | frozenset(b"""
        ORCA_PI_CODING_AGENT_DIR ORCA_PI_SOURCE_AGENT_DIR ORCA_PI_PREFILL
        ORCA_PI_MCP_SERVERS
    """.split()),
    "omp": PI_KEYS | frozenset(b"""
        OMP_PROFILE ORCA_OMP_CODING_AGENT_DIR ORCA_OMP_SOURCE_AGENT_DIR
        ORCA_OMP_PREFILL ORCA_OMP_STATUS_EXTENSION
    """.split()),
    "opencode2": XDG_KEYS | frozenset(b"""
        OPENCODE_CONFIG_DIR OPENCODE_CONFIG OPENCODE_DB
        ORCA_OPENCODE_AGENT ORCA_OPENCODE_CONFIG_DIR ORCA_OPENCODE_SOURCE_CONFIG_DIR
        ORCA_OPENCODE_PLUGIN_API ORCA_OPENCODE_STARTUP_PROMPT_NONCE ORCA_DATA_ACCOUNT_ID
    """.split()),
}
HANDOFF_KEYS = ORCA_KEYS.union(*AGENT_KEYS.values())
AGENT_ONLY_KEYS = (HANDOFF_KEYS - ORCA_KEYS - XDG_KEYS) | INLINE_OPENCODE_CONFIG

# Recognize the terminal launcher shapes and a small set of common TUI options.
# Unknown flags, optional/variadic syntax, and subcommands fall through to the CLI.
FLAGS = {
    "claude": set("""
        --allow-dangerously-skip-permissions --dangerously-skip-permissions
        --bare --brief -c --continue --fork-session --ide --no-chrome
        --strict-mcp-config --verbose
    """.split()),
    "codex": set("""
        --approve-for-me --dangerously-bypass-approvals-and-sandbox
        --dangerously-bypass-hook-trust --no-alt-screen --no-daemon --not-so-yolo
        --oss --search --strict-config --worktree --yolo
    """.split()),
    "pi": set("""
        -a --approve -c --continue -r --resume --no-session --offline --no-extensions
        --no-skills --no-prompt-templates --no-themes --no-context-files
    """.split()),
    "omp": set("""
        -c --continue --no-session --offline --no-extensions --no-skills
        --no-rules --no-context-files
    """.split()),
    "opencode2": {"--standalone", "--auto", "-c", "--continue"},
}
VALUES = {
    "claude": set("""
        --agent --agents --append-system-prompt --effort --fallback-model --model
        -n --name --permission-mode --plugin-dir --plugin-url --session-id
        --setting-sources --settings --system-prompt
    """.split()),
    "codex": set("""
        -a --ask-for-approval -c --config -C --cd --add-dir --disable --enable
        --local-provider -m --model -p --profile -s --sandbox
    """.split()),
    "pi": set("""
        --provider --model --thinking --session --session-id --session-dir
        -e --extension
    """.split()),
    "omp": set("""
        --provider --model --thinking --session --session-dir --profile
        --approval-mode --config -e --extension --plugin-dir
    """.split()),
    "opencode2": {"-s", "--session", "--prompt", "--server"},
}
WORKER_APPROVAL = {
    "claude": "--dangerously-skip-permissions",
    "codex": "--dangerously-bypass-approvals-and-sandbox",
    "pi": "--approve",
    "omp": "--auto-approve",
    "opencode2": "--auto",
}
WORKER_APPROVAL_ALIASES = {"codex": {"--yolo"}, "pi": {"-a"}, "omp": {"--yolo"}}
WORKER_APPROVAL_CONFLICTS = {
    "claude": {"--permission-mode"},
    "codex": {"-a", "--ask-for-approval", "-s", "--sandbox", "--approve-for-me", "--not-so-yolo"},
    "pi": {"--no-approve", "-na"},
    "omp": {"--approval-mode"},
}


class WrapperError(Exception):
    pass


def diagnostic(message):
    try:
        os.write(2, f"orca-hc-wrapper: {message}\n".encode())
    except OSError:
        pass  # The original PTY can already be closed during cleanup.


def interactive_flags(agent, args, *, worker=False):
    options = []
    switches = FLAGS[agent]
    if worker:
        switches = switches | {WORKER_APPROVAL[agent]} | WORKER_APPROVAL_ALIASES.get(agent, set())
        if agent == "pi":
            switches |= WORKER_APPROVAL_CONFLICTS[agent]
    prompt = False
    resume = False
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            if agent == "opencode2" or (agent in ("pi", "omp") and any(
                    value.startswith("-") for value in args[index:])):
                return None
            return options if not prompt and len(args) - index <= 1 else None
        if agent == "codex" and arg == "resume" and not (prompt or resume):
            resume = True
            continue
        if resume and (arg in {"--last", "--all"} or SESSION_ID.fullmatch(arg)):
            continue
        if agent == "claude" and arg in {"--resume", "-r"}:
            if index < len(args) and SESSION_ID.fullmatch(args[index]):
                index += 1
            elif index < len(args) and not args[index].startswith("-"):
                return None
            continue
        flag, equals, value = arg.partition("=")
        if arg in switches:
            options.append(arg)
            continue
        if agent in ("pi", "omp") and flag == "--mode":
            if equals:
                if value != "text":
                    return None
            elif index < len(args) and args[index] == "text":
                index += 1
            else:
                return None
            continue
        if flag in VALUES[agent] or (agent == "claude" and flag == "--resume" and equals):
            if not equals:
                if index == len(args) or args[index].startswith("-"):
                    return None
                index += 1
            options.append(flag)
            continue
        if (agent == "opencode2" or arg.startswith("-") or prompt
                or (arg and not any(c.isspace() for c in arg))):
            return None
        prompt = True
    return options


def worker_approval_args(agent, flags):
    default = WORKER_APPROVAL[agent]
    conflicts = WORKER_APPROVAL_CONFLICTS.get(agent, set())
    for flag in flags:
        if flag in conflicts:
            raise WrapperError(f"{flag} conflicts with the v2 worker default {default}")
    accepted = {default} | WORKER_APPROVAL_ALIASES.get(agent, set())
    count = sum(flag in accepted for flag in flags)
    if count > 1:
        raise WrapperError(f"specify the v2 worker approval flag {default} at most once")
    return [] if count else [default]


def foreground_orca_tty():
    if sys.platform != "darwin" or not os.environb.get(b"ORCA_TERMINAL_HANDLE"):
        return False
    if os.environb.get(b"ORCA_STRUCTURED_SESSION"):
        return False
    try:
        return (all(os.isatty(fd) for fd in range(3))
                and len({os.ttyname(fd) for fd in range(3)}) == 1
                and os.tcgetpgrp(0) == os.getpgrp())
    except OSError:
        return False


def executable(path):
    return path.is_file() and os.access(path, os.X_OK)


def identity(path):
    try:
        info = path.stat()
        return info.st_dev, info.st_ino
    except OSError:
        return None


def bounded_stdout(process, limit):
    deadline = time.monotonic() + HC_TIMEOUT
    output = bytearray()
    try:
        while len(output) < limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                return None
            chunk = os.read(process.stdout.fileno(), limit - len(output))
            if not chunk:
                if process.wait(timeout=max(0, deadline - time.monotonic())) == 0:
                    return bytes(output)
                return None
            output.extend(chunk)
    except subprocess.TimeoutExpired:
        return None
    finally:
        if process.poll() is None:
            process.kill()
    return None


def opencode_major_two(candidate):
    with subprocess.Popen([candidate, "--version"], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        output = bounded_stdout(process, 256)
    version = rb"(?:opencode v?)?2\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]+)?"
    return output is not None and bool(re.fullmatch(version, output.strip()))


def resolve_agent(agent):
    excluded = {identity(path) for path in (SCRIPT, ROOT / "hc", *(ROOT / "attach" / a for a in FLAGS))}
    if agent == "opencode2":
        candidate = (ROOT / "agents" / agent).resolve()
        if executable(candidate) and identity(candidate) not in excluded and opencode_major_two(candidate):
            return candidate
        raise WrapperError("configure agents/opencode2 with the absolute path to a verified OpenCode 2 executable")
    dirs = [ROOT / "agents", *(Path(p) for p in os.get_exec_path() if p.startswith("/"))]
    for directory in dirs:
        candidate = directory / agent
        if executable(candidate) and identity(candidate) not in excluded:
            return candidate
    raise WrapperError(f"cannot find a real {agent}; configure agents/{agent} or an absolute PATH entry")


def without_orca():
    return {key: value for key, value in os.environb.items() if not key.startswith(b"ORCA_")}


def hc_environment():
    return {key: value for key, value in without_orca().items() if key not in AGENT_ONLY_KEYS}


def launch_data(agent, real, args):
    fields = [os.fsencode(real), *(os.fsencode(arg) for arg in args)]
    keys = ORCA_KEYS | AGENT_KEYS.get(agent, frozenset())
    env = [key + b"=" + value for key, value in os.environb.items() if key in keys]
    contents = b"\0".join([str(len(fields)).encode(), *fields, *env, b""])
    if len(contents) > HARD_LIMIT:
        raise WrapperError("launch data exceeds the handoff size limit")
    return contents


def launch_agent(contents):
    if len(contents) > HARD_LIMIT or not contents.endswith(b"\0"):
        raise WrapperError("handoff data is incomplete")
    count, *fields = contents[:-1].split(b"\0")
    if not count.isdigit() or len(count) > 7 or not 1 <= int(count) <= len(fields):
        raise WrapperError("handoff argument count is invalid")
    argv, entries = fields[:int(count)], fields[int(count):]
    if not os.path.isabs(argv[0]):
        raise WrapperError("handoff agent path is invalid")
    env = hc_environment()
    for entry in entries:
        key, equals, value = entry.partition(b"=")
        if not equals or key not in HANDOFF_KEYS:
            raise WrapperError("handoff environment name is invalid")
        env[key] = value
    cli_dir = env.get(b"ORCA_CLI_BIN_DIR")
    if cli_dir and os.path.isabs(cli_dir) and b":" not in cli_dir:
        path_value = env.get(b"PATH", os.fsencode(os.defpath))
        if cli_dir not in path_value.split(b":"):
            env[b"PATH"] = cli_dir + b":" + path_value
    os.execve(argv[0], argv, env)


def hc_call(hc, env, *args):
    try:
        result = subprocess.run([hc, args[0], "--json", *args[1:]], env=env,
                                stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=HC_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise WrapperError(f"hc {args[0]} timed out") from None
    try:
        data = json.loads(result.stdout if result.returncode == 0 else result.stderr)
    except (ValueError, RecursionError):
        data = None
    if result.returncode == 3 and isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict) and error.get("kind") == "not_found":
            return None
    if result.returncode != 0 or not isinstance(data, dict):
        raise WrapperError(f"hc {args[0]} failed (exit {result.returncode})")
    return data


def validate_herdr_space(value):
    if not HERDR_SPACE_ID.fullmatch(value):
        raise WrapperError("Herdr space ID must be sp followed by 32 lowercase hexadecimal digits")
    return value.decode("ascii")


def local_space_id(value):
    return isinstance(value, str) and HERDR_SPACE_ID.fullmatch(os.fsencode(value)) is not None


def configured_herdr_space(override):
    if override is not None:
        return validate_herdr_space(os.fsencode(override))
    try:
        with (ROOT / HERDR_SPACE_FILE).open("rb") as config:
            return validate_herdr_space(config.read(36).removesuffix(b"\n"))
    except FileNotFoundError:
        return None


def require_herdr_space(hc, env, space):
    # Herdr can create an unnamed space for a stale label. Read the layout
    # from the same hc daemon before publishing a terminal with that label.
    request = b'{"jsonrpc":"2.0","id":1,"method":"doc.get","params":{"name":"herdr-app"}}\n'
    with subprocess.Popen([hc, "connect"], env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        with process.stdin as channel:
            channel.write(request)
        output = bounded_stdout(process, HARD_LIMIT + 4096)
    try:
        reply = json.loads(output) if output is not None else None
    except (ValueError, RecursionError):
        reply = None
    result = reply.get("result") if isinstance(reply, dict) and reply.get("id") == 1 else None
    if not isinstance(result, dict) or "value" not in result:
        raise WrapperError("could not read the Herdr layout from this hc daemon")
    value = result["value"]
    spaces = value.get("spaces", []) if isinstance(value, dict) else []
    if not isinstance(spaces, list) or not any(isinstance(item, dict) and item.get("id") == space
                                               for item in spaces):
        raise WrapperError("Herdr space is missing from this hc daemon's layout")


def owned_address(data, name):
    address = data.get("address")
    if data.get("name") != name or not isinstance(address, str) or not ADDRESS.fullmatch(address):
        raise WrapperError("hc returned an unexpected session identity")
    return address


def verify_session(current, name, address):
    found = owned_address(current, name)
    labels = current.get("labels")
    if (not isinstance(labels, dict) or labels.get("orca-wrapper") != name
            or (address is not None and found != address)):
        raise WrapperError("hc session ownership could not be verified")


def cleanup_session(hc, env, name, address):
    current = hc_call(hc, env, "get", name)
    if current is None:
        return
    verify_session(current, name, address)
    if current.get("state") == "live":
        hc_call(hc, env, "kill", name)
    hc_call(hc, env, "rm", name)


def read_state(path):
    try:
        with path.open("rb") as stream:
            raw = stream.read(HARD_LIMIT + 1)
    except FileNotFoundError:
        return None
    try:
        data = json.loads(raw) if len(raw) <= HARD_LIMIT else None
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise WrapperError(f"invalid local state file {path.name}")
    return data


def write_state(path, data):
    STATE.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE, delete=False) as stream:
        staging = Path(stream.name)
        try:
            json.dump(data, stream)
            stream.close()
            staging.replace(path)
        finally:
            staging.unlink(missing_ok=True)


@contextmanager
def state_lock(name):
    STATE.mkdir(mode=0o700, exist_ok=True)
    with (STATE / name).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def herdr_app_call(app, *args):
    with subprocess.Popen([app, *args], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        raw = bounded_stdout(process, HARD_LIMIT)
    try:
        result = json.loads(raw) if raw is not None else None
    except (ValueError, RecursionError):
        result = None
    if not isinstance(result, dict) or "error" in result:
        raise WrapperError(f"Herdr.app {args[0]} did not confirm the request")
    return result


def bot_space(bot):
    app = shutil.which("herdr-app") or Path.home() / ".local/bin/herdr-app"
    registry = STATE / "bot-spaces.json"
    with state_lock("bot-spaces.lock"):
        bindings = read_state(registry) or {}
        rows = herdr_app_call(app, "ls").get("spaces")
        if not isinstance(rows, list):
            raise WrapperError("Herdr.app did not return its space list")
        candidates = [item["id"] for item in rows if isinstance(item, dict)
                      and item.get("name") == bot["name"] and item.get("machine") is None
                      and local_space_id(item.get("id"))]
        old = bindings.get(bot["id"])
        if old in candidates:
            return old
        if len(candidates) > 1:
            raise WrapperError("multiple local Herdr spaces share the bot name; use --herdr-space")
        if candidates:
            space = candidates[0]
            if any(key != bot["id"] and value == space for key, value in bindings.items()):
                raise WrapperError("the matching Herdr space is bound to a different bot; use --herdr-space")
        else:
            options = {"name": bot["name"], "machine": "", "focus": False, "folder": str(Path.home()),
                       "tab": ANCHOR_TAB, "argv": ["/bin/sh", "-i"]}
            space = herdr_app_call(app, "do", "space.new", json.dumps(options)).get("space")
            if not local_space_id(space):
                raise WrapperError("Herdr.app did not return the new local space ID")
        bindings[bot["id"]] = space
        write_state(registry, bindings)
        return space


def peer_pid(connection):
    return connection.getsockopt(SOL_LOCAL, LOCAL_PEERPID)


def exit_event(pid):
    return select.kevent(pid, filter=select.KQ_FILTER_PROC,
                         flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                         fflags=select.KQ_NOTE_EXIT)


def accept_frontend(directory, frontend):
    endpoint = directory / "socket"
    old_umask = os.umask(0o077)
    try:
        os.mkdir(directory, 0o700)
    finally:
        os.umask(old_umask)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            old_umask = os.umask(0o177)
            try:
                listener.bind(str(endpoint))
            finally:
                os.umask(old_umask)
            listener.listen(1)
            listener.settimeout(HC_TIMEOUT)
            with closing(select.kqueue()) as queue:
                incoming = select.kevent(listener.fileno(), filter=select.KQ_FILTER_READ,
                                         flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT)
                events = queue.control([exit_event(frontend), incoming], 2, HC_TIMEOUT)
                if not events or any(event.filter == select.KQ_FILTER_PROC for event in events):
                    raise WrapperError("frontend did not connect before exiting or timing out")
            connection, _ = listener.accept()
    finally:
        endpoint.unlink(missing_ok=True)
        directory.rmdir()
    if peer_pid(connection) != frontend:
        connection.close()
        raise WrapperError("handoff frontend identity could not be verified")
    connection.settimeout(HC_TIMEOUT)
    return connection


def error_detail(error):
    if isinstance(error, WrapperError):
        return str(error)
    if isinstance(error, TimeoutError):
        return "launch handoff timed out"
    return f"OS error {error.errno}"


def watch_frontend(connection, frontend, delivery, hc, env, name, address):
    syslog.openlog("orca-hc-wrapper", syslog.LOG_PID)
    try:
        with closing(select.kqueue()) as queue:
            # The connected peer must answer after registration. This rules out
            # a recycled PID, while kqueue follows the frontend across exec.
            queue.control([exit_event(frontend)], 0)
            with connection, os.fdopen(delivery, "wb") as agent:
                connection.sendall(address.encode() + b"\n")
                with connection.makefile("rb") as wire:
                    contents = wire.read(HARD_LIMIT + 1)
                if not contents or len(contents) > HARD_LIMIT:
                    raise WrapperError("launch handoff was empty or too large")
                agent.write(contents)
                agent.flush()
                del contents
                connection.sendall(b"+")
            queue.control(None, 1)
    except (WrapperError, OSError) as error:
        syslog.syslog(syslog.LOG_ERR, f"{name} ({address}): {error_detail(error)}")
    finally:
        try:
            cleanup_session(hc, env, name, address)
        except (WrapperError, OSError) as error:
            syslog.syslog(syslog.LOG_ERR, f"{name} ({address}): cleanup failed: {error_detail(error)}")


def launch_from_hc(directory, frontend):
    name = directory.name
    address = os.environ.get("HC_TERMINAL_ID", "")
    if (not directory.is_absolute() or not NAME.fullmatch(name)
            or frontend <= 0 or not ADDRESS.fullmatch(address)):
        raise WrapperError("hc bootstrap identity is invalid")
    env = hc_environment()
    if not env.get(b"HC_TERMINAL_SOCKET"):
        raise WrapperError("hc bootstrap did not receive its daemon socket")
    env[b"HC_SOCKET"] = env[b"HC_TERMINAL_SOCKET"]

    with accept_frontend(directory, frontend) as connection:
        read_fd, write_fd = os.pipe()
        child = os.fork()
        if child == 0:
            try:
                os.close(read_fd)
                os.setsid()
                # Reparent the watcher away from both terminal process trees.
                if os.fork() == 0:
                    with open(os.devnull, "r+b") as null:
                        for fd in range(3):
                            os.dup2(null.fileno(), fd)
                    watch_frontend(connection, frontend, write_fd, ROOT / "hc", env, name, address)
            finally:
                os._exit(0)
        os.close(write_fd)
    os.waitpid(child, 0)
    with os.fdopen(read_fd, "rb") as stream:
        launch_agent(stream.read(HARD_LIMIT + 1))


def send_launch(directory, bootstrap, address, contents):
    endpoint = directory / "socket"
    deadline = time.monotonic() + HC_TIMEOUT
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(HC_TIMEOUT)
        while True:
            try:
                info = endpoint.lstat()
                if (not stat.S_ISSOCK(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                        or info.st_uid != os.getuid()):
                    raise WrapperError("handoff socket permissions are invalid")
                connection.connect(str(endpoint))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                if time.monotonic() >= deadline:
                    raise WrapperError("hc bootstrap did not open its launch socket") from None
                time.sleep(0.025)
        if peer_pid(connection) != bootstrap:
            raise WrapperError("handoff bootstrap identity could not be verified")
        with connection.makefile("rb") as wire:
            if wire.readline(32) != address.encode() + b"\n":
                raise WrapperError("hc watcher did not confirm its session address")
            connection.sendall(contents)
            connection.shutdown(socket.SHUT_WR)
            if wire.read(1) != b"+":
                raise WrapperError("hc watcher did not deliver the launch data")


def attach_agent(agent, real, args, space=None, name=None, bot=None):
    hc = ROOT / "hc"
    attach = ROOT / "attach" / agent
    if not executable(hc) or attach.is_symlink() or not executable(attach):
        raise WrapperError(f"install hc and its hard link or copy attach/{agent}")
    if identity(hc) != identity(attach) and not filecmp.cmp(hc, attach, shallow=False):
        raise WrapperError(f"refresh attach/{agent} after updating hc")
    name = name or "orca-" + secrets.token_hex(12)
    directory = Path(tempfile.gettempdir()).resolve() / name
    contents = launch_data(agent, real, args)
    env = hc_environment()
    labels = ["--label", f"orca-wrapper={name}"]
    if space is not None:
        require_herdr_space(hc, env, space)
        labels.extend(["--label", f"herdr.space={space}"])
    if bot is not None:
        labels.extend(["--label", f"{BOT_LABEL}={bot}"])
    address = None
    try:
        started = hc_call(hc, env, "run", "--bg", "--rm", "--name", name, "--no-parent",
                          "--no-notify", *labels, "--",
                          SCRIPT, "--launch", directory, str(os.getpid()))
        if started is None:
            raise WrapperError("hc run did not return a session")
        address = owned_address(started, name)
        current = hc_call(hc, env, "get", name)
        if current is None:
            raise WrapperError("hc bootstrap exited before the launch handoff")
        verify_session(current, name, address)
        bootstrap = current.get("pid")
        if type(bootstrap) is not int or bootstrap <= 0:
            raise WrapperError("hc did not return its bootstrap PID")
        send_launch(directory, bootstrap, address, contents)
    except (WrapperError, OSError) as error:
        try:
            cleanup_session(hc, env, name, address)
        except (WrapperError, OSError) as cleanup_error:
            diagnostic(f"{name}: cleanup failed: {error_detail(cleanup_error)}")
        raise WrapperError(f"{name}: {error_detail(error)}") from None
    diagnostic(f"attaching {name} ({address})")
    os.execve(attach, [str(attach), "attach", name], env)


def worker_options(args):
    parser = argparse.ArgumentParser(prog=WORKER_ENTRY, allow_abbrev=False,
                                     epilog="After --, pass the complete native interactive CLI arguments.")
    parser.add_argument("--agent", required=True, choices=FLAGS)
    parser.add_argument("--worktree", default="current", help="current or an existing local workspace selector")
    parser.add_argument("--herdr-space", help="local Herdr space ID (overrides the install's herdr-space file)")
    task = parser.add_mutually_exclusive_group(required=True)
    task.add_argument("--task")
    task.add_argument("--spec")
    task.add_argument("--spec-file")
    for option in ("task-title", "item", "run", "from", "for", "deps", "parent", "timeout-ms"):
        parser.add_argument(f"--{option}")
    for option in ("keep-open", "full", "json"):
        parser.add_argument(f"--{option}", action="store_true")
    if "--" in args:
        split = args.index("--")
        options = parser.parse_args(args[:split])
        native = args[split + 1:]
    else:
        options = parser.parse_args(args)
        native = ["--standalone"] if options.agent == "opencode2" else []
    if options.worktree in ("new-child", "new-top-level"):
        parser.error("select an existing local workspace")
    flags = interactive_flags(options.agent, native, worker=True)
    if flags is None:
        parser.error("agent arguments must select a recognized interactive TUI launch")
    worker_approval_args(options.agent, flags)
    return options, native


def orca_call(orca, args, *, read_stdin=False):
    process = subprocess.run([orca, *args, "--environment", "local", "--json"],
                             stdin=None if read_stdin else subprocess.DEVNULL, stdout=subprocess.PIPE)
    try:
        data = json.loads(process.stdout)
    except (ValueError, RecursionError):
        data = None
    return process, data if isinstance(data, dict) else {}


def report_orca(process):
    sys.stdout.buffer.write(process.stdout)
    sys.stdout.buffer.flush()
    return process.returncode if process.returncode >= 0 else 128 - process.returncode


def local_orca():
    orca = os.environ.get("ORCA_CLI_COMMAND") or shutil.which("orca")
    if not orca:
        raise WrapperError("cannot find the local Orca CLI")
    return orca


def orca_result(orca, *args):
    process, response = orca_call(orca, args)
    result = response.get("result")
    if process.returncode or response.get("ok") is not True or not isinstance(result, dict):
        raise WrapperError(f"Orca {args[0]} {args[1]} did not confirm the request")
    return result


def calling_bot(orca):
    rows = orca_result(orca, "bot", "list").get("bots")
    if not isinstance(rows, list):
        raise WrapperError("Orca did not return its bot list")
    rows = [row for row in rows if isinstance(row, dict)]
    matches = [row for row in rows if row.get("self") is True]
    if not matches:
        # A wrapper-launched terminal has its own hc identity. An arbitrary fd,
        # workspace or agent name cannot identify an Orca bot.
        address = os.environ.get("HC_TERMINAL_ID", "")
        socket_path = os.environb.get(b"HC_TERMINAL_SOCKET")
        if not ADDRESS.fullmatch(address) or not socket_path:
            return None
        env = hc_environment()
        env[b"HC_SOCKET"] = socket_path
        current = hc_call(ROOT / "hc", env, "get", address)
        if current is None or current.get("address") != address:
            return None
        name = current.get("name")
        labels = current.get("labels")
        if (not isinstance(name, str) or not NAME.fullmatch(name) or not isinstance(labels, dict)
                or labels.get("orca-wrapper") != name or not labels.get(BOT_LABEL)):
            return None
        matches = [row for row in rows if row.get("id") == labels[BOT_LABEL]]
        if not matches:
            return None
    if len(matches) != 1:
        raise WrapperError("Orca did not identify a unique calling bot")
    bot = matches[0]
    if (not isinstance(bot.get("id"), str) or not SESSION_ID.fullmatch(bot["id"])
            or not isinstance(bot.get("name"), str) or not bot["name"]):
        raise WrapperError("Orca returned an invalid bot identity")
    return bot


def owned_worker_terminal(orca, handle, name, space, keep_open, bot):
    terminal = orca_result(orca, "terminal", "show", "--terminal", handle).get("terminal")
    if not isinstance(terminal, dict) or terminal.get("handle") != handle:
        raise WrapperError("Orca did not confirm the new terminal identity")
    incarnation = terminal.get("incarnationId")
    if not isinstance(incarnation, str) or not SESSION_ID.fullmatch(incarnation):
        raise WrapperError("Orca did not confirm the new terminal incarnation")
    current = hc_call(ROOT / "hc", hc_environment(), "get", name)
    if current is None or current.get("state") != "live":
        raise WrapperError("hc did not confirm the live task session")
    verify_session(current, name, None)
    if current["labels"].get("herdr.space") != space or current["labels"].get(BOT_LABEL) != bot:
        raise WrapperError("hc did not confirm the task session labels")
    return {"terminal": handle, "incarnation": incarnation, "name": name, "address": current["address"],
            "space": space, "bot": bot, "keepOpen": keep_open}


def save_worker(receipt, ownership):
    result = receipt.get("result")
    dispatch = result.get("dispatchId") if isinstance(result, dict) else None
    if not isinstance(dispatch, str) or not DISPATCH_ID.fullmatch(dispatch):
        raise WrapperError("Orca did not return the supervised dispatch ID; no cleanup record was written")
    handle = ownership["terminal"]
    effects = result.get("effects", [])
    confirmed = result.get("terminal") == handle or (isinstance(effects, list) and any(
        isinstance(effect, dict) and effect.get("kind") == "terminal" and effect.get("role") == "agent"
        and effect.get("action") == "reused" and effect.get("id") == handle for effect in effects))
    task, run = result.get("taskId"), result.get("runId")
    if not confirmed or not all(isinstance(value, str) and value for value in (task, run)):
        raise WrapperError("Orca did not confirm the dispatch's task and terminal; no cleanup record was written")
    write_state(STATE / (dispatch + ".json"), dict(ownership, taskId=task, runId=run))


def cleanup_worker(orca, dispatch):
    path = STATE / (dispatch + ".json")
    with state_lock(dispatch + ".lock"):
        ownership = read_state(path)
        if ownership is None:
            raise WrapperError("this installation has no cleanup record for that dispatch")
        if ownership.get("keepOpen") is not False:
            raise WrapperError("this dispatch was kept open")
        handle, incarnation = ownership.get("terminal"), ownership.get("incarnation")
        name, address = ownership.get("name"), ownership.get("address")
        if not all(isinstance(value, str) and pattern.fullmatch(value) for value, pattern in
                   ((handle, TERMINAL_HANDLE), (incarnation, SESSION_ID), (name, NAME), (address, ADDRESS))):
            raise WrapperError("local cleanup record contains an invalid terminal identity")
        result = orca_result(orca, "orchestration", "worker-show", "--dispatch", dispatch, "--full")
        attempt = result.get("dispatch") or {}
        worker = result.get("worker") or {}
        resource = result.get("terminalResource") or {}
        terminal = result.get("terminal") or {}
        outcome = {"completed": "succeeded", "failed": "failed"}.get(attempt.get("status"))
        if outcome is None or worker.get("state") != outcome or not attempt.get("completedAt"):
            raise WrapperError("Orca has not confirmed a settled worker dispatch")
        endpoint = attempt.get("processIncarnation")
        if (attempt.get("id") != dispatch or attempt.get("assigneeHandle") != handle
                or attempt.get("taskId") != ownership.get("taskId") or attempt.get("runId") != ownership.get("runId")
                or not isinstance(endpoint, str) or not endpoint.endswith(":" + incarnation)
                or worker.get("dispatchId") != dispatch or worker.get("agentTerminalHandle") != handle
                or result.get("handedOnTo") or resource.get("ownershipState") != "external"
                or resource.get("retainedReason") != "external_terminal"
                or resource.get("ownerDispatchId") != dispatch or resource.get("originDispatchId") != dispatch
                or resource.get("terminalHandle") != handle
                or resource.get("endpointIncarnation") != endpoint):
            raise WrapperError("Orca no longer confirms the same external worker terminal")
        hc = ROOT / "hc"
        env = hc_environment()
        current = hc_call(hc, env, "get", name)
        if current is None and not terminal.get("connected"):
            path.unlink()
            print(json.dumps({"closed": True, "alreadyExited": True, "dispatchId": dispatch}))
            return 0
        if (terminal.get("handle") != handle or terminal.get("incarnationId") != incarnation
                or terminal.get("connected") is not True or current is None):
            raise WrapperError("could not verify the live Orca and hc terminal pair")
        verify_session(current, name, address)
        if (current["labels"].get("herdr.space") != ownership.get("space")
                or current["labels"].get(BOT_LABEL) != ownership.get("bot")):
            raise WrapperError("the live hc task labels differ from the launch record")
        closed, response = orca_call(orca, ["terminal", "close", "--terminal", handle])
        if closed.returncode or response.get("ok") is not True:
            return report_orca(closed) or 1
        deadline = time.monotonic() + HC_TIMEOUT
        while time.monotonic() < deadline:
            if hc_call(hc, env, "get", name) is None:
                path.unlink()
                return report_orca(closed)
            time.sleep(0.05)
        raise WrapperError("Orca closed the terminal but hc cleanup is still unverified")


def start_worker(args):
    if args[:1] == ["cleanup"]:
        parser = argparse.ArgumentParser(prog=WORKER_ENTRY + " cleanup", allow_abbrev=False)
        parser.add_argument("--dispatch", required=True)
        dispatch = parser.parse_args(args[1:]).dispatch
        if not DISPATCH_ID.fullmatch(dispatch):
            parser.error("invalid Orca dispatch ID")
        return cleanup_worker(local_orca(), dispatch)
    options, native = worker_options(args)
    orca = local_orca()
    entry = ROOT / "bin" / options.agent
    if not executable(entry) or identity(entry) != identity(SCRIPT):
        raise WrapperError(f"install bin/{options.agent} before starting a worker")
    space = configured_herdr_space(options.herdr_space) if options.herdr_space is not None else None
    bot = calling_bot(orca)
    if space is None:
        space = bot_space(bot) if bot is not None else configured_herdr_space(None)
    name = "orca-" + secrets.token_hex(12)
    bot_id = bot["id"] if bot is not None else None
    frontend = [str(SCRIPT), "--task-frontend", name, space or "", bot_id or "", options.agent]
    cmd = shlex.join(["exec", *frontend, *native])
    create, response = orca_call(orca, ["terminal", "create", "--worktree", options.worktree,
                                        "--title", f"hc {options.agent} task", "--command", cmd])
    if create.returncode:
        return report_orca(create)
    result = response.get("result", {})
    terminal = result.get("terminal", {}) if isinstance(result, dict) else {}
    handle = terminal.get("handle") if isinstance(terminal, dict) else None
    if not isinstance(handle, str) or not TERMINAL_HANDLE.fullmatch(handle):
        report_orca(create)
        raise WrapperError("Orca did not return a usable terminal handle")

    cleanup = True
    try:
        wait, receipt = orca_call(orca, ["terminal", "wait", "--terminal", handle,
                                         "--for", "tui-idle", "--timeout-ms", "30000"])
        if wait.returncode or receipt.get("ok") is not True:
            return report_orca(wait) or 1
        ownership = owned_worker_terminal(orca, handle, name, space, options.keep_open, bot_id) if space else None

        selection = ["orchestration", "worker-start", "--terminal", handle]
        for option, value in vars(options).items():
            if option in ("agent", "worktree", "herdr_space", "json") or value is None or value is False:
                continue
            selection.append("--" + option.replace("_", "-"))
            if value is not True:
                selection.append(value)
        cleanup = False  # A lost reply can leave Orca in custody of this terminal.
        started, receipt = orca_call(orca, selection, read_stdin=True)
        error = receipt.get("error")
        cleanup = (started.returncode != 0 and receipt.get("ok") is False
                   and isinstance(error, dict) and error.get("code") == "task_not_found")
        if started.returncode and not cleanup:
            diagnostic(f"worker start requires Orca recovery for terminal {handle}")
        if ownership is not None and receipt.get("ok") is True:
            try:
                save_worker(receipt, ownership)
            except (WrapperError, OSError) as error:
                diagnostic(f"{handle}: {error_detail(error)}")
        return report_orca(started)
    finally:
        if cleanup:
            try:
                closed, _ = orca_call(orca, ["terminal", "close", "--terminal", handle])
                if closed.returncode:
                    diagnostic(f"could not close owned Orca terminal {handle} (exit {closed.returncode})")
            except OSError as error:
                diagnostic(f"could not close owned Orca terminal {handle} (OS error {error.errno})")


def launch_cli(agent, args, space=None, name=None, bot=None, *, worker=False):
    flags = None
    if (foreground_orca_tty()
            and not (agent == "opencode2" and INLINE_OPENCODE_CONFIG.intersection(os.environb))):
        flags = interactive_flags(agent, args, worker=worker)
    if space is not None and flags is None:
        raise WrapperError("Herdr space registration requires a wrapped Orca task terminal")
    real = resolve_agent(agent)
    if flags is not None:
        approval = worker_approval_args(agent, flags) if worker else []
        attach_agent(agent, real, [*approval, *args], space, name, bot)
    else:
        os.execv(real, [str(real), *args])


def main():
    agent = Path(sys.argv[0]).name
    args = sys.argv[1:]
    try:
        if agent == SCRIPT.name and len(args) == 3 and args[0] == "--launch":
            if not args[2].isascii() or not args[2].isdigit() or len(args[2]) > 10:
                raise WrapperError("handoff frontend PID is invalid")
            launch_from_hc(Path(args[1]), int(args[2]))
        elif agent == SCRIPT.name and len(args) >= 3 and args[0] == "--space-frontend" and args[2] in FLAGS:
            launch_cli(args[2], args[3:], validate_herdr_space(os.fsencode(args[1])))
        elif agent == SCRIPT.name and len(args) >= 5 and args[0] == "--task-frontend" and args[4] in FLAGS:
            name, space, bot = args[1:4]
            if not NAME.fullmatch(name) or (bot and not SESSION_ID.fullmatch(bot)):
                raise WrapperError("invalid task frontend identity")
            space = validate_herdr_space(os.fsencode(space)) if space else None
            launch_cli(args[4], args[5:], space, name, bot or None, worker=True)
        elif agent == WORKER_ENTRY:
            return start_worker(args)
        elif agent in FLAGS:
            launch_cli(agent, args)
        else:
            raise WrapperError("invoke through an installed agent symlink")
    except WrapperError as error:
        diagnostic(str(error))
        return 1
    except OSError as error:
        diagnostic(f"could not launch {agent} (OS error {error.errno})")
        return 127 if error.errno == errno.ENOENT else 126
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
