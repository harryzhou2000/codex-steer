# Calling codex-steer from a client

Run the CLI on the computer that owns the target thread. Its hooks, session files and SQLite inbox must share the same user, host and Codex home. The Android client can use an SSH exec channel with stdin and stdout kept separate. No listening port is needed.

## Discovery and readiness

Determine the remote user's Codex home from `CODEX_HOME`, falling back to `~/.codex`. Probe these commands in order.

| Host | Preferred command | Fallback |
| --- | --- | --- |
| Windows | `<home>\bin\codex-steer.exe` | `python -I <home>\bin\codex-steer.pyz` |
| Linux or macOS | `<home>/bin/codex-steer` | `codex-steer` on PATH |

The Windows ZIP includes a versioned runtime beside the EXE. Keep the folder intact. A Python archive install on Windows uses an interpreter-backed console launcher when available. The Python archive requires Python 3.10+.

1. Run `status --json` for the version, configuration location, installed commands and inbox count. A local status report has `ready: null` until a trust probe runs.
2. Run `doctor --json` on connection or after an installation change. Check exit code 0 and `ready: true` before advertising hook steering. If unavailable, offer explicit queue and wake actions and show the returned trust instructions. Keep a missing CLI distinct from a missing or untrusted hook.
3. Pass the thread ID from the session list. A path alone can have several matching threads. `sessions --json` is useful for diagnostics and includes recorded activity, turn ID and role.

A trust check starts a short-lived Codex stdio server and reads `hooks/list`. It creates no thread and grants no permissions. The five checks expect the installed commands, supported matchers, enabled status and a trusted result. A different client may need a restart before using new hooks.

## Identifying the root turn

In `sessions --json`, use `thread` to target the root and `turn_id` (also returned as `turn`) to display its current turn. The sender resolves the active turn again when submitting. A receipt’s `thread` and `turn` identify the actual delivery. Never infer a turn change by taking the latest `events` row for a session ID. Codex subagent hooks can report the parent session ID with different agent and turn IDs. These events are recorded as `noop` and cannot claim parent input. A genuine root turn change still returns exit 4.

## Send without shell interpolation

Use one invocation per user action. Construct argv locally, send the message bytes as UTF-8, close stdin, then read stdout and stderr through process exit. Use an SSH channel without a PTY. For hosts that require a shell, quote the executable and validated thread ID for the remote shell, and keep message text out of the command string. Batch files and shell variables can truncate or reinterpret multiline prompts.

```python
import json
import subprocess

def send(steer_command, thread_id, message):
    argv = [*steer_command, "send", "--session", thread_id,
            "--timeout", "60", "--stdin", "--json"]
    result = subprocess.run(argv, input=message.encode("utf-8"), capture_output=True,
                            timeout=75, check=False)
    return result.returncode, json.loads(result.stdout)
```

Here `steer_command` is a list with the executable path, or the interpreter and archive path. Run the example on the Codex host. For an SSH client, use the same arguments and byte stream on the remote channel. Give the remote command time to finish its own timeout cleanup. Closing a channel does not guarantee that the host stopped the process.

| Intent | Arguments after the command |
| --- | --- |
| Automatic delivery | `send --session ID --stdin --json` |
| Deny the next tool if possible | `send --session ID --urgent --stdin --json` |
| Queue only | `queue --thread ID --stdin --json` |
| Explicit wake | `queue --thread ID --resume --stdin --json` |
| Cancel one pending hook row | `cancel ID --json` |

The `--remote` option only selects a Codex queue endpoint. It cannot read another computer's hook state. `--codex-bin` can select the native CLI when noninteractive SSH has a different PATH.

## Receipts and failures

Each successful invocation with `--json` writes a single JSON object. A live hook receipt looks like this.

```json
{"ok": true, "route": "hook", "status": "delivered", "id": 17, "thread": "THREAD_ID", "turn": "TURN_ID", "event": "PostToolUse", "tool": "exec"}
```

A native queue result includes `route: "queue"`, `status: "queued"`, `resume_requested`, `output` and `warning`. A fallback includes `fallback_from` with the cancelled hook row ID. Show warnings even if the exit code is zero. A successful queue request can leave a thread idle.

| Exit | Interpretation |
| --- | --- |
| 0 | Command completed. Display the returned status or count. |
| 1 | Runtime, storage, Codex CLI or trust probe failure. |
| 2 | Invalid input or configuration. |
| 3 | Doctor could not establish readiness from the hook configuration and trust report. |
| 4 | The inbox request was cancelled, the turn changed, or a hook failed. |
| 124 | Timeout. The sender cancels any still-pending hook entry. A native queue request may already have succeeded. |
| 130 or 143 | Interrupt or termination when the OS allows cleanup. |

Treat unexpected EOF, a missing JSON result, or a disconnected SSH channel as uncertain delivery. Check the thread and receipts before another attempt. The tool never retries a native queue submission automatically. `pending --all --json` includes private message bodies. Avoid copying these results to app logs. `events --json` omits message text.
