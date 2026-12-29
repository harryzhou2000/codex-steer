"""Read only lifecycle markers and metadata from local Codex rollouts."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from . import store


@dataclass(frozen=True)
class Activity:
    live: bool
    turn: str = ""
    source: str = "no activity"
    cwd: str = ""


def role(data: dict) -> tuple[bool, bool, str | None, str | None]:
    """Return (subagent, known role, parent, nickname) for a hook or session_meta."""
    source = data.get("source")
    parent = data.get("parent_thread_id") or data.get("parentThreadId")
    label = data.get("agent_nickname") or data.get("agent_role")
    sub = bool(parent or data.get("is_subagent") or data.get("agent_id"))
    if isinstance(source, dict):
        for field in ("subagent", "subAgent", "sub_agent"):
            if field in source:
                sub = True
                info = source[field]
                spawn = info.get("thread_spawn", {}) if isinstance(info, dict) else {}
                if isinstance(spawn, dict):
                    parent = parent or spawn.get("parent_thread_id")
                    label = label or spawn.get("agent_nickname") or spawn.get("agent_path")
        source = source.get("type")
    for value in (source, data.get("thread_source"), data.get("threadSource")):
        if isinstance(value, str) and value.lower().replace("_", "").startswith("subagent"):
            sub = True
    known = sub or data.get("is_subagent") is False or bool(data.get("source"))
    return sub, known, parent, label


def metadata(path: Path, sid: str = "") -> dict:
    try:
        with path.open("rb") as f:
            for _ in range(5):
                raw = f.readline(8 << 20)
                if not raw:
                    break
                if b'"session_meta"' not in raw:
                    continue
                entry = json.loads(raw)
                if isinstance(entry, dict) and entry.get("type") == "session_meta":
                    data = entry.get("payload")
                    if isinstance(data, dict) and (
                        not sid or sid in (data.get("id"), data.get("session_id"))
                    ):
                        return data
    except (OSError, ValueError):
        pass
    return {}


def rollout_for(sid: str) -> Path | None:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", sid):
        return None
    root = store.get_codex_home() / "sessions"
    candidates = root.glob(f"*/*/*/rollout-*-{sid}.jsonl")
    return next((path for path in candidates if metadata(path, sid)), None)


def recent(limit: int):
    root = store.get_codex_home() / "sessions"
    paths = []
    for path in root.glob("*/*/*/*.jsonl"):
        try:
            paths.append((path.stat().st_mtime_ns // 1_000_000, path))
        except OSError:
            continue
    for ts, path in sorted(paths, reverse=True)[:limit]:
        data = metadata(path)
        if data.get("id"):
            sub, known, _, label = role(data)
            yield {
                "session_id": data["id"],
                "cwd": data.get("cwd", ""),
                "is_subagent": sub,
                "role_known": known,
                "agent_label": label,
                "updated_at_ms": ts,
                "transcript_path": str(path),
            }


def _backwards(f, size):
    """Read from the end. Skip large unrelated tool outputs without decoding them."""
    tail = b""
    position = size
    while position:
        count = min(65536, position)
        position -= count
        f.seek(position)
        parts = f.read(count).split(b"\n")
        parts[-1] += tail
        tail = parts[0][: 8 << 20]
        yield from reversed(parts[1:])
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


@lru_cache(maxsize=64)
def _marker(path: Path, size: int, mtime_ns: int):
    with path.open("rb") as f:
        for raw in _backwards(f, size):
            if b'"event_msg"' not in raw[:512] or not (b'"task_' in raw or b'"turn_' in raw):
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue  # partially written last line
            if not isinstance(obj, dict) or obj.get("type") != "event_msg":
                continue
            data = obj.get("payload")
            if not isinstance(data, dict) or data.get("type") not in _EVENTS:
                continue
            stamp = 0
            try:
                stamp = int(
                    datetime.fromisoformat(obj["timestamp"].replace("Z", "+00:00")).timestamp() * 1000
                )
            except (KeyError, AttributeError, ValueError, OverflowError, OSError):
                pass
            return data["type"], data.get("turn_id") or "", stamp
    return None


class Probe:
    def __init__(self, sid: str, idle_secs: float = 30.0):
        self.sid = sid
        self.idle_secs = idle_secs
        self._discovered = False
        self._path = None

    def __call__(self, db) -> Activity:
        row = store.session(db, self.sid)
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
        if path:
            self._path = Path(path)
        elif not self._discovered:
            self._path = rollout_for(self.sid)
            self._discovered = True

        if self._path:
            try:
                stat = self._path.stat()
                mark = _marker(self._path, stat.st_size, stat.st_mtime_ns)
            except OSError:
                mark = None
            if mark:
                kind, task_turn, stamp = mark
                # Rollout flush can lag the first hook of a new turn.
                different = turn and task_turn and turn != task_turn
                newer_hook = different and (updated > stamp if stamp else recent_hook)
                if not newer_hook:
                    if kind not in ("task_started", "turn_started"):
                        if not (
                            not task_turn and stamp and updated > stamp and active_event and recent_hook
                        ):
                            return Activity(False, task_turn, kind, cwd)
                    elif not stopped or different or (stamp and stamp > updated):
                        # A long command may produce no hooks for minutes. Bound abandoned rollouts.
                        fresh = store.now_ms() - stat.st_mtime_ns // 1_000_000 < 6 * 3600_000
                        if fresh or (recent_hook and active_event):
                            return Activity(True, task_turn or turn, kind, cwd)
        if stopped:
            return Activity(False, turn, event, cwd)
        if active_event and recent_hook:
            return Activity(True, turn, event, cwd)
        return Activity(False, turn, "stale heartbeat" if active_event else "no active turn", cwd)


def workspace_target(db, cwd: str, idle_secs: float) -> str:
    """Resolve a single root thread without silently waking the wrong workspace peer."""
    rows = db.execute(
        "SELECT * FROM sessions WHERE cwd_norm=? AND is_subagent=0 ORDER BY updated_at_ms DESC",
        (store.normalize_cwd(cwd),),
    )
    roots = []
    for row in rows:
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
