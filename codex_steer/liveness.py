"""Read only lifecycle markers and metadata from local Codex rollouts."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from . import store

# Hard I/O limits per lookup, including files with no newlines or task markers.
HEAD_BYTES = 512 * 1024
TAIL_BYTES = 8 * 1024 * 1024
MAX_RECORD = 256 * 1024
_FILENAME = re.compile(r"^rollout-.*-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl$", re.I)


@dataclass(frozen=True)
class Activity:
    live: bool
    turn: str = ""
    source: str = "no activity"
    cwd: str = ""
    root: bool = False


def role(data: dict) -> tuple[bool, bool, str | None, str | None]:
    """Return (subagent, known role, parent, nickname) for a hook or session_meta."""
    source = data.get("source")
    parent = data.get("parent_thread_id") or data.get("parentThreadId")
    label = data.get("agent_nickname") or data.get("agent_role")
    sub = bool(
        parent
        or data.get("is_subagent")
        or data.get("agent_id")
        or data.get("agent_type")
        or str(data.get("agent_path", "")).startswith("/root/")
    )
    if isinstance(source, dict):
        for field in ("subagent", "subAgent", "sub_agent"):
            if field in source:
                sub = True
                info = source[field]
                spawn = (
                    info.get("thread_spawn", info.get("threadSpawn", {}))
                    if isinstance(info, dict)
                    else {}
                )
                if isinstance(spawn, dict):
                    parent = parent or spawn.get("parent_thread_id") or spawn.get("parentThreadId")
                    label = label or spawn.get("agent_nickname") or spawn.get("agent_path")
        source = source.get("type")
    for value in (source, data.get("thread_source"), data.get("threadSource")):
        if isinstance(value, str) and value.lower().replace("_", "").startswith("subagent"):
            sub = True
    known = sub or data.get("is_subagent") is False or bool(data.get("source"))
    return sub, known, parent, label


def thread_id(meta: dict) -> str:
    # Codex v2 shares session_id across a tree. id belongs to this transcript.
    return meta.get("id") or meta.get("thread_id") or meta.get("session_id") or ""


def filename_id(path: Path) -> str:
    match = _FILENAME.match(path.name)
    return match[1] if match else ""


def metadata(path: Path, sid: str = "") -> dict:
    try:
        with path.open("rb") as f:
            for _ in range(5):
                raw = f.readline(HEAD_BYTES - f.tell())
                if not raw:
                    break
                if b'"session_meta"' not in raw:
                    continue
                entry = json.loads(raw)
                if isinstance(entry, dict) and entry.get("type") == "session_meta":
                    data = entry.get("payload")
                    if isinstance(data, dict) and (not sid or thread_id(data) == sid):
                        return data
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def rollout_for(sid: str) -> Path | None:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", sid):
        return None
    root = store.get_codex_home() / "sessions"
    candidates = root.glob(f"*/*/*/rollout-*-{sid}.jsonl")
    return next((path for path in candidates if metadata(path, sid)), None)


def recent(limit: int, include_subagents=True):
    root = store.get_codex_home() / "sessions"
    paths = []
    for path in root.glob("*/*/*/*.jsonl"):
        try:
            paths.append((path.stat().st_mtime_ns // 1_000_000, path))
        except OSError:
            continue
    for ts, path in sorted(paths, reverse=True):
        data = metadata(path)
        if data.get("id"):
            sub, known, _, label = role(data)
            if sub and not include_subagents:
                continue
            yield {
                "session_id": data["id"],
                "cwd": data.get("cwd", ""),
                "is_subagent": sub,
                "role_known": known,
                "agent_label": label,
                "updated_at_ms": ts,
                "transcript_path": str(path),
            }
            limit -= 1
            if limit <= 0:
                return


def _backwards(f, size):
    """Yield complete lines from a bounded tail. Drop oversized records in place."""
    tail = b""
    position = size
    floor = max(0, size - TAIL_BYTES)
    while position > floor:
        count = min(65536, position - floor)
        position -= count
        f.seek(position)
        parts = f.read(count).split(b"\n")
        if len(parts) == 1:
            if tail is not None:
                tail = parts[0] + tail if len(parts[0]) + len(tail) <= MAX_RECORD else None
            continue
        if tail is not None and len(parts[-1]) + len(tail) <= MAX_RECORD:
            yield parts[-1] + tail
        yield from reversed(parts[1:-1])
        tail = parts[0]
    if not floor and tail is not None:
        yield tail


_EVENTS = {
    "task_started",
    "turn_started",
    "task_complete",
    "turn_complete",
    "task_aborted",
    "turn_aborted",
    "turn_failed",
    "task_failed",
}


STARTS = {"task_started", "turn_started", "turn_activity"}
_EVENT_NAMES = tuple(k.encode() for k in _EVENTS)


@lru_cache(maxsize=64)
def _marker(path: Path, size: int, mtime_ns: int, sid: str):
    activity = None
    with path.open("rb") as f:
        for raw in _backwards(f, size):
            prefix = raw[:512]
            lifecycle = b'"event_msg"' in prefix and any(k in prefix for k in _EVENT_NAMES)
            if not lifecycle and (activity or size <= TAIL_BYTES or b'"thread_id"' not in prefix):
                continue
            try:
                obj = json.loads(raw)
            except (ValueError, RecursionError):
                continue  # partially written last line
            if not isinstance(obj, dict):
                continue
            data = obj.get("payload")
            if not isinstance(data, dict) or data.get("thread_id", sid) != sid:
                continue
            kind = data.get("type")
            turn = data.get("turn_id") or ""
            if not isinstance(turn, str):
                continue
            marker = obj.get("type") == "event_msg" and isinstance(kind, str) and kind in _EVENTS
            # Very long turns can push task_started outside the budget. Only
            # use explicit, thread-local activity if no lifecycle record survives.
            if not marker and not (
                turn
                and data.get("thread_id") == sid
                and (
                    obj.get("type") == "token_usage_record"
                    or obj.get("type") == "event_msg"
                    and kind in ("item_started", "item_completed")
                )
            ):
                continue
            stamp = 0
            try:
                stamp = int(
                    datetime.fromisoformat(obj["timestamp"].replace("Z", "+00:00")).timestamp() * 1000
                )
            except (KeyError, AttributeError, TypeError, ValueError, OverflowError, OSError):
                pass
            if marker:
                return kind, turn, stamp
            if activity is None:
                activity = ("turn_activity", turn, stamp)
    return activity


def marker(path: Path, sid: str):
    try:
        stat = path.stat()
        return _marker(path, stat.st_size, stat.st_mtime_ns, sid)
    except OSError:
        return None


def reconcile(db, row):
    """Recover a root whose shared session ID was last written by a child in 0.2.0."""
    if row is None:
        return None
    sid = row["session_id"]
    path = Path(row["transcript_path"]) if row["transcript_path"] else None
    name = filename_id(path) if path else ""
    suspect = row["is_subagent"] or row["parent_thread_id"]
    if not suspect and (not path or name == sid):
        return row
    # A standalone child with its own ID remains independently addressable.
    meta = metadata(path) if path else {}
    actual = thread_id(meta) or name
    if not suspect and (not actual or actual == sid):
        return row
    sub, known, _, _ = role(meta)
    if actual == sid and sub and row["parent_thread_id"] != sid:
        return row
    if not (actual == sid and known and not sub):
        path = rollout_for(sid)
        if not path:
            return None if (actual and actual != sid) or row["parent_thread_id"] == sid else row
        meta = metadata(path, sid)
        sub, known, _, _ = role(meta)
        if sub or not known:
            return None
    mark = marker(path, sid)
    return store.restore_root(db, row, path, meta.get("cwd") or "", mark[1] if mark else "")


class Probe:
    def __init__(self, sid: str, idle_secs: float = 30.0):
        self.sid = sid
        self.idle_secs = idle_secs
        self._discovered = False
        self._path = None
        self._root = False

    def __call__(self, db) -> Activity:
        row = reconcile(db, store.session(db, self.sid))
        cwd = row["cwd"] if row else ""
        event = row["last_event"] if row else ""
        action = row["last_action"] if row else ""
        turn = row["last_turn_id"] if row else ""
        updated = row["updated_at_ms"] if row else 0
        recent_hook = store.now_ms() - updated <= self.idle_secs * 1000
        active_event = (
            event in ("UserPromptSubmit", "PreToolUse", "PostToolUse") or action == "stop_continue"
        )
        stopped = event in ("Stop", "SessionEnd") and action != "stop_continue"
        path = row["transcript_path"] if row else ""
        if not self._discovered or (path and self._path != Path(path)):
            self._path = Path(path) if path else rollout_for(self.sid)
            if self._path:
                meta = metadata(self._path, self.sid)
                sub, known, _, _ = role(meta)
                self._root = known and not sub
                cwd = cwd or meta.get("cwd", "")
            self._discovered = True
        root = self._root or bool(row and row["role_known"] and not row["is_subagent"])

        if self._path:
            try:
                stat = self._path.stat()
                mark = _marker(self._path, stat.st_size, stat.st_mtime_ns, self.sid)
            except OSError:
                mark = None
            if mark:
                kind, task_turn, stamp = mark
                # An open task in this thread's own rollout outranks a newer
                # foreign heartbeat. A new prompt can precede a terminal log flush.
                different = turn and task_turn and turn != task_turn
                if kind not in STARTS:
                    if not (
                        (different or not task_turn)
                        and recent_hook
                        and active_event
                        and (not stamp or updated > stamp)
                    ):
                        return Activity(False, task_turn, kind, cwd, root)
                elif not stopped or different or (stamp and stamp > updated):
                    fresh = store.now_ms() - stat.st_mtime_ns // 1_000_000 < 6 * 3600_000
                    if fresh or (recent_hook and active_event and not different):
                        return Activity(True, task_turn or turn, kind, cwd, root)
        if stopped:
            return Activity(False, turn, event, cwd)
        if active_event and recent_hook:
            return Activity(True, turn, event, cwd, root)
        return Activity(False, turn, "stale heartbeat" if active_event else "no active turn", cwd)


def workspace_target(db, cwd: str, idle_secs: float) -> str:
    """Resolve a single root thread without silently waking the wrong workspace peer."""
    rows = db.execute(
        "SELECT * FROM sessions WHERE cwd_norm=? OR parent_thread_id=session_id ORDER BY updated_at_ms DESC",
        (store.normalize_cwd(cwd),),
    )
    roots = []
    for old in rows:
        row = reconcile(db, old)
        if not row or row["is_subagent"] or row["cwd_norm"] != store.normalize_cwd(cwd):
            continue
        sid = row["session_id"]
        data = metadata(Path(row["transcript_path"]), sid) if row["transcript_path"] else {}
        sub, known, _, _ = role(data)
        if not sub and (known or row["role_known"]):
            roots.append(sid)
    live = [sid for sid in roots if Probe(sid, idle_secs)(db).live]
    matches = live or roots
    if len(matches) != 1:
        raise ValueError(
            f"Found {len(matches)} matching root sessions. Choose an exact --session from sessions."
        )
    return matches[0]
