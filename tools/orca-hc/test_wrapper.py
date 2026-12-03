"""Direct-exec and macOS PTY tests for the Orca hc wrapper."""

import errno
import json
import os
from pathlib import Path
import pty
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


WRAPPER = Path(__file__).with_name("orca-hc-wrapper.py")
REAL_HC = os.getenv("ORCA_HC_TEST_BINARY")
REAL_ORCA = os.getenv("ORCA_HC_TEST_ORCA")
AGENTS = ("claude", "codex", "pi", "omp", "opencode2")
WORKER_ENTRY = "orca-hc-worker-start"
SPACE = "sp" + "1" * 32
OTHER_SPACE = "sp" + "2" * 32
BOT = "11111111-1111-1111-1111-111111111111"
OTHER_BOT = "22222222-2222-2222-2222-222222222222"
SYNTHETIC = b"example only \xff\nquotes ' \" dollar $ and spaces"
ATTACHING = rb"attaching (orca-[0-9a-f]{24}) \((t[0-9a-z]+)\)"

RECORD_AGENT = r'''
import json, os, sys

def value(key):
    item = os.environb.get(key)
    return None if item is None else item.hex()

if os.path.basename(sys.argv[0]) == "opencode" and sys.argv[1:] == ["--version"]:
    print("opencode v2.4.4")
    sys.exit(0)

record = dict(argv=[os.fsencode(arg).hex() for arg in sys.argv[1:]],
              spawn=value(b"ORCA_AGENT_SESSION_SPAWN_TOKEN"),
              extra=value(b"ORCA_UNRELATED"), path=value(b"PATH"),
              prefill=value(b"ORCA_PI_PREFILL"),
              config=value(b"PI_CODING_AGENT_DIR"),
              tty=[os.isatty(fd) for fd in range(3)])
if os.getenv("HC_TERMINAL_ID"):
    with open(record_path, "w") as log:
        json.dump(record, log)
print("record=" + json.dumps(record), flush=True)
if os.getenv("HC_TERMINAL_ID"):
    print("\x1b]7501;state=working:app=probe\x07", end="", flush=True)
    print("\x1b]7501;state=idle:app=probe\x07", end="", flush=True)
    print("probe ready", flush=True)
    sys.stdin.readline()
else:
    sys.exit(19)
'''

MOCK_HC = r'''
import json, os, pathlib, stat, subprocess, sys
import time

root = pathlib.Path(os.environ["FIXTURE_ROOT"])
command, *args = sys.argv[1:]
if args[0] == "--json":
    args = args[1:]
with (root / "calls").open("a") as call_log:
    call_log.write(command + "\n")
assert not any(key.startswith("ORCA_") for key in os.environ)
session = root / "session"
if command == "run":
    name = args[args.index("--name") + 1]
    data = dict(address="t9", name=name, state="live", labels={"orca-wrapper": name})
    if os.environ["FIXTURE_MODE"] == "start-fail":
        session.write_text(json.dumps(data))
        sys.exit(21)
    launch = args[args.index("--") + 1:]
    env = dict(os.environ, HC_TERMINAL_ID="t9", HC_TERMINAL_SOCKET=os.environ["HC_SOCKET"])
    with (root / "inner").open("wb") as log:
        bootstrap = subprocess.Popen(launch, stdin=subprocess.DEVNULL, stdout=log,
                                     stderr=log, env=env, start_new_session=True)
    data["pid"] = bootstrap.pid
    session.write_text(json.dumps(data))
    path = pathlib.Path(launch[-2]) / "socket"
    deadline = time.monotonic() + 5
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.025)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    (root / "private-checked").touch()
    print(json.dumps(data))
elif command == "get":
    if not session.exists():
        print('{"error":{"kind":"not_found"}}', file=sys.stderr)
        sys.exit(3)
    print(session.read_text())
elif command == "kill":
    assert args == [json.loads(session.read_text())["name"]]
    print("{}")
elif command == "rm":
    assert args == [json.loads(session.read_text())["name"]]
    session.unlink()
    print("{}")
elif command == "attach":
    assert args == [json.loads(session.read_text())["name"]]
    deadline = time.monotonic() + 5
    while b"record=" not in (root / "inner").read_bytes():
        if time.monotonic() >= deadline:
            raise AssertionError("agent did not record the launch")
        time.sleep(0.025)
    sys.exit(37)
'''


class PtyProcess:
    def __init__(self, executable, args, env, *, stderr_fd=None):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            try:
                if stderr_fd is not None:
                    os.dup2(stderr_fd, 2)
                os.execve(executable, [os.fsencode(executable), *args], env)
            finally:
                os._exit(127)
        self.output = b""
        self.exit_code = None

    def read(self, timeout=0.05):
        if select.select([self.fd], [], [], timeout)[0]:
            try:
                self.output += os.read(self.fd, 65536)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
        if self.exit_code is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.exit_code = os.waitstatus_to_exitcode(status)

    def until(self, condition):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            self.read()
            if condition():
                return
        raise AssertionError("PTY expectation timed out")

    def close(self):
        if self.exit_code is None:
            try:
                os.kill(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(self.pid, 0)
        os.close(self.fd)


class Installation(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="orca-hc-test-", dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for folder in ("bin", "attach", "agents", "private", "skip"):
            (self.root / folder).mkdir()
        self.script = self.root / WRAPPER.name
        shutil.copy2(WRAPPER, self.script)
        (self.root / "bin" / WORKER_ENTRY).symlink_to(self.script)
        record_agent = f"record_path = {str(self.root / 'record.json')!r}\n" + RECORD_AGENT
        for agent in AGENTS:
            (self.root / "bin" / agent).symlink_to(self.script)
            os.link(self.script, self.root / "skip" / agent)
            if agent == "opencode2":
                (self.root / "agents" / agent).symlink_to(self.root / "opencode")
                self.write_executable(self.root / "opencode", record_agent)
            else:
                self.write_executable(self.root / "agents" / agent, record_agent)
        self.env = {
            b"HOME": os.fsencode(self.root),
            b"PATH": os.fsencode(Path(sys.executable).parent) + b":/usr/bin:/bin",
            b"TERM": b"xterm-256color",
            b"TMPDIR": os.fsencode(self.root / "private"),
            b"HC_SOCKET": os.fsencode(self.root / "socket"),
            b"HC_RUNTIME": os.fsencode(self.root / "runtime"),
            b"XDG_CONFIG_HOME": os.fsencode(self.root / "config"),
            b"XDG_STATE_HOME": os.fsencode(self.root / "state"),
            b"XDG_DATA_HOME": os.fsencode(self.root / "data"),
            b"ORCA_TERMINAL_HANDLE": b"synthetic-terminal",
            b"ORCA_AGENT_SESSION_SPAWN_TOKEN": SYNTHETIC,
            b"ORCA_UNRELATED": b"do not transfer this synthetic value",
            b"ORCA_CLI_BIN_DIR": os.fsencode(self.root / "orca cli"),
        }

    def write_executable(self, path, source):
        path.write_text(f"#!{sys.executable}\n" + source)
        path.chmod(0o755)

    def start(self, agent, args=()):
        process = PtyProcess(self.root / "bin" / agent, args, self.env)
        self.addCleanup(process.close)
        return process

    def record(self, output):
        found = re.search(rb"record=(\{[^\r\n]*\})", output)
        self.assertIsNotNone(found)
        return json.loads(found[1])

    def assert_handoff_removed(self):
        self.assertEqual(list((self.root / "private").iterdir()), [])


class DirectTests(Installation):
    def setUp(self):
        super().setUp()
        self.write_executable(self.root / "hc", MOCK_HC)
        for agent in AGENTS:
            os.link(self.root / "hc", self.root / "attach" / agent)
        self.env[b"FIXTURE_ROOT"] = os.fsencode(self.root)
        self.env[b"FIXTURE_MODE"] = b"attach-fail"

    def assert_passthrough(self, output, args, tty):
        record = self.record(output)
        self.assertEqual(record["argv"], [arg.hex() for arg in args])
        self.assertEqual(record["spawn"], SYNTHETIC.hex())
        self.assertEqual(record["extra"], self.env[b"ORCA_UNRELATED"].hex())
        self.assertEqual(record["path"], self.env[b"PATH"].hex())
        self.assertEqual(record["tty"], [tty] * 3)
        self.assertFalse((self.root / "calls").exists())
        self.assert_handoff_removed()

    def test_piped_exec_skips_symlink_and_hard_link_aliases(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent):
                real = self.root / "agents" / agent
                destination = self.root / "real"
                destination.mkdir(exist_ok=True)
                real.rename(destination / agent)
                real.symlink_to(self.script)
                self.env[b"PATH"] = b":".join(os.fsencode(self.root / name) for name in
                                               ("bin", "skip", "attach", "real")) + b":/usr/bin:/bin"
                args = [b"--model", b"white space", b"", b"literal $'\xff"]
                result = subprocess.run([os.fsencode(self.root / "bin" / agent), *args],
                                        env=self.env, input=b"", capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 19)
                self.assert_passthrough(result.stdout, args, False)

    def test_real_pty_headless_and_ambiguous_shapes(self):
        cases = {
            "claude": [
                [b"-p", b"--input-format", b"stream-json", b"--output-format=stream-json"],
                [b"a prompt", b"--model=sonnet", b"--input-format=stream-json"],
                [b"--permission-mode", b"default", b"--print", b"", b"white space"],
                [b"--model", b"--help"], [b"-v"], [b"mcp"], [b"--future-option"],
            ],
            "codex": [
                [b"--config", b"model=exec", b"app-server"],
                [b"--config=model=app-server", b"exec", b"--json", b"", b"white space"],
                [b"--model", b"gpt-test", b"e", b"--help"],
                [b"a prompt", b"--help"], [b"-V"], [b"--future-option"], [b"future-command"],
            ],
            "pi": [
                [b"-p", b""], [b"--model=a/b", b"--print", b"a prompt"],
                [b"--mode", b"json"], [b"--mode=rpc"], [b"--mode=unknown"],
                [b"--", b"--mode=rpc"], [b"--version"], [b"auth"], [b"--future-option"], [b"--mode"],
                [b"--no-approve"], [b"-na"],
            ],
            "omp": [
                [b"-p", b""], [b"--print", b"a prompt"], [b"--mode=json"],
                [b"--mode", b"rpc"], [b"--mode=acp"], [b"--mode", b"rpc-ui"],
                [b"acp"], [b"--rpc-ui"], [b"--acp"], [b"--version"], [b"--future-option"], [b"--mode"],
            ],
            "opencode2": [
                [b"run", b"--format=json", b""], [b"serve"], [b"attach", b"http://localhost"],
                [b"acp"], [b"--standalone", b"run", b"a prompt"], [b"a directory with spaces"],
                [b"--", b"run"], [b"--help"], [b"--prompt"], [b"--future-option"],
            ],
        }
        for agent, launches in cases.items():
            for args in launches:
                with self.subTest(agent=agent, shape=args):
                    process = self.start(agent, args)
                    process.until(lambda: process.exit_code is not None)
                    self.assertEqual(process.exit_code, 19)
                    self.assert_passthrough(process.output, args, True)

    def test_tty_without_orca_identity_passes_through(self):
        del self.env[b"ORCA_TERMINAL_HANDLE"]
        process = self.start("claude")
        process.until(lambda: process.exit_code is not None)
        self.assertEqual(process.exit_code, 19)
        self.assert_passthrough(process.output, [], True)

    def test_structured_identity_passes_through_with_tty(self):
        self.env[b"ORCA_STRUCTURED_SESSION"] = b"1"
        process = self.start("pi")
        process.until(lambda: process.exit_code is not None)
        self.assertEqual(process.exit_code, 19)
        self.assert_passthrough(process.output, [], True)

    def test_new_agents_preserve_headless_argv_and_exit_status(self):
        args = [b"--", "合成 🧪".encode(), b"", b"literal $'\xff"]
        for agent in ("pi", "omp", "opencode2"):
            with self.subTest(agent=agent):
                result = subprocess.run([self.root / "bin" / agent, *args], env=self.env,
                                        input=b"", capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 19)
                self.assert_passthrough(result.stdout, args, False)

    def test_opencode2_inline_configuration_passes_through(self):
        self.env[b"OPENCODE_AUTH_CONTENT"] = b"synthetic only"
        args = [b"--standalone"]
        process = self.start("opencode2", args)
        process.until(lambda: process.exit_code is not None)
        self.assertEqual(process.exit_code, 19)
        self.assert_passthrough(process.output, args, True)

    def test_task_frontend_passthrough_preserves_native_args(self):
        name = "orca-" + "a" * 24
        args = [b"--model", b"a model", b"--", b""]
        frontend = ["--task-frontend", name, "", "", "codex"]
        run = subprocess.run([self.script, *frontend, *args], env=self.env,
                             input=b"", capture_output=True, timeout=5)
        self.assertEqual(run.returncode, 19)
        self.assert_passthrough(run.stdout, args, False)

        other_master, other_slave = pty.openpty()
        self.addCleanup(os.close, other_master)
        self.addCleanup(os.close, other_slave)
        split = PtyProcess(self.script, [*frontend, *args], self.env, stderr_fd=other_slave)
        self.addCleanup(split.close)
        split.until(lambda: split.exit_code is not None)
        self.assertEqual(split.exit_code, 19)
        self.assert_passthrough(split.output, args, True)

        for structured, native in ((True, args), (False, [b"exec", b"--json", b"probe"])):
            with self.subTest(structured=structured):
                env = self.env.copy()
                if structured:
                    env[b"ORCA_STRUCTURED_SESSION"] = b"1"
                process = PtyProcess(self.script, [*frontend, *native], env)
                self.addCleanup(process.close)
                process.until(lambda: process.exit_code is not None)
                self.assertEqual(process.exit_code, 19)
                self.assert_passthrough(process.output, native, True)

    def test_opencode2_requires_pinned_major_two_and_leaves_old_entry_untouched(self):
        pinned = self.root / "agents/opencode2"
        old = self.root / "skip/opencode"
        self.write_executable(old, 'print("1.18.32")\n')
        self.env[b"PATH"] = os.fsencode(old.parent) + b":" + self.env[b"PATH"]
        pinned.unlink()
        for version in (None, "1.18.32", "opencode v20.4.4", "2.4.4 extra", "2" * 300):
            with self.subTest(version=version):
                if version is not None:
                    self.write_executable(pinned, f'print({version!r})\n')
                run = subprocess.run([self.root / "bin/opencode2", "--version"], env=self.env,
                                     input=b"", capture_output=True, timeout=5)
                self.assertEqual(run.returncode, 1)
                self.assertIn(b"verified OpenCode 2", run.stderr)
                self.assertFalse((self.root / "calls").exists())
        old_run = subprocess.run(["opencode", "--version"], env=self.env, capture_output=True, check=True)
        self.assertEqual(old_run.stdout, b"1.18.32\n")

    def test_task_worker_preserves_selection_stdin_cwd_and_recovery(self):
        orca = self.root / "orca"
        handle = "term_11111111-1111-1111-1111-111111111111"
        self.write_executable(orca, f"handle = {handle!r}\n" + '''
import json, os, pathlib, sys
args = sys.argv[1:]
assert args[-3:] == ["--environment", "local", "--json"]
if args[:2] == ["bot", "list"]:
    print('{"ok":true,"result":{"bots":[]}}')
    sys.exit(0)
command = args[1]
with (pathlib.Path(os.environ["FIXTURE_ROOT"]) / "orca-calls").open("a") as calls:
    calls.write(json.dumps([args, os.getcwd(), sys.stdin.buffer.read().hex()]) + "\\n")
mode = os.environ["FIXTURE_MODE"]
if command == "create":
    print(json.dumps({"ok": True, "result": {"terminal": {"handle": handle}}}))
elif command == "wait" and mode == "startup":
    print('{"ok": false, "error": {"code": "timeout"}}')
    sys.exit(8)
elif command == "worker-start" and mode in ("task_not_found", "outcome_unknown"):
    print(json.dumps({"ok": False, "error": {"code": mode}}))
    sys.exit(9)
else:
    print('{"ok": true}')
''')
        self.env[b"ORCA_CLI_COMMAND"] = os.fsencode(orca)
        calls = self.root / "orca-calls"
        stdin = "本机 🧪\n'空参数'".encode()
        for mode, code, commands in (
            ("ready", 0, ["create", "wait", "worker-start"]),
            ("startup", 8, ["create", "wait", "close"]),
            ("task_not_found", 9, ["create", "wait", "worker-start", "close"]),
            ("outcome_unknown", 9, ["create", "wait", "worker-start"]),
        ):
            with self.subTest(mode=mode):
                calls.unlink(missing_ok=True)
                self.env[b"FIXTURE_MODE"] = mode.encode()
                native = ["--model", "合成/模型", "--", ""]
                if mode == "ready":
                    native[:0] = ["--approve", "-a", "--no-approve", "-na"]
                args = ["--agent", "pi", "--spec-file", "-", "--item", "42", "--worktree", "current",
                        "--keep-open", "--", *native]
                result = subprocess.run([self.root / "bin" / WORKER_ENTRY, *args], env=self.env,
                                        input=stdin, cwd=self.root, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, code)
                trace = [json.loads(line) for line in calls.read_text().splitlines()]
                self.assertEqual([args[1] for args, _, _ in trace], commands)
                for invocation, cwd, payload in trace:
                    self.assertEqual(cwd, str(self.root.resolve()))
                    if invocation[1] == "create":
                        shell = invocation[invocation.index("--command") + 1]
                        frontend = shlex.split(shell)
                        self.assertEqual(frontend[:3], ["exec", str(self.script.resolve()), "--task-frontend"])
                        self.assertRegex(frontend[3], r"^orca-[0-9a-f]{24}$")
                        self.assertEqual(frontend[4:], ["", "", "pi", *native])
                    else:
                        self.assertIn(handle, invocation)
                    if invocation[1] == "worker-start":
                        self.assertEqual(invocation[2:-3], ["--terminal", handle, "--spec-file", "-",
                                                            "--item", "42", "--keep-open"])
                        self.assertEqual(payload, stdin.hex())
                    else:
                        self.assertEqual(payload, "")

    def test_task_worker_rejects_conflicting_and_repeated_approval_options(self):
        self.env[b"ORCA_CLI_COMMAND"] = b"/orca-must-not-run"
        for agent, args, diagnostic in (
            ("claude", ["--permission-mode=plan"], "conflicts with"),
            ("codex", ["resume", "--last", "-s", "read-only"], "conflicts with"),
            ("codex", ["--yolo", "--dangerously-bypass-approvals-and-sandbox"], "at most once"),
            ("omp", ["--approval-mode", "write"], "conflicts with"),
            ("omp", ["--auto-approve", "--auto-approve"], "at most once"),
            ("opencode2", ["--auto", "--auto"], "at most once"),
        ):
            with self.subTest(agent=agent, args=args):
                result = subprocess.run([self.root / "bin" / WORKER_ENTRY, "--agent", agent,
                                         "--spec", "probe", "--", *args], env=self.env,
                                        input=b"", capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertIn(diagnostic.encode(), result.stderr)

    def test_task_worker_rejects_invalid_herdr_space_before_creating_terminal(self):
        orca = self.root / "orca"
        self.write_executable(orca, f"unexpected = {str(self.root / 'unexpected-orca')!r}\n" + '''
import sys
if sys.argv[1:3] == ["bot", "list"]:
    print('{"ok":true,"result":{"bots":[]}}')
else:
    open(unexpected, "w").close()
''')
        self.env[b"ORCA_CLI_COMMAND"] = os.fsencode(orca)
        command = [self.root / "bin" / WORKER_ENTRY, "--agent", "pi", "--spec", "probe"]
        config = self.root / "herdr-space"
        for value in ("", "local-space", f"machine/{SPACE}", f"{SPACE};invalid", "é" * 33):
            with self.subTest(flag=value):
                result = subprocess.run([*command, f"--herdr-space={value}"], env=self.env,
                                        input=b"", capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertIn(b"Herdr space ID", result.stderr)
        for value in (b"", b"\xff", f"{SPACE}\n\n".encode(), f"{SPACE}\n{OTHER_SPACE}\n".encode()):
            with self.subTest(config=value):
                config.write_bytes(value)
                result = subprocess.run(command, env=self.env, input=b"", capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertIn(b"Herdr space ID", result.stderr)
        self.assertFalse((self.root / "unexpected-orca").exists())

    def test_bot_spaces_use_official_bot_identity_and_serialize_first_launch(self):
        state = self.root / "app.json"
        log = self.root / "app-created"
        launch_log = self.root / "launches"
        app = self.root / "bin/herdr-app"
        state.write_text(json.dumps([{"id": "remote/" + SPACE, "name": "甲", "machine": "remote"},
                                     {"id": OTHER_SPACE, "name": "乙", "machine": None}]))
        self.write_executable(app, f"state, log, created = {str(state)!r}, {str(log)!r}, {SPACE!r}\n" + '''
import json, pathlib, sys, time
path = pathlib.Path(state)
rows = json.loads(path.read_text())
if sys.argv[1:] == ["ls"]:
    print(json.dumps({"spaces": rows}))
else:
    assert sys.argv[1:3] == ["do", "space.new"]
    args = json.loads(sys.argv[3])
    time.sleep(0.1)
    with open(log, "a") as trace:
        trace.write(json.dumps(args) + "\\n")
    rows.append({"id": created, "name": args["name"], "machine": None})
    path.write_text(json.dumps(rows))
    print(json.dumps({"space": created}))
''')
        orca = self.root / "orca"
        self.write_executable(orca, f"bots, log = {[(BOT, '甲'), (OTHER_BOT, '乙')]!r}, {str(launch_log)!r}\n" + '''
import json, os, shlex, sys
mode = os.environ.get("FIXTURE_BOT")
if sys.argv[1:3] == ["bot", "list"]:
    print(json.dumps({"ok": True, "result": {"bots": [dict(id=i, name=n, self=i == mode) for i,n in bots]}}))
else:
    assert sys.argv[1:3] == ["terminal", "create"]
    with open(log, "a") as trace:
        trace.write(json.dumps(shlex.split(sys.argv[sys.argv.index("--command") + 1])) + "\\n")
    sys.exit(8)
''')
        self.env[b"PATH"] = os.fsencode(app.parent) + b":" + self.env[b"PATH"]
        self.env[b"ORCA_CLI_COMMAND"] = os.fsencode(orca)
        launch = [self.root / "bin" / WORKER_ENTRY, "--agent", "pi", "--spec", "probe"]
        self.env[b"FIXTURE_BOT"] = BOT.encode()
        with subprocess.Popen(launch, env=self.env, stderr=subprocess.PIPE) as one, \
                subprocess.Popen(launch, env=self.env, stderr=subprocess.PIPE) as two:
            for process in (one, two):
                _, error = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 8, error)
        self.env[b"FIXTURE_BOT"] = OTHER_BOT.encode()
        self.assertEqual(subprocess.run(launch, env=self.env, timeout=10).returncode, 8)
        self.env.pop(b"FIXTURE_BOT")
        self.assertEqual(subprocess.run(launch, env=self.env, timeout=10).returncode, 8)
        commands = [json.loads(line) for line in launch_log.read_text().splitlines()]
        self.assertEqual([c[4:6] for c in commands[:3]], [[SPACE, BOT], [SPACE, BOT], [OTHER_SPACE, OTHER_BOT]])
        self.assertEqual(commands[3][:3], ["exec", str(self.script.resolve()), "--task-frontend"])
        self.assertEqual(commands[3][4:], ["", "", "pi"])
        created, = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(created["name"], "甲")
        self.assertIs(created["focus"], False)
        self.assertEqual(created["tab"], "Space anchor (keep open)")
        self.assertEqual(created["argv"], ["/bin/sh", "-i"])
        # A previously confirmed binding disambiguates a later duplicate.
        rows = json.loads(state.read_text())
        rows.append({"id": "sp" + "3" * 32, "name": "甲", "machine": None})
        state.write_text(json.dumps(rows))
        self.env[b"FIXTURE_BOT"] = BOT.encode()
        self.assertEqual(subprocess.run(launch, env=self.env, timeout=10).returncode, 8)
        self.assertEqual(json.loads(launch_log.read_text().splitlines()[-1])[4], SPACE)
        (self.root / ".worker-state/bot-spaces.json").unlink()
        refused = subprocess.run(launch, env=self.env, capture_output=True, timeout=10)
        self.assertEqual(refused.returncode, 1)
        self.assertIn(b"multiple local Herdr spaces", refused.stderr)
        self.assertEqual(subprocess.run([*launch, "--herdr-space", SPACE], env=self.env, timeout=10).returncode, 8)
        self.env.pop(b"FIXTURE_BOT")
        self.env[b"HC_TERMINAL_ID"] = b"t9"
        self.env[b"HC_TERMINAL_SOCKET"] = self.env[b"HC_SOCKET"]
        name = "orca-" + "9" * 24
        for owner, bot_id, expected in ((name, OTHER_BOT, OTHER_SPACE), ("unowned", OTHER_BOT, None),
                                        (name, "99999999-9999-9999-9999-999999999999", None)):
            with self.subTest(nested=owner, nested_bot=bot_id):
                (self.root / "session").write_text(json.dumps(dict(name=name, address="t9", state="live",
                                                                  labels={"orca-wrapper": owner, "orca-bot": bot_id})))
                self.assertEqual(subprocess.run(launch, env=self.env, timeout=10).returncode, 8)
                latest = json.loads(launch_log.read_text().splitlines()[-1])
                self.assertEqual(latest[4] or None, expected)

    def test_cleanup_checks_dispatch_terminal_and_hc_ownership(self):
        dispatch = "ctx_1234567890ab"
        handle = "term_11111111-1111-1111-1111-111111111111"
        incarnation = "22222222-2222-2222-2222-222222222222"
        name = "orca-" + "1" * 24
        endpoint = "worktree@@runtime:" + incarnation
        ownership = dict(terminal=handle, incarnation=incarnation, name=name, address="t9",
                         space=SPACE, bot=BOT, keepOpen=False, taskId="task_probe", runId="run_probe")
        worker = {
            "dispatch": dict(id=dispatch, status="completed", completedAt="probe date",
                             assigneeHandle=handle, processIncarnation=endpoint, taskId="task_probe", runId="run_probe"),
            "worker": dict(dispatchId=dispatch, state="succeeded", agentTerminalHandle=handle),
            "terminal": dict(handle=handle, incarnationId=incarnation, connected=True),
            "terminalResource": dict(ownershipState="external", retainedReason="external_terminal",
                                     ownerDispatchId=dispatch, originDispatchId=dispatch,
                                     terminalHandle=handle, endpointIncarnation=endpoint),
            "handedOnTo": None,
        }
        state = self.root / ".worker-state"
        state.mkdir()
        record = state / f"{dispatch}.json"
        orca = self.root / "orca"
        self.write_executable(orca, f"worker, handle = {worker!r}, {handle!r}\n" + '''
import json, os, pathlib, sys
root = pathlib.Path(os.environ["FIXTURE_ROOT"])
if sys.argv[1:3] == ["orchestration", "worker-show"]:
    mode = os.environ["FIXTURE_MODE"]
    if mode == "active":
        worker["dispatch"]["status"] = "active"
    if mode == "different owner":
        worker["terminalResource"]["ownerDispatchId"] = "other dispatch"
    if mode == "different incarnation":
        worker["terminal"]["incarnationId"] = "different terminal incarnation"
    if mode == "user kept open":
        worker["terminalResource"]["retainedReason"] = "user_requested"
    print(json.dumps({"ok": True, "result": worker}))
else:
    assert sys.argv[1:5] == ["terminal", "close", "--terminal", handle]
    (root / "closed-exact-terminal").touch()
    (root / "session").unlink()
    print('{"ok":true}')
''')
        self.env[b"ORCA_CLI_COMMAND"] = os.fsencode(orca)
        command = [self.root / "bin" / WORKER_ENTRY, "cleanup", "--dispatch", dispatch]
        for mode in ("active", "different owner", "different incarnation", "user kept open",
                     "wrong hc address", "wrong label", "launcher kept open", "settled"):
            with self.subTest(mode=mode):
                record.write_text(json.dumps(dict(ownership, keepOpen=mode == "launcher kept open")))
                address = "ta" if mode == "wrong hc address" else "t9"
                labels = {"orca-wrapper": name, "orca-bot": BOT,
                          "herdr.space": OTHER_SPACE if mode == "wrong label" else SPACE}
                (self.root / "session").write_text(json.dumps(dict(name=name, address=address,
                                                                   labels=labels, state="live")))
                self.env[b"FIXTURE_MODE"] = mode.encode()
                closed = subprocess.run(command, env=self.env, capture_output=True, timeout=10)
                eligible = mode == "settled"
                self.assertEqual(closed.returncode, 0 if eligible else 1, closed.stderr)
                self.assertEqual((self.root / "closed-exact-terminal").exists(), eligible)
                self.assertEqual(record.exists(), not eligible)

    @unittest.skipUnless(sys.platform == "darwin", "macOS attach lifecycle")
    def test_attach_failure_cleans_its_session_and_preserves_launch_bytes(self):
        args = [b"--model=exec", b"--config", b"name='a b'", b"--", b""]
        process = self.start("codex", args)
        process.until(lambda: process.exit_code is not None and not (self.root / "session").exists())
        self.assertEqual(process.exit_code, 37)
        self.assertRegex(process.output, ATTACHING)
        self.assertTrue((self.root / "private-checked").exists())
        self.assert_handoff_removed()
        record = self.record((self.root / "inner").read_bytes())
        self.assertEqual(record["argv"], [arg.hex() for arg in args])
        self.assertEqual(record["spawn"], SYNTHETIC.hex())
        self.assertIsNone(record["extra"])
        self.assertEqual(bytes.fromhex(record["path"]).split(b":")[0], self.env[b"ORCA_CLI_BIN_DIR"])
        self.assertEqual((self.root / "calls").read_text().splitlines(),
                         ["run", "get", "attach", "get", "kill", "rm"])

    @unittest.skipUnless(sys.platform == "darwin", "macOS attach lifecycle")
    def test_startup_failure_cleans_created_session_without_sending_launch_data(self):
        self.env[b"FIXTURE_MODE"] = b"start-fail"
        process = self.start("claude", [b"--permission-mode=default"])
        process.until(lambda: process.exit_code is not None)
        self.assertEqual(process.exit_code, 1)
        self.assertIn(b"hc run failed (exit 21)", process.output)
        self.assertFalse((self.root / "private-checked").exists())
        self.assertFalse((self.root / "inner").exists())
        self.assert_handoff_removed()
        self.assertFalse((self.root / "session").exists())
        self.assertEqual((self.root / "calls").read_text().splitlines(), ["run", "get", "kill", "rm"])

    @unittest.skipUnless(sys.platform == "darwin", "macOS attach lifecycle")
    def test_replaced_hc_requires_a_fresh_attach_file(self):
        hc = self.root / "hc"
        hc.unlink()
        self.write_executable(hc, "raise AssertionError('hc should not run')\n")
        process = self.start("claude")
        process.until(lambda: process.exit_code is not None)
        self.assertEqual(process.exit_code, 1)
        self.assertIn(b"refresh attach/claude", process.output)
        self.assertFalse((self.root / "calls").exists())
        self.assert_handoff_removed()


@unittest.skipUnless(sys.platform == "darwin" and REAL_HC, "set ORCA_HC_TEST_BINARY to a real hc")
class RealHcTests(Installation):
    def setUp(self):
        super().setUp()
        (self.root / "hc").symlink_to(Path(REAL_HC).resolve())
        for agent in AGENTS:
            shutil.copy2(self.root / "hc", self.root / "attach" / agent)
        self.addCleanup(self.hc, "server", "stop")

    def hc_env(self):
        return {key: val for key, val in self.env.items() if not key.startswith(b"ORCA_")}

    def hc(self, *args):
        insertion = 2 if args[0] == "server" else 1
        command = [self.root / "hc", *args[:insertion], "--json", *args[insertion:]]
        result = subprocess.run(command, stdin=subprocess.DEVNULL,
                                env=self.hc_env(), capture_output=True, timeout=10, check=True)
        return json.loads(result.stdout)

    def write_herdr_layout(self):
        layout = {"spaces": [{"id": value, "name": "probe", "tabs": []} for value in (SPACE, OTHER_SPACE)]}
        request = {"id": 1, "jsonrpc": "2.0", "method": "doc.set",
                   "params": {"name": "herdr-app", "value": layout, "version": 0}}
        response = subprocess.run([self.root / "hc", "connect"], env=self.hc_env(),
                                  input=json.dumps(request).encode() + b"\n", capture_output=True,
                                  timeout=10, check=True)
        self.assertIn("result", json.loads(response.stdout))

    def test_attached_name_idle_and_owned_cleanup(self):
        record_path = self.root / "record.json"
        other = self.hc("run", "--bg", "--name", "unrelated", "--", "/bin/sleep", "90")
        for agent, args, exit_keys in (
            ("claude", [b"--permission-mode=default", b"--model", b"sonnet", b"a \xff prompt",
                        b"--plugin-dir", b"/synthetic/plugin path"], b"\n"),
            ("codex", [b"--config=model='exec'", b"--model", b"app-server", b"--", b""], b"\x1c"),
            ("pi", [b"--mode=text", b"--model", "测试/模型".encode(), b"--", b""], b"\n"),
            ("omp", [b"--mode", b"text", b"--", "你好 🧪".encode()], b"\x1c"),
            ("opencode2", [b"--standalone", b"--prompt=", b"--session", "合成-会话".encode()], b"\n"),
        ):
            with self.subTest(agent=agent):
                self.env[b"ORCA_PI_PREFILL"] = SYNTHETIC
                self.env[b"PI_CODING_AGENT_DIR"] = b"/synthetic/a b"
                process = self.start(agent, args)
                process.until(lambda: b"probe ready" in process.output)
                match = re.search(ATTACHING, process.output)
                self.assertIsNotNone(match)
                name, address = (value.decode() for value in match.groups())
                visible = self.hc("get", name)
                self.assertEqual(visible["address"], address)
                self.assertEqual(visible["state"], "live")
                status = visible["status"]
                self.assertEqual(status["state"], "idle")
                self.assertEqual(status["app"], "probe")
                record = json.loads(record_path.read_text())
                self.assertEqual(record["argv"], [arg.hex() for arg in args])
                self.assertEqual(record["spawn"], SYNTHETIC.hex())
                self.assertIsNone(record["extra"])
                self.assertEqual(record["prefill"], SYNTHETIC.hex() if agent == "pi" else None)
                self.assertEqual(record["config"], b"/synthetic/a b".hex() if agent in ("pi", "omp") else None)
                self.assertIn(b"\x1b]7501;", process.output)
                command = subprocess.check_output(["/bin/ps", "-p", str(process.pid), "-o", "ucomm="]).strip()
                self.assertEqual(command.decode(), agent)
                self.assert_handoff_removed()
                os.write(process.fd, exit_keys)
                process.until(lambda: process.exit_code is not None)
                self.assertEqual(process.exit_code, 0)
                process.until(lambda: all(item["address"] != address for item in self.hc("ls", "--all")["terminals"]))
                self.assertEqual(self.hc("get", "unrelated")["address"], other["address"])

    def test_task_frontend_passes_native_approval_and_preserves_options(self):
        self.write_herdr_layout()
        cases = (
            ("claude", [], [b"--dangerously-skip-permissions"]),
            ("codex", [b"resume", b"--last", b"--", b"--yolo"],
             [b"--dangerously-bypass-approvals-and-sandbox"]),
            ("pi", [], []),
            ("pi", ["--model=合成/模型".encode(), b"--", b""], []),
            ("pi", [b"--approve"], []),
            ("pi", [b"-a", b"--", b""], []),
            ("pi", [b"--no-approve"], []),
            ("pi", [b"-na"], []),
            ("pi", [b"--approve", b"-a", b"--no-approve", b"-na"], []),
            ("omp", [b"--model", b"fixture/model", b"--", b"quoted ' prompt"], [b"--auto-approve"]),
            ("omp", [b"--auto-approve"], []),
            ("opencode2", [b"--standalone", b"--prompt=--auto"], [b"--auto"]),
        )
        for index, (agent, args, approval) in enumerate(cases):
            with self.subTest(agent=agent, args=args):
                name = "orca-" + f"{index:024x}"
                space = SPACE if agent == "opencode2" else ""
                frontend = ["--task-frontend", name, space, "", agent]
                process = PtyProcess(self.script, [*frontend, *args], self.env)
                self.addCleanup(process.close)
                process.until(lambda: b"probe ready" in process.output)
                record = json.loads((self.root / "record.json").read_text())
                self.assertEqual(record["argv"], [arg.hex() for arg in approval + args])
                self.assertEqual(self.hc("get", name)["labels"].get("herdr.space"), space or None)
                os.write(process.fd, b"\x1c")
                process.until(lambda: process.exit_code is not None)
                process.until(lambda: not self.hc("ls", "--all")["terminals"])
                self.assert_handoff_removed()

    def orca(self, *args):
        result = subprocess.run([REAL_ORCA, "terminal", *args, "--environment", "local", "--json"],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=22, check=True)
        return json.loads(result.stdout)["result"]

    def wait_for(self, probe):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            result = probe()
            if result:
                return result
            time.sleep(0.05)
        self.fail("Orca terminal expectation timed out")

    def open_orca_frontend(self, title, executable, *args):
        synthetic_env = dict(self.env)
        synthetic_env[b"ORCA_AGENT_SESSION_SPAWN_TOKEN"] = b"synthetic-close-probe"
        clean_env = [os.fsdecode(key + b"=" + value) for key, value in synthetic_env.items()]
        # Keep the Orca shell as an ancestor, like a terminal-worker launch.
        command = shlex.join(["/usr/bin/env", "-i", *clean_env, str(executable), *args])
        result = self.orca("create", "--worktree", f"path:{WRAPPER.resolve().parents[2]}",
                           "--title", title, "--command", command)
        return result.get("terminal", result)["handle"]

    @unittest.skipUnless(REAL_ORCA, "set ORCA_HC_TEST_ORCA to the local Orca CLI")
    def test_orca_terminal_close_removes_its_session(self):
        outer = self.root / "outer"
        self.write_executable(outer, """import os, sys
print(f"probe-outer={os.getpid()}", flush=True)
os.execv(sys.argv[1], sys.argv[1:])
""")
        daemon_pid = None
        other = None
        for agent, option in (("claude", "--permission-mode=default"), ("codex", "--model=app-server"),
                              ("pi", "--mode=text"), ("omp", "--mode=text"), ("opencode2", "--standalone")):
            with self.subTest(agent=agent):
                handle = self.open_orca_frontend(f"hc close regression {agent}", outer,
                                                 str(self.root / "bin" / agent), option)
                closed = False
                try:
                    def attached():
                        rows = self.orca("read", "--terminal", handle, "--limit", "80")["terminal"]["tail"]
                        output = "\n".join(rows).encode()
                        session = re.search(ATTACHING, output)
                        pid = re.search(rb"^probe-outer=(\d+)", output, re.M)
                        if session and pid and b"probe ready" in output:
                            return session, pid

                    session, pid = self.wait_for(attached)
                    name, address = (value.decode() for value in session.groups())
                    live = self.hc("get", name)
                    self.assertEqual(live["address"], address)
                    self.assertEqual(live["state"], "live")
                    command_name = subprocess.check_output(
                        ["/bin/ps", "-p", pid[1].decode(), "-o", "ucomm="]).strip().decode()
                    self.assertEqual(command_name, agent)
                    self.assert_handoff_removed()

                    if other is None:
                        # The first launch starts a cold daemon from the Orca terminal.
                        daemon_pid = self.hc("server", "status")["pid"]
                        other = self.hc("run", "--bg", "--name", "unrelated", "--", "/bin/sleep", "90")
                    self.orca("close", "--terminal", handle)
                    closed = True
                    self.wait_for(lambda: all(item["address"] != address
                                              for item in self.hc("ls", "--all")["terminals"]))
                    self.assertEqual(self.hc("server", "status")["pid"], daemon_pid)
                    survivor = self.hc("get", "unrelated")
                    self.assertEqual(survivor["address"], other["address"])
                    self.assertEqual(survivor["state"], "live")
                    self.assert_handoff_removed()
                finally:
                    if not closed:
                        self.orca("close", "--terminal", handle)

    @unittest.skipUnless(REAL_ORCA, "set ORCA_HC_TEST_ORCA to the local Orca CLI")
    def test_orca_terminal_close_before_handoff(self):
        outer = self.root / "outer"
        self.write_executable(outer, """import runpy, signal, sys

def pause_before_connect(*args):
    signal.pause()

sys.argv = sys.argv[1:]
main = runpy.run_path(sys.argv[0])["main"]
main.__globals__["send_launch"] = pause_before_connect
sys.exit(main())
""")
        handle = self.open_orca_frontend("hc close before launch handoff", outer,
                                        str(self.root / "bin/codex"))
        closed = False
        try:
            endpoints = self.wait_for(lambda: list((self.root / "private").glob("orca-*/socket")))
            self.assertEqual(len(endpoints), 1)
            live = self.hc("get", endpoints[0].parent.name)
            self.assertEqual(live["state"], "live")
            self.orca("close", "--terminal", handle)
            closed = True
            self.wait_for(lambda: all(item["address"] != live["address"]
                                      for item in self.hc("ls", "--all")["terminals"]))
            self.assert_handoff_removed()
        finally:
            if not closed:
                self.orca("close", "--terminal", handle)

    @unittest.skipUnless(REAL_ORCA, "set ORCA_HC_TEST_ORCA to the local Orca CLI")
    def test_orca_task_worker_cleans_only_its_failed_terminal(self):
        orca = self.root / "orca"
        snapshot_path = self.root / "snapshot.json"
        env_vars = [os.fsdecode(key + b"=" + val) for key, val in self.env.items()
                    if key != b"ORCA_AGENT_SESSION_SPAWN_TOKEN"]
        prefix = shlex.join(["exec", "/usr/bin/env", "-i", *env_vars])
        self.write_executable(orca, f"orca, prefix = {REAL_ORCA!r}, {prefix!r}\n"
                              f"hc, hc_env = {str(self.root / 'hc')!r}, {self.hc_env()!r}\n"
                              f"orca_home = {os.environb[b'HOME']!r}\n"
                              f"snapshot_path = {str(snapshot_path)!r}\n" + '''
import json, os, pathlib, subprocess, sys
args = sys.argv[1:]
if args[:2] == ["bot", "list"]:
    print('{"ok":true,"result":{"bots":[]}}')
    sys.exit(0)
if args[:2] == ["terminal", "create"]:
    index = args.index("--command") + 1
    assert args[index].startswith("exec ")
    args[index] = prefix + " " + args[index][5:]
elif args[:2] == ["orchestration", "worker-start"]:
    assert "--herdr-space" not in args
    snapshot = subprocess.check_output([hc, "ls", "--all", "--json"], env=hc_env, timeout=5)
    records = [json.loads(subprocess.check_output([hc, "get", "--json", item["address"]],
                                                  env=hc_env, timeout=5))
               for item in json.loads(snapshot)["terminals"]]
    pathlib.Path(snapshot_path).write_text(json.dumps(records))
    for item in records:
        if item["labels"].get("orca-wrapper") == item["name"] and "herdr.space" in item["labels"]:
            # Herdr enables keep when adopting a session.
            subprocess.run([hc, "keep", "--json", item["address"]], env=hc_env,
                           stdout=subprocess.DEVNULL, timeout=5, check=True)
# Orca's app metadata lives under the caller's home; the terminal and hc stay isolated.
os.execve(orca, [orca, *args], os.environb | {b"HOME": orca_home})
''')
        control = self.hc("run", "--bg", "--name", "unrelated", "--label", "sentinel=unchanged",
                          "--", "/bin/sleep", "90")
        self.write_herdr_layout()
        env = os.environb | self.hc_env() | {b"ORCA_CLI_COMMAND": os.fsencode(orca)}
        config = self.root / "herdr-space"
        worktree = f"path:{WRAPPER.resolve().parents[2]}"
        for file_id, flag, expected in ((None, [], None), (SPACE, [], SPACE),
                                        (SPACE, ["--herdr-space", OTHER_SPACE], OTHER_SPACE)):
            with self.subTest(file=file_id, expected=expected):
                if file_id is not None:
                    config.write_text(file_id + "\n")
                args = [self.root / "bin" / WORKER_ENTRY, "--agent", "pi", "--worktree", worktree,
                        "--task", "task_orca_hc_test_does_not_exist", *flag,
                        "--", "--model", "synthetic/model", "--", ""]
                result = subprocess.run(args, env=env, stdin=subprocess.DEVNULL,
                                        capture_output=True, timeout=45)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertTrue(result.stdout, result.stderr)
                receipt = json.loads(result.stdout)
                self.assertEqual(receipt["error"]["code"], "task_not_found", receipt["error"].get("message"))
                command = receipt["error"]["data"]["originalCommand"]
                handle = command[command.index("--terminal") + 1]
                snapshot = json.loads(snapshot_path.read_text())
                owned, = [item for item in snapshot if item["address"] != control["address"]]
                self.assertEqual(owned["labels"]["orca-wrapper"], owned["name"])
                self.assertEqual(owned["labels"].get("herdr.space"), expected)
                self.assertEqual(owned["argv"][-3], "--launch")
                if expected is not None:
                    self.assertNotIn(expected, owned["argv"])
                record = json.loads((self.root / "record.json").read_text())
                self.assertEqual(record["argv"], [arg.encode().hex() for arg in args[-4:]])
                self.wait_for(lambda: [item["address"] for item in self.hc("ls", "--all")["terminals"]]
                              == [control["address"]])
                survivor = self.hc("get", "unrelated")
                self.assertEqual(survivor["state"], "live")
                self.assertEqual(survivor["labels"], {"sentinel": "unchanged"})
                self.wait_for(lambda: all(item["handle"] != handle for item in self.orca(
                    "list", "--worktree", worktree)["terminals"]))
                self.assert_handoff_removed()

    @unittest.skipUnless(REAL_ORCA, "set ORCA_HC_TEST_ORCA to the local Orca CLI")
    def test_orca_rejects_a_missing_herdr_space_without_starting_hc_terminal(self):
        self.hc("server", "start")
        self.write_herdr_layout()
        handle = self.open_orca_frontend("hc rejects stale Herdr space", self.script,
                                         "--space-frontend", "sp" + "9" * 32, "pi")
        try:
            def rejected():
                rows = self.orca("read", "--terminal", handle, "--limit", "80")["terminal"]["tail"]
                return "Herdr space is missing from this hc daemon's layout" in "\n".join(rows)

            self.wait_for(rejected)
            self.assertEqual(self.hc("ls", "--all")["terminals"], [])
            self.assertFalse((self.root / "record.json").exists())
            self.assert_handoff_removed()
        finally:
            self.orca("close", "--terminal", handle)


if __name__ == "__main__":
    unittest.main(verbosity=2)
