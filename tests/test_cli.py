"""End-to-end sends using separate sender, hook and fake queue processes."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from codex_steer import install

TEXT = '  First line & "quotes" %PATH% $HOME\n--next λ 🎧\r\nlast line\n'


class ProcessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = dict(os.environ, CODEX_HOME=str(self.root), CODEX_STEER_DIR=str(self.root / "steer"))
        self.db = self.root / "steer/steer.sqlite"
        program = self.root / "steer.pyz"
        program.write_bytes(install.zipapp())
        native = os.getenv("STEER_TEST_EXE")
        self.cli = [str(Path(native).resolve())] if native else [sys.executable, "-I", str(program)]
        # As a fake native CLI "python queue --thread ..." records argv verbatim.
        (self.root / "queue").write_text(
            "import json,sys\n"
            "open('args.json','w').write(json.dumps(sys.argv))\n"
            "print('resume unavailable', file=sys.stderr)\n",
            encoding="utf-8",
        )

    def cli_run(self, *args, stdin=b"", code=0):
        p = subprocess.run(
            [*self.cli, *args], input=stdin, capture_output=True, timeout=15, cwd=self.root, env=self.env
        )
        self.assertEqual(code, p.returncode, (p.stdout, p.stderr))
        return json.loads(p.stdout)

    def event(self, name="UserPromptSubmit"):
        payload = {
            "hook_event_name": name,
            "session_id": "root",
            "turn_id": "t",
            "is_subagent": False,
            "cwd": str(self.root),
        }
        return self.cli_run("hook", stdin=json.dumps(payload).encode())

    def start(self, timeout=10):
        self.event()
        p = subprocess.Popen(
            [
                *self.cli,
                "send",
                "--session",
                "root",
                "--poll",
                ".03",
                "--timeout",
                str(timeout),
                "--json",
                "--message",
                TEXT,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.root,
            env=self.env,
        )
        self.addCleanup(self.cleanup_process, p)
        until = time.monotonic() + 6
        conn = sqlite3.connect(self.db, isolation_level=None)
        try:
            while time.monotonic() < until:
                if conn.execute("SELECT 1 FROM messages WHERE status='pending'").fetchone():
                    return p
                if p.poll() is not None:
                    self.fail(p.communicate())
                time.sleep(0.02)
        finally:
            conn.close()
        self.fail("sender never enqueued")

    @staticmethod
    def cleanup_process(p):
        if p.poll() is None:
            p.kill()
        p.communicate(timeout=5)

    def test_live_multiline_and_hook_receipt(self):
        p = self.start()
        value = self.event("PostToolUse")["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(value.endswith(TEXT))
        out, err = p.communicate(timeout=5)
        self.assertEqual(0, p.returncode, err)
        self.assertEqual("hook", json.loads(out)["route"])
        self.assertFalse((self.root / "args.json").exists())

    def test_shared_id_while_sender_polls_across_processes(self):
        folder = self.root / "sessions/2026/12/29"
        folder.mkdir(parents=True)

        def transcript(thread, turn):
            meta = dict(id=thread, session_id="root", source="cli", cwd=str(self.root))
            if thread != "root":
                meta.update(
                    thread_source="subagent",
                    parent_thread_id="root",
                    source={"subagent": {"thread_spawn": {"parent_thread_id": "root"}}},
                )
            path = folder / f"rollout-date-{thread}.jsonl"
            path.write_text(
                json.dumps(dict(type="session_meta", payload=meta))
                + "\n"
                + json.dumps(dict(type="event_msg", payload=dict(type="task_started", turn_id=turn)))
                + "\n"
            )
            return dict(
                session_id="root", turn_id=turn, transcript_path=str(path), tool_name="view_image"
            )

        def fire(payload, event):
            return self.cli_run("hook", stdin=json.dumps(dict(payload, hook_event_name=event)).encode())

        def child(i):
            payload = transcript(f"child-{i}", f"other-{i}")
            if i:
                payload.update(agent_id=f"child-{i}", agent_type="default")
            for name in ("PreToolUse", "PostToolUse", "Stop"):
                self.assertEqual({}, fire(payload, name))

        root = transcript("root", "t")
        p = self.start(timeout=40)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(child, range(4)))
        sessions = self.cli_run("sessions", "--json")["sessions"]
        self.assertEqual(
            [("root", "root", True, "t")],
            [(r["thread"], r["role"], r["live"], r["turn_id"]) for r in sessions],
        )
        self.assertIsNone(p.poll())
        pending = self.cli_run("pending", "--json")["messages"]
        self.assertEqual(["t"], [r["target_turn_id"] for r in pending])
        self.assertTrue(
            fire(root, "PostToolUse")["hookSpecificOutput"]["additionalContext"].endswith(TEXT)
        )
        out, err = p.communicate(timeout=6)
        self.assertEqual(0, p.returncode, (out, err))
        receipt = json.loads(out)
        self.assertEqual(("hook", "root", "t"), (receipt["route"], receipt["thread"], receipt["turn"]))
        self.assertEqual([], self.cli_run("pending", "--json")["messages"])
        self.assertEqual({}, fire(root, "Stop"))
        self.assertFalse((self.root / "args.json").exists())

    def test_idle_utf8_stdin_native_argv_and_no_duplicate(self):
        result = self.cli_run(
            "send",
            "--session",
            "root",
            "--stdin",
            "--codex-bin",
            sys.executable,
            "--json",
            stdin=TEXT.encode(),
        )
        argv = json.loads((self.root / "args.json").read_text())
        self.assertEqual(["queue", "--thread", "root", "--message", TEXT, "--resume"], argv)
        self.assertEqual("queued", result["status"])
        self.assertEqual("resume unavailable", result["warning"])
        self.assertEqual([], self.cli_run("pending", "--all", "--json")["messages"])

    def test_explicit_queue_file_and_remote_are_exact(self):
        path = self.root / "sample text.txt"
        path.write_bytes(TEXT.encode("utf-8-sig"))
        self.cli_run(
            "--json",
            "queue",
            "--thread",
            "root",
            "--message-file",
            path,
            "--remote",
            "ws://localhost:1234",
            "--codex-bin",
            sys.executable,
        )
        argv = json.loads((self.root / "args.json").read_text())
        self.assertEqual(
            ["queue", "--thread", "root", "--message", TEXT, "--remote", "ws://localhost:1234"], argv
        )
        self.assertFalse(self.db.exists())

    def test_explicit_cancel_does_not_wake(self):
        p = self.start()
        self.assertEqual(1, self.cli_run("cancel", "1", "--json")["cancelled"])
        out, _ = p.communicate(timeout=5)
        self.assertEqual(4, p.returncode, out)
        self.assertEqual({}, self.event("PostToolUse"))

    def test_sender_kill_swept_before_hook(self):
        p = self.start()
        p.kill()
        p.wait(timeout=5)
        self.assertEqual({}, self.event("PostToolUse"))
        self.assertEqual(
            "cancelled", self.cli_run("pending", "--all", "--json")["messages"][0]["status"]
        )

    def test_cli_timeout_cancels(self):
        self.event()
        result = self.cli_run(
            "send", "--session", "root", "--timeout", ".15", "--json", "--stdin", stdin=b"test", code=124
        )
        self.assertFalse(result["ok"])
        self.assertEqual({}, self.event("Stop"))
        self.assertEqual(
            "cancelled", self.cli_run("pending", "--all", "--json")["messages"][0]["status"]
        )

    def test_malformed_and_large_hook_input(self):
        self.assertEqual({}, self.cli_run("hook", stdin=b"invalid"))
        raw = {"hook_event_name": "SessionStart", "session_id": "root", "irrelevant": "x" * 1_000_000}
        self.assertEqual({}, self.cli_run("hook", stdin=json.dumps(raw).encode()))
        self.assertTrue(self.cli_run("sessions", "--hooks-only", "--json")["sessions"])

    def test_usage_errors_are_machine_readable_and_do_not_send(self):
        self.assertFalse(self.cli_run("send", "--json", "--stdin", code=2)["ok"])
        self.assertFalse(self.cli_run("wake", "--thread", "root", "--json", "--stdin", code=2)["ok"])
        self.assertFalse(
            self.cli_run("queue", "--thread", "root", "--json", "--stdin", stdin=b"\xff", code=2)["ok"]
        )
        self.assertFalse(self.db.exists())
