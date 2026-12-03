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
SYNTHETIC = b"example only \xff\nquotes ' \" dollar $ and spaces"
ATTACHING = rb"attaching (orca-[0-9a-f]{24}) \((t[0-9a-z]+)\)"

RECORD_AGENT = r'''
import json, os, sys

def value(key):
    item = os.environb.get(key)
    return None if item is None else item.hex()

record = dict(argv=[os.fsencode(arg).hex() for arg in sys.argv[1:]],
              spawn=value(b"ORCA_AGENT_SESSION_SPAWN_TOKEN"),
              extra=value(b"ORCA_UNRELATED"), path=value(b"PATH"),
              tty=[os.isatty(fd) for fd in range(3)])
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
    def __init__(self, executable, args, env):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            try:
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
        for agent in ("claude", "codex"):
            (self.root / "bin" / agent).symlink_to(self.script)
            os.link(self.script, self.root / "skip" / agent)
            self.write_executable(self.root / "agents" / agent, RECORD_AGENT)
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
        for agent in ("claude", "codex"):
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
        for agent in ("claude", "codex"):
            shutil.copy2(self.root / "hc", self.root / "attach" / agent)
        self.addCleanup(self.hc, "server", "stop")

    def hc(self, *args):
        env = {key: val for key, val in self.env.items() if not key.startswith(b"ORCA_")}
        insertion = 2 if args[0] == "server" else 1
        command = [self.root / "hc", *args[:insertion], "--json", *args[insertion:]]
        result = subprocess.run(command, stdin=subprocess.DEVNULL,
                                env=env, capture_output=True, timeout=10, check=True)
        return json.loads(result.stdout)

    def test_attached_name_idle_and_owned_cleanup(self):
        other = self.hc("run", "--bg", "--name", "unrelated", "--", "/bin/sleep", "90")
        for agent, args, exit_keys in (
            ("claude", [b"--permission-mode=default", b"--model", b"sonnet", b"a \xff prompt",
                        b"--plugin-dir", b"/synthetic/plugin path"], b"\n"),
            ("codex", [b"--config=model='exec'", b"--model", b"app-server", b"--", b""], b"\x1c"),
        ):
            with self.subTest(agent=agent):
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
                self.assertIn(b"\x1b]7501;", process.output)
                command = subprocess.check_output(["/bin/ps", "-p", str(process.pid), "-o", "ucomm="]).strip()
                self.assertEqual(command.decode(), agent)
                self.assert_handoff_removed()
                os.write(process.fd, exit_keys)
                process.until(lambda: process.exit_code is not None)
                self.assertEqual(process.exit_code, 0)
                process.until(lambda: all(item["address"] != address for item in self.hc("ls", "--all")["terminals"]))
                self.assertEqual(self.hc("get", "unrelated")["address"], other["address"])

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
        for agent, option in (("claude", "--permission-mode=default"), ("codex", "--model=app-server")):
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
