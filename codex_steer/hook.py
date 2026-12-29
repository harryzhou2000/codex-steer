"""Codex command hook. Stdout contains exactly one JSON response."""

from __future__ import annotations

import json
import os
import sys
import time
from contextlib import closing
from pathlib import Path

from . import liveness, store

EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop")


def format_block(rows, urgent=False):
    header = "[URGENT EXTERNAL STEERING OVERRIDE]" if urgent else "[EXTERNAL STEERING MESSAGE]"
    if len(rows) == 1:
        return f"{header} (#{rows[0]['id']}): {rows[0]['text']}"
    return "\n".join(
        [header]
        + [
            f"- [{'URGENT' if row['priority'] == 'urgent' else 'STEER'} #{row['id']}] {row['text']}"
            for row in rows
        ]
    )


def response(event, rows):
    if not rows:
        return "noop", {}
    if event == "Stop":
        return "stop_continue", {"decision": "block", "reason": format_block(rows)}
    if event == "PreToolUse":
        return "pre_tool_deny_steer", {
            "hookSpecificOutput": {
                "hookEventName": event,
                "permissionDecision": "deny",
                "permissionDecisionReason": format_block(rows, True),
            }
        }
    return "post_tool_context", {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": format_block(rows),
        }
    }


def _role(payload, path, sid, prior):
    sub, known, parent, label = liveness.role(payload)
    # SessionStart's "source": "startup"/"resume" says nothing about the agent.
    known = sub or payload.get("is_subagent") is False
    if prior:
        sub = sub or bool(prior["is_subagent"])
        known = known or bool(prior["role_known"])
    if path and (not prior or not prior["role_known"] or path != prior["transcript_path"]):
        meta = liveness.metadata(Path(path), sid)
        is_sub, identified, meta_parent, meta_label = liveness.role(meta)
        sub, known = sub or is_sub, known or identified
        parent, label = parent or meta_parent, label or meta_label
    return sub, known, parent, label


def handle_payload(payload, *, emit=None):
    start = time.monotonic()
    sid = str(payload.get("session_id") or "")
    event = str(payload.get("hook_event_name") or "")
    if not sid or event not in EVENTS:
        if emit:
            emit({})
        return {}
    tool = str(payload.get("tool_name") or "")
    model = str(payload.get("model") or "")
    turn = str(payload.get("turn_id") or "")
    with closing(store.connect()) as db, store.transaction(db):
        prior = store.session(db, sid)
        cwd = str(payload.get("cwd") or (prior["cwd"] if prior else ""))
        path = str(payload.get("transcript_path") or (prior["transcript_path"] if prior else ""))
        sub, known, parent, label = _role(payload, path, sid, prior)
        if event in ("PreToolUse", "PostToolUse", "Stop") and not turn and prior:
            turn = prior["last_turn_id"]
        store.reap(db)
        root = known and not sub
        context = dict(sid=sid, turn=turn, cwd=cwd, root=root)
        info = dict(
            sid=sid,
            cwd=cwd,
            path=path,
            model=model,
            is_sub=sub,
            known=known,
            parent=parent,
            label=label,
            turn=turn,
            event=event,
            tool=tool,
        )
        rows = []
        action, out = "noop", {}
        db.execute("SAVEPOINT delivery")
        try:
            # Start/submit only register activity. They must never replay an old instruction.
            if event in ("PreToolUse", "PostToolUse", "Stop"):
                count = (
                    prior["stop_blocks_count"] if prior and prior["stop_blocks_turn_id"] == turn else 0
                )
                if (
                    event == "Stop"
                    and payload.get("stop_hook_active")
                    and count >= int(os.environ.get("CODEX_STEER_MAX_STOP_CONTINUATIONS", "5"))
                ):
                    action = "stop_cap_reached"
                else:
                    rows = store.eligible(db, **context, urgent_only=event == "PreToolUse")
                    action, out = response(event, rows)
                    store.delivered(db, rows, sid=sid, turn=turn, event=event, tool=tool)
            store.heartbeat(db, **info, action=action)
            elapsed = int((time.monotonic() - start) * 1000)
            store.record_event(db, sid, turn, cwd, event, tool, action, [r["id"] for r in rows], elapsed)
            if emit:
                emit(out)
        except Exception as exc:
            # A failed response must not leave a future delivery or race a queue fallback.
            db.execute("ROLLBACK TO delivery")
            failed = store.eligible(db, **context)
            for row in failed:
                store.cancel(db, row["id"], "hook error")
            store.heartbeat(db, **info, action="hook_error")
            _log(exc)
            out = {}
            if emit:
                try:
                    emit(out)
                except OSError:
                    pass
        return out


def _log(exc):
    # Hook payloads, command arguments and messages can contain private material.
    try:
        directory = store.get_state_dir()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (directory / "steer_hook_errors.log").open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {type(exc).__name__}\n")
    except OSError:
        pass


def _emit(out):
    # ASCII-escaped JSON is lossless even when a Windows pipe uses a legacy code page.
    sys.stdout.write(json.dumps(out, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def main():
    try:
        data = json.loads(sys.stdin.buffer.read() or b"{}")
        handle_payload(data if isinstance(data, dict) else {}, emit=_emit)
    except Exception as exc:
        _log(exc)
        try:
            _emit({})
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
