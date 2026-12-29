"""Console interface. Use --json and --stdin when invoking from another app."""

from __future__ import annotations

import argparse
import json
import math
import signal
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path

from . import __version__, delivery, hook, install, liveness, native, store


class CommandParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


class Aborted(KeyboardInterrupt):
    def __init__(self, number):
        self.number = number


@contextmanager
def cancel_on_signal():
    def abort(signum, frame):
        raise Aborted(signum)

    previous = {}
    try:
        for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
            if hasattr(signal, name):
                sig = getattr(signal, name)
                previous[sig] = signal.signal(sig, abort)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def seconds(value):
    n = float(value)
    if not math.isfinite(n) or n <= 0 or n > 86400:
        raise argparse.ArgumentTypeError("Expected seconds greater than 0 and at most 86400.")
    return n


def positive(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("Expected a positive integer.")
    return n


def prompt(args):
    if (
        bool(args.words) + args.stdin + (args.message_file is not None) + (args.message is not None)
    ) != 1:
        raise ValueError("Supply message words, --message, --stdin, or --message-file exactly once.")
    if args.stdin or args.message_file is not None:
        raw = sys.stdin.buffer.read() if args.stdin else args.message_file.read_bytes()
        text = raw.decode("utf-8-sig")
    else:
        text = args.message if args.message is not None else " ".join(args.words)
    if not text.strip() or "\0" in text:
        raise ValueError("Expected a nonempty message without NUL characters.")
    return text


def build_parser():
    parser = CommandParser(
        prog="codex-steer", description="Steer a live Codex thread or queue input for an idle one."
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    parser.add_argument("--json", action="store_true", help="Print one JSON result.")
    commands = parser.add_subparsers(dest="cmd", required=True)

    def command(name, description, **kwargs):
        p = commands.add_parser(name, help=description, description=description, **kwargs)
        p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        return p

    def message_args(p):
        p.add_argument("--codex-bin", help="Path to the native Codex CLI.")
        p.add_argument("--remote", help="App-server endpoint for the native queue only.")
        p.add_argument(
            "--timeout", type=seconds, default=60.0, help="Total wait in seconds (default 60)."
        )
        src = p.add_mutually_exclusive_group()
        src.add_argument(
            "--stdin", action="store_true", help="Read UTF-8 text to EOF, preserving newlines."
        )
        src.add_argument("--message-file", type=Path, help="Read a UTF-8 message from disk.")
        src.add_argument("--message", "-m", help="Pass one complete message.")
        p.add_argument("words", nargs="*", metavar="TEXT")

    p = command("send", "Steer a live turn or queue and resume an idle thread.", aliases=["steer"])
    targets = p.add_mutually_exclusive_group(required=True)
    targets.add_argument("--session", "--thread", help="Exact thread ID for liveness checks.")
    targets.add_argument("--cwd", help="Resolve a unique root session in this workspace.")
    targets.add_argument(
        "--all", action="store_true", help="First eligible live hook only. Never broadcast or wake."
    )
    p.add_argument("--urgent", action="store_true", help="Deny the next tool call to steer immediately.")
    p.add_argument("--include-subagents", action="store_true", help="Allow --all to reach a subagent.")
    p.add_argument(
        "--idle-secs", type=seconds, default=30.0, help="Heartbeat lifetime if no rollout is available."
    )
    p.add_argument(
        "--poll",
        "--poll-interval",
        type=seconds,
        default=0.25,
        help="Receipt polling interval in seconds.",
    )
    p.add_argument(
        "--wake-if-idle", action="store_true", help="Compatibility flag. Already enabled by default."
    )
    message_args(p)

    for cmd, description in (
        ("queue", "Queue without steering. Use --resume to request a wake."),
        ("wake", "Queue with a resume request, bypassing the inbox."),
    ):
        p = command(cmd, description)
        p.add_argument("--thread", "--session", required=True, help="Thread ID or exact session name.")
        p.add_argument("--cwd", help="Working directory for the local Codex queue.")
        p.add_argument("--resume", action=argparse.BooleanOptionalAction, default=cmd == "wake")
        message_args(p)

    for name, desc in (
        ("sessions", "Show recent sessions and activity."),
        ("events", "Show recent hook events without message contents."),
        ("pending", "Show the hook inbox and delivery receipts."),
    ):
        p = command(name, desc)
        p.add_argument("--limit", type=positive, default=20)
        if name == "sessions":
            p.add_argument("--hooks-only", action="store_true")
            p.add_argument("--include-subagents", action="store_true")
            p.add_argument("--idle-secs", type=seconds, default=30.0)
        if name == "pending":
            p.add_argument(
                "--all", action="store_true", help="Include delivered and cancelled messages."
            )

    p = command("cancel", "Cancel a pending inbox message.")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("id", nargs="?", type=positive)
    target.add_argument("--all-pending", action="store_true")

    p = command(
        "install", "Install the CLI in CODEX_HOME/bin and configure hooks. Review trust separately."
    )
    p.add_argument("--timeout", type=positive, default=15, help="Per-hook timeout in seconds.")
    p.add_argument("--python", help="Interpreter for a Python-based installation.")
    p.add_argument("--skill", action="store_true", help="Also install the codex-steer skill.")
    p.add_argument(
        "--bin-only", action="store_true", help="Install the CLI without changing hook configuration."
    )
    command("uninstall", "Remove only codex-steer hooks. Keep the CLI, skill and inbox.")
    for name in ("status", "doctor"):
        p = command(
            name,
            "Inspect configuration and hook trust."
            if name == "status"
            else "Check all five hooks with Codex. Exit 3 unless enabled and trusted.",
        )
        p.add_argument("--codex-bin")
        p.add_argument(
            "--check-rpc",
            action="store_true",
            default=name == "doctor",
            help="Read trust and enablement from the Codex hooks/list RPC.",
        )
    command("hook", "Read one Codex lifecycle event from stdin.")
    return parser


def sessions(db, args):
    candidates = {}
    for old in db.execute("SELECT * FROM sessions ORDER BY updated_at_ms DESC").fetchall():
        row = liveness.reconcile(db, old)
        if row:
            candidates[row["session_id"]] = dict(row)
    if not args.hooks_only:
        for row in liveness.recent(args.limit, args.include_subagents):
            current = candidates.setdefault(row["session_id"], row)
            current["updated_at_ms"] = max(current["updated_at_ms"], row["updated_at_ms"])
    output = []
    for r in sorted(candidates.values(), key=lambda r: -r["updated_at_ms"]):
        sid = r["session_id"]
        if not r.get("role_known") and r["transcript_path"]:
            sub, known, _, _ = liveness.role(liveness.metadata(Path(r["transcript_path"]), sid))
            r["is_subagent"] = sub or r["is_subagent"]
            r["role_known"] = known
        if not args.include_subagents and r["is_subagent"]:
            continue
        state = liveness.Probe(sid, args.idle_secs)(db)
        output.append(
            {
                "thread": sid,
                "cwd": r["cwd"],
                "live": state.live,
                "activity": state.source,
                "role": "subagent" if r["is_subagent"] else "root" if r["role_known"] else "unknown",
                "turn": state.turn,
                "turn_id": state.turn,
                "updated_at_ms": r["updated_at_ms"],
            }
        )
        if len(output) >= args.limit:
            break
    return output


def execute(args):
    cmd = args.cmd
    if cmd == "install":
        return install.configure(
            timeout=args.timeout, python=args.python, skill=args.skill, bin_only=args.bin_only
        )
    if cmd == "uninstall":
        return install.configure(remove=True)
    if cmd in ("queue", "wake"):
        return native.queue(
            thread=args.thread,
            text=prompt(args),
            resume=args.resume,
            remote=args.remote,
            codex_bin=args.codex_bin,
            cwd=args.cwd,
            timeout=args.timeout,
        )
    text = prompt(args) if cmd in ("send", "steer") else None
    with closing(store.connect()) as db:
        with store.transaction(db):
            store.reap(db)
        if text is not None:

            def report(mid):
                if not args.json:
                    print(
                        f"Waiting for hook receipt #{mid}. Cancel with codex-steer cancel {mid}.",
                        file=sys.stderr,
                        flush=True,
                    )

            with cancel_on_signal():
                return delivery.send(
                    db,
                    text=text,
                    session=args.session.strip() if args.session else None,
                    cwd=args.cwd,
                    all_sessions=args.all,
                    urgent=args.urgent,
                    include_subagents=args.include_subagents,
                    timeout=args.timeout,
                    idle_secs=args.idle_secs,
                    poll=args.poll,
                    codex_bin=args.codex_bin,
                    remote=args.remote,
                    report=report,
                )
        if cmd == "sessions":
            return {"sessions": sessions(db, args)}
        if cmd == "cancel":
            if args.all_pending:
                n = db.execute(
                    "UPDATE messages SET status='cancelled',reason='manual' WHERE status='pending'"
                ).rowcount
            else:
                n = int(store.cancel(db, args.id, "manual"))
            return {"cancelled": n}
        if cmd == "pending":
            where = "" if args.all else "WHERE status='pending'"
            rows = db.execute(f"SELECT * FROM messages {where} ORDER BY id DESC LIMIT ?", (args.limit,))
            return {"messages": [dict(r) for r in rows]}
        if cmd == "events":
            rows = db.execute("SELECT * FROM hook_events ORDER BY id DESC LIMIT ?", (args.limit,))
            return {"events": [dict(r) for r in rows]}
        if cmd in ("status", "doctor"):
            result = install.inspect_hooks(args.check_rpc, args.codex_bin)
            result["database"] = str(store.get_db_path())
            result["pending"] = db.execute(
                "SELECT count(*) FROM messages WHERE status='pending'"
            ).fetchone()[0]
            return result
    raise ValueError("Unknown command")


def display(data):
    if data.get("route") == "hook":
        print(f"Steering #{data['id']} delivered to {data['thread']} via {data['event']}.")
    elif data.get("route") == "queue":
        if "fallback_from" in data:
            print(f"Turn ended. Cancelled hook entry #{data['fallback_from']} before queueing.")
        print(
            f"Queued on {data['thread']}." + (" Resume requested." if data["resume_requested"] else "")
        )
        if data["output"]:
            print(data["output"])
        if data["warning"]:
            print(data["warning"], file=sys.stderr)
    elif "sessions" in data:
        for row in data["sessions"]:
            print(
                row["thread"],
                row["role"],
                "live" if row["live"] else "idle",
                row["activity"],
                row["cwd"],
            )
    elif "messages" in data:
        for r in data["messages"]:
            print(
                f"#{r['id']} {r['status']} {r['priority']} {r['target_value']} "
                f"{r['reason'] or r['delivered_event'] or ''}\n  {r['text']}"
            )
        if not data["messages"]:
            print("No matching inbox messages.")
    elif "events" in data:
        for r in data["events"]:
            print(
                r["ts_ms"],
                r["session_id"],
                r["event_name"],
                r["tool_name"],
                r["action"],
                r["delivered_ids"],
            )
    else:
        for key, value in data.items():
            if key == "hooks" and isinstance(value, dict):
                for event, item in value.items():
                    print(
                        event,
                        item["config"],
                        item["trust"],
                        "disabled" if item.get("enabled") is False else "",
                    )
            elif key == "argv":
                print("Command", *value)
            elif key == "next_step":
                print(value)
            elif value is not None:
                print(key.replace("_", " ").capitalize(), value)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["hook"]:
        return hook.main()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    json_output = "--json" in argv
    try:
        args = build_parser().parse_args(argv)
        json_output = args.json
        if args.cmd == "hook":
            return hook.main()
        data = execute(args)
        code = 3 if args.cmd == "doctor" and not data["ready"] else 0
        if args.json:
            print(json.dumps({"ok": not code, **data}, ensure_ascii=False))
        else:
            display(data)
        return code
    except KeyboardInterrupt as exc:
        code, detail = (
            128 + getattr(exc, "number", 2),
            "Delivery interrupted. Check receipts before resending.",
        )
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        code = (
            124
            if isinstance(exc, TimeoutError)
            else 2
            if isinstance(exc, ValueError)
            else 4
            if isinstance(exc, delivery.Cancelled)
            else 1
        )
        detail = str(exc)
    if json_output:
        print(json.dumps({"ok": False, "error": detail, "exit_code": code}))
    else:
        print(detail, file=sys.stderr)
    return code
