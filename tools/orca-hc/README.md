# Orca task terminals in hc on macOS

The same script provides `claude`, `codex`, `pi`, `omp`, `opencode2`, and the opt-in `orca-hc-worker-start` entry. The agent entries wrap recognized interactive launches when Orca supplies `ORCA_TERMINAL_HANDLE` and all three standard streams share a foreground TTY. Structured sessions, headless modes, help/version, and ambiguous launch options exec the underlying CLI with the original arguments and environment. The legacy `opencode` entry stays under Orca's existing configuration.

Ordinary Orca chats use the default Claude and Codex launchers. Both global **Command** overrides are cleared. The explicit v2 task entry is independent of those settings.

## Install

The v2 installation lives at `~/.local/libexec/orca-hc-wrapper-v2`. Use Python 3.9 or later on both the Orca terminal's and the hc daemon's `PATH`. The wrapper uses the JSON CLI supported by hc 0.1.23. To install from a checkout, substitute absolute paths for the actual CLIs on your Mac.

```sh
set -eu
root="$HOME/.local/libexec/orca-hc-wrapper-v2"
hc="$HOME/.local/bin/hc"
claude="$HOME/.local/bin/claude"
codex=/opt/homebrew/bin/codex
pi="$HOME/.local/bin/pi"
omp="$HOME/.local/bin/omp"
opencode2=$(python3 -c 'import pathlib, sys; print(pathlib.Path(sys.argv[1]).resolve(strict=True))' /opt/homebrew/bin/opencode)
install -d -m 700 "$root" "$root/bin" "$root/agents" "$root/attach"
install -m 755 tools/orca-hc/orca-hc-wrapper.py "$root/orca-hc-wrapper.py"
ln -sfn "$hc" "$root/hc"
ln -sfn "$claude" "$root/agents/claude"
ln -sfn "$codex" "$root/agents/codex"
ln -sfn "$pi" "$root/agents/pi"
ln -sfn "$omp" "$root/agents/omp"
ln -sfn "$opencode2" "$root/agents/opencode2"
for agent in claude codex pi omp opencode2 orca-hc-worker-start; do
  ln -sfn ../orca-hc-wrapper.py "$root/bin/$agent"
done

# Refresh this block after every hc upgrade that replaces the binary.
hc_binary=$(python3 -c 'import pathlib, sys; print(pathlib.Path(sys.argv[1]).resolve(strict=True))' "$root/hc")
stage=$(mktemp -d "$root/attach/.refresh.XXXXXXXX")
for agent in claude codex pi omp opencode2; do
  ln "$hc_binary" "$stage/$agent" 2>/dev/null || cp -p "$hc_binary" "$stage/$agent"
  mv -f "$stage/$agent" "$root/attach/$agent"
done
rmdir "$stage"
"$root/bin/opencode2" --version
```

Use absolute paths under `$root/bin/` in task terminal commands. `agents/` pins the real launchers. The wrapper searches absolute `PATH` directories as a fallback for Claude, Codex, Pi and OMP, skipping its own aliases and hc attach files. `agents/opencode2` is required and its resolved binary must report major version 2. On this Mac it points to `/opt/homebrew/Cellar/opencode-v2/2.4.4/bin/opencode`. Refresh this link when upgrading the pinned version.

Name each file under `attach/` after the Orca ID. macOS reports the exec filename of the hard link or copy as the foreground process name. The wrapper detects stale attach files and reports how to refresh them.

Keep the v1 installation at `~/.local/libexec/orca-hc-wrapper` for manual launches or an explicit rollback. Its `bin/claude` and `bin/codex` entries can still be invoked by absolute path. Let tasks using v2 finish and run their cleanup from v2 before retiring that installation.

## Start an explicit task terminal

```sh
root="$HOME/.local/libexec/orca-hc-wrapper-v2"
"$root/bin/orca-hc-worker-start" --worktree current --agent codex --item 42 --spec-file ./task.md
"$root/bin/orca-hc-worker-start" --worktree "path:$workspace_path" --agent omp \
  --item 42 --spec-file ./task.md -- --model provider/model
```

Use `--worktree current` from an existing local Orca workspace or set `workspace_path` to the absolute path of another workspace already registered locally. Use `--item` to associate the dispatch with an Orca item and supply the task through `--spec`, `--spec-file` (including `-` for stdin), or `--task`. The launcher creates a terminal, waits for Orca's `tui-idle` signal, then calls `orca orchestration worker-start --terminal <handle>`. It forwards stdin to Orca's worker-start alone, keeps the calling directory for relative spec files, and returns Orca's JSON and exit code. Add `--keep-open` to retain the worker terminal after completion. See `--help` for the other selections. Startup failure and a confirmed `task_not_found` close the newly created terminal. When Orca may own the terminal, follow the worker-start receipt's recovery instructions.

Orca 1.4.287 offers `agent launch --surface terminal` to force the terminal surface for one official launch. It uses Orca's configured command and has no per-launch command override. `worker-start --agent` has no surface selector and follows Orca's launch settings. The v2 entry uses the explicit terminal handle and the pinned CLIs with their native configuration. Orca-managed launch profiles, accounts, approval flags and model selections are specific to official `agent launch`. Supply native argv after `--` when you need flags such as `--model`. A second `--` in a recognized native launch is preserved. For OpenCode 2, include `--standalone` in custom argv if you want the private server used by the default launch.

The explicit v2 entry uses the following tool permission defaults when its frontend wraps a foreground Orca TUI. These defaults apply to the current launch. Each CLI manages its own persistent project trust. Ordinary wrapper entries, structured chat, non-interactive invocations, and v1 keep their existing behavior.

| CLI checked | Flag | Native behavior |
| --- | --- | --- |
| Codex 0.172.0 | `--dangerously-bypass-approvals-and-sandbox` | Uses `danger-full-access` and `never` for command execution. Hook trust, workspace trust and login are separate. [Codex CLI reference](https://learn.chatgpt.com/docs/developer-commands?surface=cli) |
| Claude Code 2.1.335 | `--dangerously-skip-permissions` | Starts in `bypassPermissions` mode. Claude retains its own startup checks, managed restrictions and hooks. [Claude Code permissions](https://code.claude.com/docs/en/permissions) |
| Pi 1.6.1 | None | Enabled built-in tools run with the process's OS permissions without per-call approval. Pi uses existing project trust and shows its native startup prompt for untrusted workspaces. [Pi project trust](https://github.com/earendil-works/pi/blob/v1.6.1/packages/coding-agent/docs/security.md) |
| OMP 19.4.1 | `--auto-approve` | Starts in `yolo` mode. Explicit tool policies and restricted folders can still block or prompt. Account setup and first-run configuration migration follow OMP's own startup flow. [OMP approval modes](https://upd.dev/can1357/oh-my-pi/src/branch/main/docs/approval-mode.md) |
| OpenCode 2.4.4 | `--auto` | Auto-approves requests that would ask. Explicit `deny` rules and hard-deny policies still apply. [OpenCode 2 permissions](https://opencode.ai/docs/permissions) |

For CLIs with a default flag, the launcher preserves a single explicit copy of that flag or a recognized alias. It rejects duplicate approval flags and conflicting selectors such as Codex `--sandbox` or `--ask-for-approval`, Claude `--permission-mode`, and OMP `--approval-mode` before creating a terminal.

To explicitly control Pi's startup trust decision for project-local settings, resources and executable extensions, pass its native `--approve` or `-a`, or `--no-approve` or `-na`, after the launcher's `--`. The launcher forwards those options as supplied and lets Pi interpret them.

The installed Orca 1.4.287 catalog resolves the following default terminal argv and expected foreground names. Orca may add launch settings and task input to its own launches.

| Orca ID | Default terminal argv | macOS foreground name |
| --- | --- | --- |
| `pi` | `pi` | `pi` |
| `omp` | `omp` | `omp` |
| `opencode2` | `opencode2 --standalone` | `opencode2` |

## Show tasks in a Herdr.app space

Herdr.app groups task terminals by Orca bot ID. The launcher gets that ID from the unique `self: true` record in `orca bot list --json`. A nested wrapped task can inherit its bot ID from its own hc terminal label when the ID matches a bot returned by Orca. The launcher reuses the bot's exact-name local space or creates it on the first task. Herdr.app must be running for automatic lookup and creation. A per-install lock serializes first launches, and `.worker-state/bot-spaces.json` records the bot ID and space ID binding. If a name matches multiple local spaces without a confirmed binding, or the matching space belongs to a different bot ID, choose the intended space with `--herdr-space`. Remote spaces with the same name are ignored.

For a new space, the launcher runs an idle `/bin/sh -i` in a tab named `Space anchor (keep open)`. Leave this tab open to keep the space after its last task exits. Space creation requests `focus: false` so an existing selected space and tab stay selected. The launcher leaves existing tabs alone when reusing a space. [Herdr.app CLI guide](https://github.com/herdrdev/herdr-app/blob/master/src/SKILL.md)

To choose a space explicitly, use `herdr-app ls` and copy its local `id`. To create a space manually, run `herdr-app do space.new --name 'Orca Tasks' --folder "$PWD" --focus false`, then run `herdr-app ls` again. A local ID starts with `sp` followed by 32 lowercase hexadecimal digits. Select a space on the same hc daemon as the task.

```sh
"$root/bin/orca-hc-worker-start" --agent pi --herdr-space "$space_id" --spec-file ./task.md
printf '%s\n' "$space_id" > "$root/herdr-space"
```

`--herdr-space` selects a space for one task. Without a flag or an Orca bot identity, the launcher uses the optional one-line `herdr-space` file, or starts an unlabelled task when the file is absent. An invalid ID fails before Orca opens a terminal. For a well-formed ID, the frontend reads the layout on its hc daemon and rejects a missing space before creating the hc session. It adds `herdr.space=<id>` to `hc run` alongside the ownership label and, when known, the public Orca bot ID. Herdr.app shows the task in that space and in its Agents list. Routing IDs stay out of the agent arguments, environment and private launch handoff.

Use `hc get <name> --json` with the name from the wrapper's attach line to verify a specific task's label. Reverting the default affects new tasks. Existing tasks keep their routing through exit and cleanup.

## Clean up a finished task tab

After Orca accepts `worker_done` for a task routed to a Herdr space, the coordinator runs cleanup with the dispatch ID and the same v2 installation that launched the worker.

```sh
"$HOME/.local/libexec/orca-hc-wrapper-v2/bin/orca-hc-worker-start" cleanup --dispatch "$dispatch_id"
```

The launcher records the dispatch-to-terminal mapping under `.worker-state` before returning its launch receipt. Cleanup checks the settled dispatch, Orca's current terminal ownership and process incarnation, and the exact hc name, address and labels before closing the Orca terminal. The existing watcher removes that hc session, and Herdr.app removes its task tab. The anchor tab stays open. `--keep-open` at launch and Orca's explicit retain state both prevent this cleanup. Preserve the installation and its state until pending tasks have been cleaned up.

Orca 1.4.287 treats the terminal passed to `worker-start --terminal` as external. Its built-in `worker-release` retains that terminal. The coordinator's cleanup command is the completion integration for this launcher. An idle screen is used for startup readiness only. A worker with a missing or ambiguous launch receipt needs inspection through Orca before any cleanup.

In a disposable Herdr.app 0.1.18 space, two concurrent lookups for one synthetic bot returned the same new space ID. A synthetic terminal agent was also launched through the real Orca worker API. Cleanup was refused while the dispatch was active. After Orca accepted `worker_done`, cleanup removed the task tab and hc session while the original anchor tab and selected space stayed in place.

## Session lifecycle

- The wrapper starts a uniquely named `hc run --bg --rm --name …` session in the caller's working directory. The hc bootstrap opens a mode-0600 Unix socket in a mode-0700 directory. Each side verifies its peer PID using macOS socket credentials before sending the original arguments and allowlisted Orca environment bytes. The bootstrap removes the socket and directory as soon as the connection is accepted. Launch data stays in sockets and pipes. The agent gets `ORCA_CLI_BIN_DIR` on `PATH` when needed.
- The hc bootstrap starts a watcher outside both terminal process trees. The watcher registers the connected frontend PID with `kqueue` before it accepts the launch data. The frontend then execs the named hc binary and attaches. Its startup line shows the hc name and address. On terminal close, normal exit, failed attach, or `Ctrl+\` detach, the watcher verifies the session name, address, and ownership label before killing or removing it. hc also removes completed sessions through `--rm`. Cleanup can finish after the terminal close command returns.

Orca's terminal close reaps descendants across process groups. With version `6e4fced`, `ps` showed the supervisor was still a child of the named foreground process despite its separate process group. On Orca 1.4.287, closing either isolated test terminal removed both PIDs and left that hc session `live`. Starting the watcher from hc keeps it available for the exit event. Watcher failures go to the macOS system log as `orca-hc-wrapper` with the session name and address.

## Verify directly

Run the tests before using the v2 task entry. The real hc test starts a daemon with a temporary home and socket. The test agents emit synthetic status reports according to the [OSC 7501 format](https://www.superlogical.com/rex/docs/build/program-status).

```sh
python3 -B tools/orca-hc/test_wrapper.py
ORCA_HC_TEST_BINARY="$HOME/.local/bin/hc" python3 -B tools/orca-hc/test_wrapper.py
```

The tests cover non-TTY and structured exec, mixed option positions, help/version, ambiguous options, byte-exact arguments and allowlisted environment, and startup and attach failure. This includes Claude `stream-json`, Codex `app-server` and `exec`, Pi and OMP print and structured modes, and OpenCode 2 subcommands. The real hc tests check all five foreground names and v2 approval argv, OSC 7501 idle, and removal after exit or detach while a control session stays live.

Run the real Orca regressions from an active Orca terminal with `ORCA_TERMINAL_HANDLE` in the test process's environment and a worktree registered in a running local Orca instance. The tests create and close their own terminals with synthetic environment values and use an isolated hc home and socket.

```sh
ORCA_HC_TEST_BINARY="$HOME/.local/bin/hc" \
ORCA_HC_TEST_ORCA=/Applications/Orca.app/Contents/Resources/bin/orca \
python3 -B tools/orca-hc/test_wrapper.py
```

The close test starts from a cold daemon, then closes each wrapped agent through `orca terminal close`. It checks the recorded addresses, the live control session, the daemon PID and the empty handoff directory. A separate test closes Codex during handoff. The task-start regression seeds a synthetic space layout on the isolated hc daemon and uses a nonexistent task against the real local Orca runtime. It checks the no-space, configured-space and flag-override paths, and checks cleanup after a labelled terminal has hc's keep setting, as it does when adopted by Herdr.app. A stale space ID is rejected before it can create an hc session.

To check the agent entries in a registered local workspace, create a fresh Orca terminal for each command. Take its handle from the create receipt. Use `orca terminal show --terminal "$handle" --json` to inspect `result.terminal.agentIdentity`. Run `hc ls --all` before and after `orca terminal close --terminal "$handle"` to check that only the probe was removed. Use an isolated hc socket and home as in the tests when checking synthetic state or credentials.

```sh
orca agent installed --environment local --json
orca terminal create --worktree current --command "\"$root/bin/pi\"" --environment local --json
orca terminal create --worktree current --command "\"$root/bin/omp\"" --environment local --json
orca terminal create --worktree current --command "\"$root/bin/opencode2\" --standalone" --environment local --json
```

On Orca 1.4.287, `orca terminal wait --for tui-idle` in a fresh probe terminal returned after the synthetic seven-second working period. The printed address, the hc `idle` observation, and the session removed on exit all matched. Installed Claude 2.1.335 and Codex 0.172.0 also passed isolated headless startup checks. Claude accepted a stream-json initialize request, Codex app-server answered its initialize request, and `codex exec` with empty stdin returned its native missing-prompt error.

In isolated wrapped PTYs, native Codex reported `idle` in `hc get`. Native Claude reported `blocked` with `kind=permission` and the outer PTY received OSC 7501. Both used the expected macOS foreground names and both sessions disappeared after detach. The automated probe agents exercise `idle` for both entry paths without relying on a signed-in account.

On the same machine, Orca's `agentIdentity` matched the macOS foreground name for native Pi 1.6.1, OMP 19.4.1 and OpenCode v2.4.4 in isolated hc sessions. Without status overrides, hc observed Pi's trust prompt as `blocked/permission` and then `idle` after approving in its disposable config, OMP as `idle`, and OpenCode 2 as `idle` with `app=opencode`. Closing the Orca terminals removed their own hc sessions while the isolated daemon's control session stayed live.

OpenCode 2 opened `/help` through both `hc send` and `orca terminal send --enter`, and Escape dismissed it through both paths. Two different model prompts also reached a loopback OpenAI-compatible test server, once via `hc send` and once via `orca terminal send --enter`. Orca's prompt receipt reported `observation=unsupported`, so the captured HTTP requests provide the submission evidence. The probe used a temporary home, XDG paths, OpenCode config and hc socket.

```sh
hc send "$name" /help
hc keys "$name" esc
orca terminal send --terminal "$handle" --text /help --enter --environment local --json
orca terminal send --terminal "$handle" --text $'\x1b' --environment local --json
```

## Scope

The classifier recognizes a subset of each CLI's interactive grammar. Unknown flags, ambiguous optional or variadic flags, and OpenCode 2 positional arguments use direct exec. Pi and OMP pass `-p`/`--print` and non-text `--mode` through, including OMP's `rpc-ui` and ACP. OpenCode 2 likewise passes `run`, `serve`, `attach`, `acp`, and inline config or auth environment through. Selected Orca identity, startup and config-path variables travel in the private handoff. Other per-process overrides use the hc daemon's environment. The automated suite uses synthetic agents. Bot Home production routing and bot chats were not exercised by this suite.
