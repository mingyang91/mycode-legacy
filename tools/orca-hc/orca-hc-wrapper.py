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
import stat
import subprocess
import sys
import tempfile
import time


SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parent
HARD_LIMIT = 1024 * 1024
HC_TIMEOUT = 10
ADDRESS = re.compile(r"t[0-9a-z]{1,24}")
SESSION_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")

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


def write_launch_file(path, real, args):
    fields = [os.fsencode(real), *(os.fsencode(arg) for arg in args)]
    env = [key + b"=" + value for key, value in os.environb.items() if key in ORCA_KEYS]
    contents = b"\0".join([str(len(fields)).encode(), *fields, *env, b""])
    if len(contents) > HARD_LIMIT:
        raise WrapperError("launch data exceeds the handoff size limit")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(contents)


def launch_agent(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        parent = path.parent.lstat()
        if (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600
                or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != 0o700
                or not stat.S_ISDIR(parent.st_mode)):
            raise WrapperError("handoff permissions are invalid")
        path.unlink()
        contents = stream.read(HARD_LIMIT + 1)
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


def cleanup_session(hc, env, name, address):
    current = hc_call(hc, env, "get", name)
    if current is None:
        return
    found = owned_address(current, name)
    labels = current.get("labels")
    if (not isinstance(labels, dict) or labels.get("orca-wrapper") != name
            or (address is not None and found != address)):
        raise WrapperError("hc session ownership could not be verified")
    if current.get("state") == "live":
        hc_call(hc, env, "kill", name)
    hc_call(hc, env, "rm", name)


def remove_handoff(path):
    path.unlink(missing_ok=True)
    try:
        path.parent.rmdir()
    except FileNotFoundError:
        pass


def supervise(parent, ready, hc, env, name, real, args):
    handoff = None
    attempted = False
    address = None
    try:
        os.setsid()
        with closing(select.kqueue()) as queue:
            # Register before startup. The kernel follows this exact process across exec.
            event = select.kevent(parent, filter=select.KQ_FILTER_PROC,
                                  flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                  fflags=select.KQ_NOTE_EXIT)
            queue.control([event], 0)
            if os.getppid() != parent:
                return
            old_umask = os.umask(0o077)
            try:
                handoff = Path(tempfile.mkdtemp(prefix="orca-hc-")).resolve() / "launch"
                write_launch_file(handoff, real, args)
            finally:
                os.umask(old_umask)
            attempted = True
            started = hc_call(hc, env, "run", "--bg", "--name", name, "--no-parent",
                              "--no-notify", "--label", f"orca-wrapper={name}", "--",
                              SCRIPT, "--launch", handoff)
            if started is None:
                raise WrapperError("hc run did not return a session")
            address = owned_address(started, name)
            deadline = time.monotonic() + HC_TIMEOUT
            while handoff.exists():
                if time.monotonic() >= deadline or queue.control(None, 1, 0.025):
                    raise WrapperError("agent did not consume its launch handoff")
            remove_handoff(handoff)
            handoff = None
            os.write(ready, address.encode())
            os.close(ready)
            ready = None
            queue.control(None, 1)
    except (WrapperError, OSError) as error:
        detail = str(error) if isinstance(error, WrapperError) else f"OS error {error.errno}"
        diagnostic(f"{name}: {detail}")
    finally:
        if handoff is not None:
            try:
                remove_handoff(handoff)
            except OSError as error:
                diagnostic(f"{name}: could not remove the private handoff (OS error {error.errno})")
        if attempted:
            try:
                cleanup_session(hc, env, name, address)
            except (WrapperError, OSError) as error:
                detail = str(error) if isinstance(error, WrapperError) else f"OS error {error.errno}"
                diagnostic(f"{name}: cleanup failed: {detail}")
        if ready is not None:
            os.close(ready)


def attach_agent(agent, real, args):
    hc = ROOT / "hc"
    attach = ROOT / "attach" / agent
    if not executable(hc) or attach.is_symlink() or not executable(attach):
        raise WrapperError(f"install hc and its hard link or copy attach/{agent}")
    if identity(hc) != identity(attach) and not filecmp.cmp(hc, attach, shallow=False):
        raise WrapperError(f"refresh attach/{agent} after updating hc")
    name = "orca-" + secrets.token_hex(12)
    env = without_orca()
    parent = os.getpid()
    read_fd, write_fd = os.pipe()
    if os.fork() == 0:
        os.close(read_fd)
        try:
            supervise(parent, write_fd, hc, env, name, real, args)
        finally:
            os._exit(0)
    os.close(write_fd)
    with os.fdopen(read_fd, "rb") as stream:
        address = stream.read(32).decode("ascii")
    if not ADDRESS.fullmatch(address):
        raise WrapperError(f"{name}: startup failed before attach")
    diagnostic(f"attaching {name} ({address})")
    os.execve(attach, [str(attach), "attach", name], env)


def main():
    agent = Path(sys.argv[0]).name
    args = sys.argv[1:]
    try:
        if agent == SCRIPT.name and len(args) == 2 and args[0] == "--launch":
            launch_agent(Path(args[1]))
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
