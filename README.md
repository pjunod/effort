# Effort

Keep one engineering task going across terminal sessions, coding agents and people. Effort stores the original request, decisions, evidence and next step in a local SQLite database. When a session resumes, it compares the last checkpoint with the Git checkout and reports what changed.

I built Effort to move work between Claude and Codex. You can use it from a terminal without either service.

## Try a handoff

Use Python 3.11 or newer and Git on macOS or Linux. The CLI and dashboard use the standard library. Run these commands from the same shell.

```sh
git clone https://github.com/pjunod/effort.git
cd effort
export PATH="$PWD:$PATH"
effort status
```

In a Git checkout with at least one commit, create an example task. You can use the checkout you just cloned. The example only writes to the local registry.

```sh
effort create --workspace "$PWD" --agent codex --session demo-a \
  --op-id first-import --data - <<'JSON'
{
  "title": "Resume interrupted imports",
  "request": "Keep imported rows when a connection drops.",
  "outcome": "A retry resumes without duplicating rows.",
  "criteria": ["Retrying the same file leaves one copy of each row."],
  "work": ["Add a regression test", "Implement restart"],
  "next": "Write a test that drops the connection after row 10."
}
JSON
effort resume --workspace "$PWD"
```

The first command prints an effort ID and revision. Use those values in place of the example ID and revision below. The agent and session names identify the author of each update.

```sh
effort handoff E-0123456789 --expect-revision 1 --agent codex \
  --session demo-a --op-id first-handoff --data - <<'JSON'
{"summary":"The retry case is defined.","next":"Add the row 10 regression test.","processes":[]}
JSON
effort resume --workspace "$PWD"
```

Try the last command from another session. It shows the original goal, the checkpoint and any drift in the checkout. A stale revision prevents a second writer from silently replacing a newer checkpoint. Use a fresh operation ID for a new change and reuse it only to retry the same request.

## Open the dashboard

```sh
effort ui --no-open
```

Visit [127.0.0.1:8769](http://127.0.0.1:8769). Stop the foreground process with Ctrl-C. The dashboard can open local sessions and update work. Run it on a trusted machine and keep it on loopback unless you have reviewed device pairing and access settings.

Effort reads local Codex session logs for quota information. For live usage updates, register a profile with `effort config --codex-profile "$HOME/.codex"` or `effort config --claude-profile "$HOME/.claude"`. The dashboard checks configured profiles every five minutes using the local client's credentials. Remove a profile with `--clear-codex-profile` or `--clear-claude-profile` and the same directory.

## Use it on your own projects

- **Shell** — Put the checkout on your PATH permanently or run `python3 install.py` to create a launcher under the Effort home’s `bin` directory. Add that directory to your PATH and keep the source checkout in place.
- **Agents** — Run `effort protocol` for the [workflow and examples](docs/AGENT_PROTOCOL.md). To inspect optional changes to Claude and Codex instructions, run `python3 install.py --global-instructions --dry-run`. Installing the CLI alone leaves those instructions untouched.
- **Collaboration** — Track [questions and groups](docs/ASKS_AND_GROUPS.md), record reviews, or start a room with `effort room`. These coordinate sessions that share a registry.
- **Forgejo** — To import pull request links from your own HTTPS forge, set `EFFORT_FORGE_HOST` to the exact host, including its port if present. GitHub links work without configuration.
- **Storage** — The default home is `~/.local/share/effort`. To change it, create a dedicated directory, export its absolute path as `EFFORT_HOME` and use the same value in every client. Effort stops if a configured directory disappears. Use `effort backup` to make a consistent SQLite copy. Treat the entire state directory and backups as private.
- **Platform support** — Keychain storage, launchd, and opening desktop sessions use macOS integrations. The Android and iOS companion sources are in `android/` and `ios/`. Use `cd android && ./gradlew :app:assembleDebug` with Android SDK 37. For iOS, run `xcodegen generate` in `ios/` and open `Effort.xcodeproj` in Xcode. Select your own signing team for device builds. Cache cleanup can integrate with a separate agent-storage installation.

## Project labels

For a custom project, put a file named `projects.json` in the Effort home. The top-level key is the project slug. Repository matching uses the repository name from the Git origin. Restart the dashboard after editing.

```json
{
  "mail": {
    "label": "Mail service",
    "repositories": ["mail-api", "mail-worker"],
    "subsystems": {"delivery": "Delivery", "search": "Search"}
  }
}
```

Inspect the result with `effort classification catalog`. Labels are optional.

## Development

Run `python3 tests/test_quickstart.py` for a clean local handoff test. Use `node --test tests/test_launch.js tests/test_view.js` for dashboard behavior. When contributing, include the command that reproduces your change and keep personal registry data out of test fixtures.

[Apache License 2.0](LICENSE)
