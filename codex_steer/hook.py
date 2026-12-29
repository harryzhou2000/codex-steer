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


def _identity(payload, sid, prior):
    """Return only the owner of this session ID, never a child borrowing it."""
    agent = payload.get("agent_id")
    thread = payload.get("thread_id")
    if (agent and agent != sid) or (thread and thread != sid):
        return None
    declared_sub, _, parent, label = liveness.role(payload)
    raw = payload.get("transcript_path")
    if declared_sub and (not raw or parent == sid):
        return None
    # Check the incoming transcript before considering any cached role or path.
    previous = prior["transcript_path"] if prior else ""
    if not raw and prior and not prior["is_subagent"]:
        raw = previous
    path = Path(raw) if raw else liveness.rollout_for(sid)
    name = liveness.filename_id(path) if path else ""
    if name and name != sid:
        return None
    meta = liveness.metadata(path) if path else {}
    owner = liveness.thread_id(meta)
    if owner and owner != sid:
        return None
    if path and not (owner or name):
        return None  # no trustworthy identity yet, e.g. a file still being created
    sub, known, meta_parent, meta_label = liveness.role(meta)
    if declared_sub or sub:
        # Older hosts can give a child an independent session ID. Preserve
        # explicit targeting only when its own metadata proves that identity.
        if not (
            sub and (meta.get("id") or meta.get("thread_id")) == sid and (meta_parent or parent) != sid
        ):
            return None
        if prior and prior["role_known"] and not prior["is_subagent"]:
            return None
        return str(path), True, True, meta_parent or parent, meta_label or label
    if prior and prior["is_subagent"] and not (known and owner == sid):
        return None
    # SessionStart's "source": "startup"/"resume" is not an agent role.
    known = known or payload.get("is_subagent") is False or bool(prior and prior["role_known"])
    return str(path or ""), False, known, None, None


def _matches_turn(db, sid, prior, path, event, turn):
    if event == "SessionStart":
        return True
    if not turn:
        return False  # never borrow the last turn for an unidentifiable hook
    last = prior["last_turn_id"] if prior and prior["transcript_path"] == path else ""
    if (
        last == turn
        and not db.execute("SELECT 1 FROM messages WHERE status='pending' LIMIT 1").fetchone()
    ):
        return True
    mark = liveness.marker(Path(path), sid) if path else None
    if mark and mark[1]:
        if mark[0] in liveness.STARTS:
            return mark[1] == turn
        if mark[1] == turn:
            return False
    # Do not treat a lone foreign tool event as a new turn. A real prompt
    # can precede the rollout flush, and hosts may start tracking mid-turn.
    return not last or turn == last or event == "UserPromptSubmit"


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
        identity = _identity(payload, sid, prior)
        if identity is None or not _matches_turn(db, sid, prior, identity[0], event, turn):
            elapsed = int((time.monotonic() - start) * 1000)
            store.record_event(db, sid, turn, cwd, event, tool, "noop", [], elapsed)
            if emit:
                emit({})
            return {}
        path, sub, known, parent, label = identity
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
