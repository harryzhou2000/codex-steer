# codex-steer

Send a follow-up to a running Codex thread from a terminal or an SSH client. A live turn receives the instruction through a lifecycle hook. An idle thread receives one native `codex queue --resume` request. The sender waits for a receipt and cancels unclaimed steering on failure.

[Downloads](https://github.com/harryzhou2000/codex-steer/releases/latest) · [App integration](docs/integration.md) · [Portable Codex skill](codex_steer/skills/codex-steer/SKILL.md)

## Install on the Codex host

Use the same OS account and Codex home as the target session. The default home is `~/.codex`. A custom `CODEX_HOME` takes precedence. Use a Codex build with lifecycle hooks and `codex queue --help`. The queue path has been exercised with Codex CLI 0.180.0.

### Windows

Extract the entire [Windows x64 ZIP](https://github.com/harryzhou2000/codex-steer/releases/latest/download/codex-steer-windows-x64.zip). In PowerShell, open that directory and run the following commands. The ZIP includes the runtime.

```powershell
.\codex-steer.exe install --skill
$codexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$steer = Join-Path $codexHome 'bin\codex-steer.exe'
& $steer doctor
```

### Linux and macOS

Download the [portable Python archive](https://github.com/harryzhou2000/codex-steer/releases/latest/download/codex-steer.pyz). Use Python 3.10 or later with SQLite. The archive has no third-party runtime dependencies.

```sh
python3 codex-steer.pyz install --skill
steer="${CODEX_HOME:-$HOME/.codex}/bin/codex-steer"
"$steer" doctor
```

Alternatively, install the wheel from Releases or run `python -m pip install .` from this checkout. Then run `codex-steer install --skill`. The Python package provides `codex-steer` and `codex-steer-hook` console scripts. The installer copies a standalone command to the Codex home. A Python-based installation still needs its interpreter. The Windows ZIP is the simplest way to get a native executable independent of Python.

## Review and trust the hooks

**Installation configures five commands. Only the Codex owner can approve them.** A fresh installation normally reports `untrusted` and `doctor` exits with code 3.

1. Open **Settings → Hooks** in Codex Desktop or run `/hooks` in Codex CLI. Review the command path and the user account it runs under.
2. Enable and trust **SessionStart**, **UserPromptSubmit**, **PreToolUse**, **PostToolUse** and **Stop** for codex-steer. The two tool matchers use `.*` to cover all eligible tools, including Code Mode.
3. Reopen the target session so it picks up the configuration. Run `codex-steer doctor` on the host. Look for `Ready True`. If a command changed, review it again. The tool never edits Codex trust records.
4. Run a harmless turn and check `codex-steer events` for actual hook activity. A fresh app server reporting a trusted configuration cannot prove that an already-running Desktop session has reloaded it.

Add the Codex home’s `bin` directory to PATH if you prefer the short command used below. The installer does not edit shell profiles. Use `& $steer` in PowerShell or `"$steer"` in a POSIX shell to run the installed copy directly.

## Send an instruction

```sh
codex-steer sessions
codex-steer send --session THREAD_ID "Check the failing test first."
codex-steer send --session THREAD_ID --urgent "Stop before starting the build."
codex-steer send --cwd . --message-file follow-up.txt
codex-steer queue --thread THREAD_ID --stdin < follow-up.txt
codex-steer wake --thread THREAD_ID "Continue verification."
```

For a multiline PowerShell message, use a UTF-8 file to preserve the exact text.

```powershell
& $steer send --session $threadId --message-file .\follow-up.txt --json
```

Use a real thread ID for automatic delivery. `steer` is an alias for `send`. The prototype’s `--wake-if-idle` remains accepted and is now the default. `--thread` and `--session` are interchangeable.

| Request | Behavior |
| --- | --- |
| `send --session ID` | Check liveness, then wait for a hook receipt or queue and request resume. |
| `send --urgent` | Deny the next pending tool call and give Codex the steering text. A tool already running can finish. |
| `send --cwd PATH` | Choose a unique live root in that workspace, or a unique idle root if none is live. Refuse ambiguous targets. Subagents require an explicit ID. |
| `send --all` | Let the next eligible root hook claim one message. This is first-consumer delivery. No broadcast or fallback wake. Add `--include-subagents` only for this mode. |
| `queue --thread ID` | Queue through Codex without requesting a resume. Accepts a thread ID or an exact name. |
| `wake --thread ID` or `queue --resume` | Request a resume after native queue acceptance. Check the returned warning. |
| `pending --all` and `events` | Inspect inbox receipts and recent hook activity. Pending output contains message text. |
| `cancel ID` | Cancel one still-pending hook message. `--all-pending` applies to the entire local inbox. |

### Roots and concurrent subagents

Use the root thread ID from `codex-steer sessions --json`. Check `role`, `live` and `turn_id` (also returned as `turn`). An active root stays listed while its workers use tools.

Codex can give every hook in a tree the same `session_id`. A worker has its own `agent_id`, `turn_id` and transcript. In that transcript, `session_meta.payload.id` identifies the worker and `session_meta.payload.session_id` can refer to the root. The hook checks the incoming identity before updating a heartbeat, claiming messages or changing Stop counters. A worker borrowing the root ID produces `{}` and a `noop` event, even for urgent or unpinned input. Raw event IDs can therefore still interleave. Use `sessions` for the active turn.

`sessions --include-subagents` can show child transcripts. Hook delivery to an explicit child ID or through `--all --include-subagents` requires a host that gives the child its own hook session ID. Shared-ID child hooks stay inactive.

Version 0.2.1 can recover a root mislabeled by 0.2.0 when listing or probing it. Recovery checks the root transcript and clears stale worker fields in the steering database. It preserves previous receipts and never replays cancelled messages.

### Delivery guarantees

- SessionStart and UserPromptSubmit register activity. PostToolUse emits `additionalContext`. Urgent steering can also deny a pending tool in PreToolUse. Stop can block finalization with the steering text when no eligible tool runs. Repeated Stop continuations are capped at five by default.
- Active turns are identified from hook heartbeats and local rollout lifecycle events. A terminal marker or a completed Stop ends the live window. A blocked Stop continues it. `--idle-secs` controls heartbeat freshness, normally 30 seconds. A matching unclosed task can stay active through long calls. Rollouts with no updates for six hours lose this override.
- Each rollout lookup reads at most 512 KiB at the head for identity and 8 MiB at the tail for activity. The root’s active `task_started` takes priority over a conflicting heartbeat. For longer turns, recent token or item records with the exact thread ID can supply the active turn when the start marker has left the window.
- A live send to a specific thread requires a turn ID. A genuine change to another active turn cancels the old steer. If the turn ends before consumption, the sender checks again inside a SQLite write transaction. Only a successful conditional transition from pending to cancelled permits one native fallback. An existing claim or manual cancellation prevents the wake.
- `--timeout` defaults to 60 seconds. `--poll` defaults to 0.25 seconds. Interrupting the sender cancels a pending row. Expiration and sender-process checks also protect against abrupt exits. Keep the SQLite store on the same host as the hooks.
- A receipt records hook output or queue acceptance. It cannot confirm that a model followed the instruction. A queue warning can mean the message was stored but the resume failed. A connection failure after handoff can leave delivery uncertain. Inspect the thread before retrying. The hook inbox and native queue cannot share an atomic commit.

## Upgrade, diagnose or remove

Run the new package’s `install --skill` to upgrade. The installer backs up changed configuration beside `hooks.json`, replaces only owned handlers, and preserves unrelated entries in mixed groups. It recognizes the prototype’s five marked hooks and keeps its SQLite receipts. The generated command paths refer to the installation on that host. Run install again after moving to a different home. On Windows, the PowerShell call operator and single-quoted arguments handle spaces and apostrophes.

- `status` shows local configuration. `status --check-rpc` also reports trust. `doctor --json` provides a strict readiness check. If the probe fails, verify the Codex binary, account and home. Use `--codex-bin` for an explicit native executable.
- `install --bin-only` installs the command without changing hooks. `--skill` adds the usage skill under `$CODEX_HOME/skills/codex-steer`. You can also extract the [skill ZIP](https://github.com/harryzhou2000/codex-steer/releases/latest/download/codex-steer-skill.zip) into the skills directory.
- `uninstall` removes only codex-steer handlers. It leaves the CLI, skill, backups and inbox available for diagnosis. To remove the software completely, review and delete its command, versioned Windows runtime directory and skill after uninstalling hooks. Keep or remove the private inbox separately. Restore a backup only after checking for newer edits to unrelated hooks.

### Local data and access

Windows OpenSSH can report WinError 448 when the managed daemon’s `current` junction is inaccessible under the SSH login. Starting with 0.2.2, automatic discovery then checks PATH and the native executable bundled with npm. An explicit `--codex-bin` still takes precedence. Test `doctor --json` from the same SSH login as your client. No junction permissions or trust records need to change.

Anyone who can write this user's steering database can supply instructions to trusted sessions. Keep the Codex home private. The default store is `$CODEX_HOME/steer/steer.sqlite`. Set `CODEX_STEER_DIR` consistently in both processes to move it. The last 500 events are retained. Message rows, including text, are retained for inspection. Avoid secrets in prompts. Native queue text is also visible to local processes allowed to inspect command lines. No additional network service is required.

## Develop and test

```sh
python -m unittest discover -s tests -v
python -m pip install build setuptools wheel
python tools/package_release.py
```

On a Windows x64 Python installation with PyInstaller 6, add `--windows` to the last command to produce the portable Windows ZIP. `--no-isolation` uses preinstalled build dependencies. Artifacts and SHA-256 checksums are written to `dist/`. Tests use temporary homes and fake native queue processes. Set `STEER_TEST_EXE` to an extracted Windows executable to run the process tests against that binary.

The shared-session tests interleave four workers with one root, including separate hook processes while the sender polls. They check the target turn, pending state, root-only receipt, stale row recovery, real turn changes and read limits on a simulated 7 GiB file.
