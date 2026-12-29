"""Synchronous delivery with one conditional handoff to the Codex queue."""

from __future__ import annotations

import math
import os
import time

from . import liveness, native, store


class Cancelled(RuntimeError):
    pass


def receipt(row):
    if row["status"] == "delivered":
        return {
            "status": "delivered",
            "route": "hook",
            "id": row["id"],
            "thread": row["delivered_session_id"],
            "turn": row["delivered_turn_id"],
            "event": row["delivered_event"],
            "tool": row["delivered_tool"],
        }
    reason = row["reason"] or "cancelled"
    if reason == "timeout":
        raise TimeoutError(f"Steering #{row['id']} expired.")
    raise Cancelled(f"Steering #{row['id']} cancelled ({reason}).")


def send(
    db,
    *,
    text,
    session=None,
    cwd=None,
    all_sessions=False,
    urgent=False,
    include_subagents=False,
    timeout=60.0,
    idle_secs=30.0,
    poll=0.25,
    remote=None,
    codex_bin=None,
    report=None,
    probe=None,
    queue=None,
):
    """Wait for a hook receipt. Only the winner of pending→cancelled can call queue."""
    if not all(math.isfinite(x) and x > 0 for x in (timeout, idle_secs, poll)):
        raise ValueError("Timeout, idle threshold and poll interval must be positive finite seconds.")
    if sum(bool(v) for v in (session, cwd, all_sessions)) != 1:
        raise ValueError("Specify one of --session, --cwd, or --all.")
    if not text.strip() or "\0" in text:
        raise ValueError("Expected a nonempty message without NUL characters.")
    if include_subagents and not all_sessions:
        raise ValueError(
            "Use --session for a specific subagent. --include-subagents only applies to --all."
        )
    deadline = time.monotonic() + timeout
    expires = store.now_ms() + math.ceil(timeout * 1000)
    if cwd:
        session = liveness.workspace_target(db, cwd, idle_secs)
    queue = queue or native.queue
    probe = probe or (liveness.Probe(session, idle_secs) if session else None)
    message_id = None

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("Steering timed out before delivery.")
        return seconds

    def wake(state):
        result = queue(
            thread=session,
            text=text,
            resume=True,
            codex_bin=codex_bin,
            cwd=state.cwd or cwd,
            remote=remote,
            timeout=remaining(),
        )
        if message_id is not None:
            result["fallback_from"] = message_id
        return result

    initial = probe(db) if probe else liveness.Activity(True)
    if not initial.live:
        return wake(initial)
    if session and not initial.turn:
        raise ValueError("Cannot confirm the active turn ID. Check the thread before resending.")

    reason = "sender aborted"
    try:
        # Assign id before commit, so interruption cannot leave an untracked row.
        with store.transaction(db):
            remaining()
            message_id = store.enqueue_message(
                db,
                target_type="session" if session else "all",
                target_value=session or "*",
                priority="urgent" if urgent else "normal",
                include_subagents=include_subagents,
                root_only=bool(cwd or initial.root),
                text=text,
                turn_id=initial.turn,
                expires_at_ms=expires,
                owner_pid=os.getpid(),
            )
        if report:
            report(message_id)
        while True:
            row = store.message(db, message_id)
            if row is None:
                raise Cancelled("Pending steering entry disappeared.")
            if row["status"] != "pending":
                return receipt(row)
            remaining()
            if probe:
                current = probe(db)
                if not current.live:
                    # A Stop/claim can commit between the first read and this lock.
                    # Verify inactivity again with the writer lock, then release it
                    # before spawning Codex. A lost CAS never triggers a second send.
                    with store.transaction(db):
                        current = probe(db)
                        remaining()
                        won = not current.live and store.cancel(db, message_id, "queue fallback")
                    if won:
                        return wake(current)
                    continue
                if initial.turn and current.turn and initial.turn != current.turn:
                    if not store.cancel(db, message_id, "turn changed"):
                        return receipt(store.message(db, message_id))
                    raise Cancelled(
                        "A different turn is already active. Check the thread before resending."
                    )
            time.sleep(min(poll, remaining()))
    except TimeoutError:
        reason = "timeout"
        # A claim can complete during the last sleep. Report that receipt
        # instead of suggesting that the caller try an already delivered input.
        if message_id is not None and not store.cancel(db, message_id, reason):
            row = store.message(db, message_id)
            if row is not None and row["status"] == "delivered":
                return receipt(row)
        raise
    finally:
        if message_id is not None:
            store.cancel(db, message_id, reason)
