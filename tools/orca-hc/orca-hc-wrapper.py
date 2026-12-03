#!/usr/bin/env python3
"""Run recognized local Orca terminal launches in a disposable hc session."""

from contextlib import closing
import errno
import filecmp
import json
import os
from pathlib import Path
import re
import secrets
import select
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
}


class WrapperError(Exception):
    pass


def diagnostic(message):
    try:
        os.write(2, f"orca-hc-wrapper: {message}\n".encode())
    except OSError:
        pass  # The original PTY can already be closed during cleanup.


def is_interactive(agent, args):
    prompt = False
    resume = False
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            return not prompt and len(args) - index <= 1
        if agent == "codex" and arg == "resume" and not (prompt or resume):
            resume = True
            continue
        if resume and (arg in {"--last", "--all"} or SESSION_ID.fullmatch(arg)):
            continue
        if agent == "claude" and arg in {"--resume", "-r"}:
            if index < len(args) and SESSION_ID.fullmatch(args[index]):
                index += 1
            elif index < len(args) and not args[index].startswith("-"):
                return False
            continue
        flag, equals, _ = arg.partition("=")
        if arg in FLAGS[agent]:
            continue
        if flag in VALUES[agent] or (agent == "claude" and flag == "--resume" and equals):
            if not equals:
                if index == len(args) or args[index].startswith("-"):
                    return False
                index += 1
            continue
        if arg.startswith("-") or prompt or (arg and not any(c.isspace() for c in arg)):
            return False
        prompt = True
    return True


def foreground_orca_tty():
    if sys.platform != "darwin" or not os.environb.get(b"ORCA_TERMINAL_HANDLE"):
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


def resolve_agent(agent):
    excluded = {identity(path) for path in (
        SCRIPT, ROOT / "hc", ROOT / "attach/claude", ROOT / "attach/codex",
    )}
    dirs = [ROOT / "agents", *(Path(p) for p in os.get_exec_path() if p.startswith("/"))]
    for directory in dirs:
        candidate = directory / agent
        if executable(candidate) and identity(candidate) not in excluded:
            return candidate
    raise WrapperError(f"cannot find a real {agent}; configure agents/{agent} or an absolute PATH entry")


def without_orca():
    return {key: value for key, value in os.environb.items() if not key.startswith(b"ORCA_")}


def launch_data(real, args):
    fields = [os.fsencode(real), *(os.fsencode(arg) for arg in args)]
    env = [key + b"=" + value for key, value in os.environb.items() if key in ORCA_KEYS]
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
    env = without_orca()
    for entry in entries:
        key, equals, value = entry.partition(b"=")
        if not equals or key not in ORCA_KEYS:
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
    env = without_orca()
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


def attach_agent(agent, real, args):
    hc = ROOT / "hc"
    attach = ROOT / "attach" / agent
    if not executable(hc) or attach.is_symlink() or not executable(attach):
        raise WrapperError(f"install hc and its hard link or copy attach/{agent}")
    if identity(hc) != identity(attach) and not filecmp.cmp(hc, attach, shallow=False):
        raise WrapperError(f"refresh attach/{agent} after updating hc")
    name = "orca-" + secrets.token_hex(12)
    directory = Path(tempfile.gettempdir()).resolve() / name
    contents = launch_data(real, args)
    env = without_orca()
    address = None
    try:
        started = hc_call(hc, env, "run", "--bg", "--rm", "--name", name, "--no-parent",
                          "--no-notify", "--label", f"orca-wrapper={name}", "--",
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


def main():
    agent = Path(sys.argv[0]).name
    args = sys.argv[1:]
    try:
        if agent == SCRIPT.name and len(args) == 3 and args[0] == "--launch":
            if not args[2].isascii() or not args[2].isdigit() or len(args[2]) > 10:
                raise WrapperError("handoff frontend PID is invalid")
            launch_from_hc(Path(args[1]), int(args[2]))
        elif agent in FLAGS:
            real = resolve_agent(agent)
            if foreground_orca_tty() and is_interactive(agent, args):
                attach_agent(agent, real, args)
            else:
                os.execv(real, [str(real), *args])
        else:
            raise WrapperError("invoke through the installed claude or codex symlink")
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
