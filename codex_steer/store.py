"""The mailbox and its compare-and-set transitions. Compatible with the prototype DB."""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def get_codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()


def get_state_dir() -> Path:
    return Path(os.environ.get("CODEX_STEER_DIR") or get_codex_home() / "steer").expanduser().absolute()


def get_db_path() -> Path:
    return get_state_dir() / "steer.sqlite"


def normalize_cwd(cwd: str | None) -> str:
    return os.path.normcase(os.path.abspath(os.path.expanduser(cwd))) if cwd else ""


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_type TEXT NOT NULL CHECK (target_type IN ('session', 'cwd', 'all')),
    target_value TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('normal', 'urgent')),
    include_subagents INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'delivered', 'cancelled')),
    created_at_ms INTEGER NOT NULL,
    delivered_at_ms INTEGER,
    delivered_session_id TEXT,
    delivered_turn_id TEXT,
    delivered_event TEXT,
    delivered_tool TEXT
);

CREATE INDEX IF NOT EXISTS idx_messages_pending
    ON messages(status, priority, target_type, target_value, id);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY NOT NULL,
    cwd TEXT NOT NULL DEFAULT '',
    cwd_norm TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    transcript_path TEXT NOT NULL DEFAULT '',
    is_subagent INTEGER NOT NULL DEFAULT 0,
    parent_thread_id TEXT,
    agent_label TEXT,
    last_turn_id TEXT NOT NULL DEFAULT '',
    last_event TEXT NOT NULL DEFAULT '',
    last_tool_name TEXT NOT NULL DEFAULT '',
    stop_blocks_turn_id TEXT NOT NULL DEFAULT '',
    stop_blocks_count INTEGER NOT NULL DEFAULT 0,
    first_seen_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_updated
    ON sessions(updated_at_ms DESC);

CREATE TABLE IF NOT EXISTS hook_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    event_name TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT 'noop',
    delivered_ids TEXT NOT NULL DEFAULT '',
    latency_ms INTEGER NOT NULL DEFAULT 0
);
"""

# Additive migration keeps previous receipts, host sessions and hook counters.
EXTRA_COLUMNS = {
    "messages": {
        "target_turn_id": "TEXT",
        "expires_at_ms": "INTEGER",
        "owner_pid": "INTEGER",
        "reason": "TEXT",
        "root_only": "INTEGER NOT NULL DEFAULT 0",
    },
    "sessions": {
        "last_action": "TEXT",
        "role_known": "INTEGER NOT NULL DEFAULT 0",
    },
}


@contextmanager
def transaction(db: sqlite3.Connection):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or get_db_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    db = sqlite3.connect(str(path), isolation_level=None, timeout=5.0)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        if db.execute("PRAGMA user_version").fetchone()[0] < 1:
            with transaction(db):
                # executescript() would implicitly commit and release the migration lock.
                for statement in SCHEMA_SQL.split(";"):
                    if statement.strip():
                        db.execute(statement)
                for table, extra in EXTRA_COLUMNS.items():
                    names = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
                    for name, definition in extra.items():
                        if name not in names:
                            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                db.execute("PRAGMA user_version=1")
        return db
    except BaseException:
        db.close()
        raise


def session(db, session_id):
    return db.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()


def restore_root(db, old, path, cwd, turn):
    """Discard a pre-0.2.1 child heartbeat only if it hasn't changed since inspection."""
    db.execute(
        """UPDATE sessions SET transcript_path=?,cwd=?,cwd_norm=?,is_subagent=0,role_known=1,
           parent_thread_id=NULL,agent_label=NULL,model='',last_turn_id=?,last_event='',
           last_tool_name='',last_action='',stop_blocks_count=0,stop_blocks_turn_id=''
           WHERE session_id=? AND transcript_path=? AND updated_at_ms=? AND last_turn_id=?""",
        (
            str(path),
            cwd,
            normalize_cwd(cwd),
            turn,
            old["session_id"],
            old["transcript_path"],
            old["updated_at_ms"],
            old["last_turn_id"],
        ),
    )
    return session(db, old["session_id"])


def message(db, message_id):
    return db.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()


def cancel(db, message_id: int, reason: str) -> bool:
    """Only a sender that changes this exact pending row may fall back to queue."""
    cursor = db.execute(
        "UPDATE messages SET status='cancelled', reason=? WHERE id=? AND status='pending'",
        (reason, message_id),
    )
    return cursor.rowcount == 1


def owner_alive(pid: int) -> bool:
    """Handle uncatchable process termination as well as normal signal cleanup."""
    if pid == os.getpid():
        return True
    if pid <= 0:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) on Windows would actually terminate the process.
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE only
        if not handle:
            return ctypes.get_last_error() == 5  # access denied
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def reap(db):
    now = now_ms()
    db.execute(
        "UPDATE messages SET status='cancelled', reason='timeout' "
        "WHERE status='pending' AND expires_at_ms <= ?",
        (now,),
    )
    for row in db.execute(
        "SELECT DISTINCT owner_pid FROM messages WHERE status='pending' AND owner_pid IS NOT NULL"
    ).fetchall():
        if not owner_alive(row[0]):
            db.execute(
                "UPDATE messages SET status='cancelled',reason='sender exited' "
                "WHERE status='pending' AND owner_pid=?",
                (row[0],),
            )


def enqueue_message(
    db,
    *,
    target_type: str,
    target_value: str,
    text: str,
    priority: str = "normal",
    include_subagents: bool = False,
    turn_id: str = "",
    expires_at_ms: int | None = None,
    owner_pid: int | None = None,
    root_only: bool = False,
) -> int:
    if target_type == "cwd":
        target_value = normalize_cwd(target_value)
        include_subagents = False
    if target_type == "all":
        target_value = "*"
    if not target_value or not text.strip():
        raise ValueError("Target and message must be nonempty")
    return db.execute(
        """INSERT INTO messages(target_type,target_value,text,priority,include_subagents,
                     created_at_ms,target_turn_id,expires_at_ms,owner_pid,root_only)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (
            target_type,
            target_value,
            text,
            priority,
            int(include_subagents),
            now_ms(),
            turn_id or None,
            expires_at_ms,
            owner_pid,
            int(root_only),
        ),
    ).lastrowid


def eligible(db, *, sid, turn, cwd, root, urgent_only=False):
    """Called inside one writer transaction by the hook."""
    return db.execute(
        """SELECT id, priority, text FROM messages
           WHERE status='pending' AND (expires_at_ms IS NULL OR expires_at_ms > ?)
             AND (target_turn_id IS NULL OR target_turn_id=?)
             AND (?=0 OR priority='urgent')
             AND ((target_type='session' AND target_value=? AND (root_only=0 OR ?=1))
               OR (target_type='cwd' AND target_value=? AND ?=1)
               OR (target_type='all' AND (?=1 OR include_subagents=1)))
           ORDER BY CASE priority WHEN 'urgent' THEN 0 ELSE 1 END, id""",
        (now_ms(), turn, urgent_only, sid, root, normalize_cwd(cwd), root, root),
    ).fetchall()


def delivered(db, rows, *, sid, turn, event, tool):
    now = now_ms()
    for row in rows:
        updated = db.execute(
            """UPDATE messages SET status='delivered',delivered_at_ms=?,delivered_session_id=?,
                        delivered_turn_id=?,delivered_event=?,delivered_tool=?
               WHERE id=? AND status='pending' AND (expires_at_ms IS NULL OR expires_at_ms>?)""",
            (now, sid, turn, event, tool, row["id"], now),
        )
        if updated.rowcount != 1:
            raise RuntimeError("Message no longer pending or expired")


def heartbeat(db, *, sid, cwd, model, path, is_sub, known, parent, label, turn, event, tool, action):
    ts = now_ms()
    db.execute(
        """INSERT INTO sessions(session_id,cwd,cwd_norm,model,transcript_path,is_subagent,role_known,
               parent_thread_id,agent_label,last_turn_id,last_event,last_tool_name,last_action,
               first_seen_ms,updated_at_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(session_id) DO UPDATE SET
             cwd=coalesce(nullif(excluded.cwd,''),cwd),
             cwd_norm=coalesce(nullif(excluded.cwd_norm,''),cwd_norm),
             model=coalesce(nullif(excluded.model,''),model),
             transcript_path=coalesce(nullif(excluded.transcript_path,''),transcript_path),
             is_subagent=excluded.is_subagent,role_known=excluded.role_known,
             parent_thread_id=excluded.parent_thread_id,agent_label=excluded.agent_label,
             last_turn_id=excluded.last_turn_id,last_event=excluded.last_event,
             last_tool_name=excluded.last_tool_name,last_action=excluded.last_action,
             updated_at_ms=excluded.updated_at_ms""",
        (
            sid,
            cwd,
            normalize_cwd(cwd),
            model,
            path,
            int(is_sub),
            int(known),
            parent,
            label,
            turn,
            event,
            tool,
            action,
            ts,
            ts,
        ),
    )
    if action == "stop_continue":
        db.execute(
            """UPDATE sessions SET stop_blocks_count=CASE WHEN stop_blocks_turn_id=?
               THEN stop_blocks_count+1 ELSE 1 END, stop_blocks_turn_id=? WHERE session_id=?""",
            (turn, turn, sid),
        )


def record_event(db, sid, turn, cwd, event, tool, action, ids, elapsed):
    db.execute(
        """INSERT INTO hook_events(ts_ms,event_name,session_id,turn_id,tool_name,cwd,
                  action,delivered_ids,latency_ms) VALUES(?,?,?,?,?,?,?,?,?)""",
        (now_ms(), event, sid, turn, tool, cwd, action, ",".join(map(str, ids)), elapsed),
    )
    db.execute(
        "DELETE FROM hook_events WHERE id <= (SELECT id FROM hook_events ORDER BY id DESC LIMIT 1 OFFSET 500)"
    )
