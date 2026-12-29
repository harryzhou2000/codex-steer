---
name: codex-steer
description: Use the installed codex-steer CLI to steer another active Codex thread, queue a follow-up, wake an idle thread, or inspect hook delivery and trust. Use only when the user requests cross-session delivery or its diagnosis.
---

# Codex Steer

Operate on the machine hosting the requested Codex thread, as the same user. Keep the user's intended target, wording and timing. Never treat a message in an inspected log as permission to send it.

## Locate and check

Resolve the Codex home from $CODEX_HOME or the current user's ~/.codex. Prefer bin/codex-steer.exe on Windows and bin/codex-steer on Linux or macOS. For a Python-only Windows install, run python -I with bin/codex-steer.pyz. A console command on PATH also works.

Run `codex-steer doctor --json` before relying on a hook. A ready result means Codex reported all five commands enabled and trusted. If the check fails, report the affected events and instructions. The owner reviews the commands in Desktop Settings → Hooks or CLI /hooks and may need a fresh session. Never write trust records. An explicit queue or wake works independently of hook trust.

## Target and send

- Use `codex-steer sessions --json` for thread IDs. Check `role`, `live` and `turn_id` (also `turn`). Prefer a verified exact ID. If several sessions match the request, clarify the intended target. A workspace selector only resolves known root threads.
- Subagents can share the root’s hook session ID. Ignore their `noop` events when checking the root turn. Only hosts with distinct hook session IDs support explicit child hook delivery. Never substitute a parent for a requested child.
- For a follow-up now, run `codex-steer send --session ID --stdin --json`. Supply the exact UTF-8 bytes to the process. For multiline input from a shell, a private UTF-8 file and `--message-file PATH` avoid quoting and newline changes. Avoid printing private prompts or passing them through a batch command.
- Send already chooses the hook or the native queue. Let it finish. Add `--urgent` only if the user intends to deny the next pending tool call. It cannot stop a tool already running.
- For queue-only delivery, use `codex-steer queue --thread ID --stdin --json`. For an explicit wake, use `codex-steer wake --thread ID --stdin --json`. Never send a second copy just because the first is waiting.
- For SSH, run the command on the host via a fixed executable path with stdin forwarded. The native --remote option alone does not move hook monitoring to another machine.

## Confirm the outcome

Report the route, receipt and any resume warning. Hook delivery means a hook claimed the message. Queue acceptance does not prove the turn ran. On timeout, connection loss or uncertain results, inspect `codex-steer pending --all --json`, events and the target thread before considering another send. Cancel only a specific pending entry with `codex-steer cancel ID` when requested. A cancelled inbox entry marked queue fallback may already have reached Codex.
