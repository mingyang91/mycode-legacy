# Orca task terminals in hc on macOS

The wrapper uses the basename `claude` or `codex` to select the real CLI. It wraps recognized interactive launches when Orca supplies `ORCA_TERMINAL_HANDLE` and all three standard streams share a foreground TTY. Headless modes, help/version, and launch options with ambiguous arity go straight to the real CLI with the original arguments and environment.

## Install

Use Python 3.9 or later on both the Orca terminal's and the hc daemon's `PATH`. The wrapper uses the JSON CLI supported by hc 0.1.23. Install from a checkout into a stable, user-owned location. The three source paths below are the installed launchers on the test Mac. Use their absolute equivalents on another Mac.

```sh
set -eu
root="$HOME/.local/libexec/orca-hc-wrapper"
hc="$HOME/.local/bin/hc"
claude="$HOME/.local/bin/claude"
codex=/opt/homebrew/bin/codex
mkdir -p "$root/bin" "$root/agents" "$root/attach"
install -m 755 tools/orca-hc/orca-hc-wrapper.py "$root/orca-hc-wrapper.py"
ln -sfn "$hc" "$root/hc"
ln -sfn "$claude" "$root/agents/claude"
ln -sfn "$codex" "$root/agents/codex"
for agent in claude codex; do
  ln -sfn ../orca-hc-wrapper.py "$root/bin/$agent"
done

# Refresh this block after every hc upgrade that replaces the binary.
hc_binary=$(python3 -c 'import pathlib, sys; print(pathlib.Path(sys.argv[1]).resolve(strict=True))' "$root/hc")
stage=$(mktemp -d "$root/attach/.refresh.XXXXXXXX")
for agent in claude codex; do
  ln "$hc_binary" "$stage/$agent" 2>/dev/null || cp -p "$hc_binary" "$stage/$agent"
  mv -f "$stage/$agent" "$root/attach/$agent"
done
rmdir "$stage"
```

The absolute Orca entry paths are `$HOME/.local/libexec/orca-hc-wrapper/bin/claude` and `$HOME/.local/libexec/orca-hc-wrapper/bin/codex`. Expand `$HOME` before passing them to Orca. The entries stay valid when the source worktree moves. `agents/` pins the original launchers. For either agent, the wrapper can also search absolute `PATH` directories and skips its own symlink and hard-link aliases and the hc attach files.

The `attach/` files must be named `claude` and `codex`. macOS reports the filename used to exec a hard link or copy as the foreground process name. The wrapper detects stale attach files and reports how to refresh them. These commands set up the filesystem only. Selection of Orca's command overrides and Chat or CLI surface is a separate step.

## Session lifecycle

- The wrapper starts a uniquely named `hc run --bg --rm --name …` session in the caller's working directory. The hc bootstrap opens a mode-0600 Unix socket in a mode-0700 directory. Each side verifies its peer PID using macOS socket credentials before sending the original arguments and allowlisted Orca environment bytes. The bootstrap removes the socket and directory as soon as the connection is accepted. Launch data stays in sockets and pipes. The agent gets `ORCA_CLI_BIN_DIR` on `PATH` when needed.
- The hc bootstrap starts a watcher outside both terminal process trees. The watcher registers the connected frontend PID with `kqueue` before it accepts the launch data. The frontend then execs the named hc binary and attaches. Its startup line shows the hc name and address. On terminal close, normal exit, failed attach, or `Ctrl+\` detach, the watcher verifies the session name, address, and ownership label before killing or removing it. hc also removes completed sessions through `--rm`. Cleanup can finish after the terminal close command returns.

Orca's terminal close reaps descendants across process groups. With version `6e4fced`, `ps` showed the supervisor was still a child of the named foreground process despite its separate process group. On Orca 1.4.287, closing either isolated test terminal removed both PIDs and left that hc session `live`. Starting the watcher from hc keeps it available for the exit event. Watcher failures go to the macOS system log as `orca-hc-wrapper` with the session name and address.

## Verify directly

Run the tests before using an Orca override. The real hc test starts a daemon with a temporary home and socket. The test agents emit synthetic status reports according to the [OSC 7501 format](https://www.superlogical.com/rex/docs/build/program-status).

```sh
python3 -B tools/orca-hc/test_wrapper.py
ORCA_HC_TEST_BINARY="$HOME/.local/bin/hc" python3 -B tools/orca-hc/test_wrapper.py
```

The tests cover non-TTY exec, mixed option positions and `--flag=value`, Claude `stream-json`, Codex `app-server` and `exec`, help/version, ambiguous options, byte-exact arguments and environment, terminal identity gating, and startup and attach failure. The real hc test verifies the foreground names, sees both synthetic agents reach idle on the attached session's address, and checks removal after normal exit and detach while a separate hc session remains live.

Run the real Orca close regression from a worktree registered in a running local Orca instance. The tests create and close their own terminals with synthetic environment values and use an isolated hc home and socket.

```sh
ORCA_HC_TEST_BINARY="$HOME/.local/bin/hc" \
ORCA_HC_TEST_ORCA=/Applications/Orca.app/Contents/Resources/bin/orca \
python3 -B tools/orca-hc/test_wrapper.py
```

The close test checks that Claude starts from a cold daemon, then closes Claude and Codex through `orca terminal close`. It checks the recorded addresses, the live control session, the daemon PID and the empty handoff directory. A separate test closes a Codex terminal while the bootstrap is still waiting for the handoff connection.

To check a standalone install outside Orca, run `"$root/bin/claude" --version` and `"$root/bin/codex" --version`. In a new local Orca terminal, invoke `"$root/bin/claude"` or `"$root/bin/codex"` directly and check the reported name using `hc get <name>`. Leave the agent normally or detach with `Ctrl+\`, then use `hc ls --all` to confirm its removal.

On Orca 1.4.287, `orca terminal wait --for tui-idle` in a fresh probe terminal returned after the synthetic seven-second working period. The printed address, the hc `idle` observation, and the session removed on exit all matched. Installed Claude 2.1.335 and Codex 0.172.0 also passed isolated headless startup checks. Claude accepted a stream-json initialize request, Codex app-server answered its initialize request, and `codex exec` with empty stdin returned its native missing-prompt error.

In isolated wrapped PTYs, native Codex reported `idle` in `hc get`. Native Claude reported `blocked` with `kind=permission` and the outer PTY received OSC 7501. Both used the expected macOS foreground names and both sessions disappeared after detach. The automated probe agents exercise `idle` for both entry paths without relying on a signed-in account.

## Scope

The classifier intentionally recognizes a subset of each CLI's interactive grammar. For example, unknown flags, ambiguous optional or variadic flags, and single-token positional text without `--` use direct exec. Orca 1.4.287's foreground launch options such as Claude permission settings and `--plugin-dir`, and Codex `--model` and `-c`, are covered. Launch configurations that rely on additional per-process environment overrides use the hc daemon's normal environment for those variables. Test custom launch profiles before enabling the wrapper globally. Runtime worker dispatch and Chat surface behavior are outside the direct tests.
