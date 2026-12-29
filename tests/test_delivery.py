import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codex_steer import delivery, hook, liveness, native, store


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = patch.dict(os.environ, CODEX_HOME=str(self.home), CODEX_STEER_DIR=str(self.home / "steer"))
        env.start()
        self.addCleanup(env.stop)
        self.db = store.connect()
        self.addCleanup(self.db.close)
        self.queue = Mock(return_value={"route": "queue"})
        self.cwd = str(self.home / "project")
        self.path = self.home / "sessions/2026/12/28/rollout-date-root.jsonl"
        self.path.parent.mkdir(parents=True)
        self.log({"type": "session_meta", "payload": {"id": "root", "source": "cli", "cwd": self.cwd}})

    def log(self, item):
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(item) + "\n")

    def marker(self, kind, turn="t"):
        self.log({"type": "event_msg", "payload": {"type": kind, "turn_id": turn}})

    def event(self, name="PostToolUse", sid="root", turn="t", emit=None, **extra):
        return hook.handle_payload(
            dict(
                session_id=sid,
                turn_id=turn,
                cwd=self.cwd,
                hook_event_name=name,
                transcript_path=str(self.path),
                tool_name="exec",
                **extra,
            ),
            emit=emit,
        )

    def send(self, **kwargs):
        return delivery.send(
            self.db,
            **dict(
                {"session": "root", "text": "next", "timeout": 1, "poll": 0.01, "queue": self.queue},
                **kwargs,
            ),
        )

    def last(self):
        return self.db.execute("SELECT * FROM messages ORDER BY id DESC LIMIT 1").fetchone()

    def test_live_heartbeat_claim_and_no_duplicate(self):
        self.event("UserPromptSubmit")

        def during(mid):
            self.assertEqual("pending", self.last()["status"])
            self.assertEqual({}, self.event("PreToolUse"))
            self.assertEqual({}, self.event(sid="somebody-else"))
            context = self.event()["hookSpecificOutput"]
            self.assertEqual(f"[EXTERNAL STEERING MESSAGE] (#{mid}): next", context["additionalContext"])
            self.assertEqual({}, self.event("Stop"))

        result = self.send(report=during)
        self.assertEqual(("hook", "PostToolUse"), (result["route"], result["event"]))
        self.queue.assert_not_called()

    def test_urgent_denies_pretool(self):
        self.event("PreToolUse")

        def during(_):
            answer = self.event("PreToolUse")["hookSpecificOutput"]
            self.assertEqual("deny", answer["permissionDecision"])
            self.assertIn("next", answer["permissionDecisionReason"])
            self.assertEqual({}, self.event())

        self.assertEqual("PreToolUse", self.send(urgent=True, report=during)["event"])
        self.queue.assert_not_called()

    def test_stop_blocks_once_and_continuation_is_live(self):
        self.event("UserPromptSubmit")

        def during(_):
            self.assertEqual("block", self.event("Stop")["decision"])
            self.assertTrue(liveness.Probe("root")(self.db).live)

        self.assertEqual("Stop", self.send(report=during)["event"])
        self.assertEqual({}, self.event("Stop", stop_hook_active=True))
        self.assertFalse(liveness.Probe("root")(self.db).live)

    def test_stop_limit_is_atomic_and_falls_back(self):
        self.event("UserPromptSubmit")
        with patch.dict(os.environ, CODEX_STEER_MAX_STOP_CONTINUATIONS="0"):
            result = self.send(report=lambda _: self.event("Stop", stop_hook_active=True))
        self.assertEqual("queue", result["route"])
        self.assertEqual("queue fallback", self.last()["reason"])
        self.queue.assert_called_once()

    def test_no_activity_or_session_start_queues_without_inbox(self):
        for name in (None, "SessionStart", "Stop"):
            if name:
                self.event(name)
            self.assertEqual("queue", self.send()["route"])
            self.assertIsNone(self.last())
            self.assertTrue(self.queue.call_args.kwargs["resume"])
            self.assertEqual("root", self.queue.call_args.kwargs["thread"])
        self.assertEqual(3, self.queue.call_count)

    def test_stale_heartbeat_direct_queue(self):
        self.event()
        self.db.execute("UPDATE sessions SET updated_at_ms=0")
        self.send()
        self.queue.assert_called_once()
        self.assertIsNone(self.last())

    def test_rollout_only_then_finished_when_inbox_pending(self):
        self.marker("task_started")
        self.log({"type": "response_item", "payload": {"text": "x" * 130000}})
        result = self.send(report=lambda _: self.marker("task_complete"))
        self.assertEqual(self.last()["id"], result["fallback_from"])
        self.assertEqual("cancelled", self.last()["status"])
        self.queue.assert_called_once()
        self.assertEqual({}, self.event("UserPromptSubmit", turn="new"))
        self.assertEqual({}, self.event(turn="new"))

    def test_rollout_terminal_beats_heartbeat_and_ignores_partial_lines(self):
        self.event()
        for name in ("turn_aborted", "task_complete"):
            self.marker(name)
            self.log({"type": "response_item", "payload": "task_started"})
            self.assertFalse(liveness.Probe("root")(self.db).live)
        with self.path.open("ab") as f:
            f.write(b'{"type":"event_msg","payload":{"type":"task_started"')
        self.assertEqual("queue", self.send()["route"])
        self.assertIsNone(self.last())

    def test_new_prompt_before_rollout_flush(self):
        self.marker("task_complete", turn="old")
        self.event("UserPromptSubmit")
        self.assertEqual("hook", self.send(report=lambda _: self.event())["route"])

    def test_fallback_cancels_before_queue_even_on_failure(self):
        self.event()

        def fail(**kwargs):
            self.assertEqual("cancelled", self.last()["status"])
            self.assertFalse(self.db.in_transaction)
            self.assertEqual({}, self.event())
            raise native.QueueError(5, "queue rejected")

        self.queue.side_effect = fail
        self.marker("task_started")
        with self.assertRaises(native.QueueError):
            self.send(report=lambda _: self.marker("task_complete"))
        self.queue.assert_called_once()
        self.assertEqual("cancelled", self.last()["status"])

    def test_hook_wins_between_pending_read_and_fallback(self):
        # A separate DB connection commits a claim after the sender read 'pending'.
        probe = Mock(
            side_effect=[
                liveness.Activity(True, "t"),
                liveness.Activity(False),
                liveness.Activity(False),
            ]
        )

        def race(db):
            if probe.call_count == 1:
                self.assertIn("hookSpecificOutput", self.event())
            return probe(db)

        self.assertEqual("hook", self.send(probe=race)["route"])
        self.assertEqual("delivered", self.last()["status"])
        self.queue.assert_not_called()

    def test_manual_cancel_wins_race_no_wake(self):
        def probe(db):
            if not self.last():
                return liveness.Activity(True, "t")
            store.cancel(db, self.last()["id"], "manual")
            return liveness.Activity(False)

        with self.assertRaisesRegex(delivery.Cancelled, "manual"):
            self.send(probe=probe)
        self.queue.assert_not_called()

    def test_fallback_wins_against_late_hook(self):
        self.event()
        self.marker("task_started")

        def late(**kw):
            self.assertEqual({}, self.event())
            return {"route": "queue"}

        self.queue.side_effect = late
        result = self.send(report=lambda _: self.marker("task_complete"))
        self.assertEqual("queue", result["route"])
        self.assertEqual("cancelled", self.last()["status"])
        self.queue.assert_called_once()

    def test_thread_live_again_when_writer_lock_acquired(self):
        states = iter([True, False, True, True])

        def probe(db):
            active = next(states)
            if active and self.last() and not db.in_transaction:
                self.event()
            return liveness.Activity(active, "t")

        self.assertEqual("hook", self.send(probe=probe)["route"])
        self.queue.assert_not_called()

    def test_hook_error_rolls_back_claim_then_cancels(self):
        self.event()
        with patch.object(store, "record_event", side_effect=RuntimeError("fixture")):
            with self.assertRaisesRegex(delivery.Cancelled, "hook error"):
                self.send(report=lambda _: self.event())
        self.assertEqual("cancelled", self.last()["status"])
        self.assertEqual({}, self.event())
        self.queue.assert_not_called()

    def test_broken_hook_stdout_cancels(self):
        self.event()
        emit = Mock(side_effect=BrokenPipeError())
        with self.assertRaises(delivery.Cancelled):
            self.send(report=lambda _: self.event(emit=emit))
        self.assertEqual("cancelled", self.last()["status"])
        self.queue.assert_not_called()

    def test_sender_error_or_interrupt_cancels(self):
        self.event()
        for error in (OSError, KeyboardInterrupt, RuntimeError):
            with self.assertRaises(error):
                self.send(report=Mock(side_effect=error))
            self.assertEqual("cancelled", self.last()["status"])
            self.assertEqual({}, self.event())
        self.queue.assert_not_called()

    def test_timeout_cancels_and_never_wakes(self):
        self.event()
        with self.assertRaises(TimeoutError):
            self.send(timeout=0.06)
        self.assertEqual("timeout", self.last()["reason"])
        self.assertEqual({}, self.event("Stop"))
        self.queue.assert_not_called()

    def test_new_turn_cannot_claim_previous_steer(self):
        self.event()

        def new_turn(_):
            self.marker("task_started", turn="new")
            self.assertEqual({}, self.event(turn="new"))

        with self.assertRaisesRegex(delivery.Cancelled, "different turn"):
            self.send(report=new_turn)
        self.assertEqual("cancelled", self.last()["status"])
        self.queue.assert_not_called()

    def test_expired_or_orphaned_messages_are_reaped(self):
        for fields in ({"expires_at_ms": 1}, {"owner_pid": 99999999}):
            store.enqueue_message(
                self.db, target_type="session", target_value="root", text="no", **fields
            )
            self.assertEqual({}, self.event())
            self.assertEqual("cancelled", self.last()["status"])

    def test_cwd_filters_subagents_even_when_meta_appears_late(self):
        self.event()
        child = self.path.with_name("child.jsonl")
        payload = dict(
            session_id="child",
            turn_id="c",
            cwd=self.cwd,
            transcript_path=str(child),
            hook_event_name="PostToolUse",
        )
        hook.handle_payload(payload)
        child.write_text(
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {
                        "id": "child",
                        "source": {"subagent": {"thread_spawn": {"parent_thread_id": "root"}}},
                    },
                }
            )
        )

        def during(mid):
            self.assertEqual({}, hook.handle_payload(payload))
            self.assertEqual("pending", store.message(self.db, mid)["status"])
            self.event()

        self.assertEqual("root", self.send(session=None, cwd=self.cwd, report=during)["thread"])
        self.assertTrue(store.session(self.db, "child")["is_subagent"])
        self.assertEqual(
            "child", self.send(session="child", report=lambda _: hook.handle_payload(payload))["thread"]
        )
        with self.assertRaises(ValueError):
            self.send(session=None, cwd=self.cwd, include_subagents=True)

    def test_cwd_does_not_guess_between_roots(self):
        self.event()
        self.path = self.path.with_name("rollout-date-other.jsonl")
        self.log({"type": "session_meta", "payload": {"id": "other", "source": "cli"}})
        self.event(sid="other", is_subagent=False)
        with self.assertRaisesRegex(ValueError, "2 matching"):
            self.send(session=None, cwd=self.cwd)
        self.queue.assert_not_called()

    def test_parallel_claims_only_deliver_once(self):
        self.event()

        def during(_):
            barrier = threading.Barrier(3)
            outputs = []

            def run():
                barrier.wait()
                outputs.append(self.event())

            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads:
                thread.start()
            barrier.wait()
            for thread in threads:
                thread.join(5)
            self.assertEqual(2, len(outputs))
            self.assertEqual(1, sum(bool(x) for x in outputs))

        self.send(report=during)
        self.queue.assert_not_called()

    def test_legacy_schema_migration_retains_rows(self):
        path = self.home / "legacy.sqlite"
        old = sqlite3.connect(path)
        old.executescript(store.SCHEMA_SQL)
        old.execute(
            "INSERT INTO messages(target_type,target_value,text,created_at_ms) VALUES('session','x','test',1)"
        )
        old.commit()
        old.close()
        db = store.connect(path)
        self.addCleanup(db.close)
        self.assertEqual("test", store.message(db, 1)["text"])
        self.assertIsNone(store.message(db, 1)["owner_pid"])
