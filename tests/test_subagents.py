"""Hooks for Codex subagents share a session_id but have their own thread and turn."""

import io
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from codex_steer import cli, delivery, hook, liveness, store

ROOT = "00000000-aaaa-bbbb-cccc-000000000000"
TURN = "root-turn"


class SharedSessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        settings = patch.dict(os.environ, CODEX_HOME=temp.name, CODEX_STEER_DIR=str(self.home / "steer"))
        settings.start()
        self.addCleanup(settings.stop)
        self.db = store.connect()
        self.addCleanup(self.db.close)
        self.queue = Mock(side_effect=AssertionError("unexpected queue fallback"))
        self.folder = self.home / "sessions/2026/12/29"
        self.folder.mkdir(parents=True)
        self.root = self.rollout(ROOT, TURN)
        self.children = [
            self.rollout(f"{i:08}-aaaa-bbbb-cccc-000000000000", f"turn-{i}") for i in range(1, 5)
        ]

    def rollout(self, thread, turn):
        meta = dict(id=thread, session_id=ROOT, source="vscode", cwd=str(self.home))
        payload = dict(session_id=ROOT, turn_id=turn, cwd=str(self.home), tool_name="view_image")
        if thread != ROOT:
            meta.update(
                source={"subagent": {"thread_spawn": {"parent_thread_id": ROOT, "depth": 1}}},
                parent_thread_id=ROOT,
                thread_source="subagent",
            )
            payload.update(agent_id=thread, agent_type="default")
        path = self.folder / f"rollout-date-{thread}.jsonl"
        path.write_text(
            json.dumps(dict(type="session_meta", payload=meta))
            + "\n"
            + json.dumps(dict(type="event_msg", payload=dict(type="task_started", turn_id=turn)))
            + "\n",
            encoding="utf-8",
        )
        return dict(payload, transcript_path=str(path))

    def fire(self, payload, event="PostToolUse"):
        return hook.handle_payload(dict(payload, hook_event_name=event))

    def verify_root(self):
        info = liveness.Probe(ROOT)(self.db)
        self.assertEqual((True, TURN, True), (info.live, info.turn, info.root))
        for only in (True, False):
            args = SimpleNamespace(hooks_only=only, limit=20, include_subagents=False, idle_secs=30)
            data = cli.sessions(self.db, args)
            self.assertEqual(
                [(ROOT, "root", True, TURN, TURN)],
                [(x["thread"], x["role"], x["live"], x["turn"], x["turn_id"]) for x in data],
            )
        self.assertEqual(ROOT, liveness.workspace_target(self.db, str(self.home), 30))
        return dict(store.session(self.db, ROOT))

    def test_rollout_only_root_remains_visible_before_child_hooks_or_next_heartbeat(self):
        args = SimpleNamespace(hooks_only=False, limit=1, include_subagents=False, idle_secs=30)
        for child in self.children:
            self.fire(child)
        (row,) = cli.sessions(self.db, args)
        self.assertEqual((ROOT, TURN, True), (row["thread"], row["turn_id"], row["live"]))
        self.assertIsNone(store.session(self.db, ROOT))

        def during(mid):
            self.assertEqual(TURN, store.message(self.db, mid)["target_turn_id"])
            self.assertEqual({}, self.fire(self.children[0], "Stop"))
            self.assertEqual("pending", store.message(self.db, mid)["status"])
            self.fire(self.root)

        result = delivery.send(self.db, session=ROOT, text="test", report=during, queue=self.queue)
        self.assertEqual((ROOT, TURN), (result["thread"], result["turn"]))

    def test_concurrent_children_cannot_touch_root_or_claim_pending_message(self):
        self.fire(self.root, "UserPromptSubmit")
        before = self.verify_root()
        barrier = threading.Barrier(4)

        def worker(child):
            barrier.wait(timeout=5)
            for name in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
                self.assertEqual({}, self.fire(child, name))

        def during(mid):
            self.assertEqual(TURN, store.message(self.db, mid)["target_turn_id"])
            self.assertEqual(1, store.message(self.db, mid)["root_only"])
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(worker, self.children))
            self.assertEqual("pending", store.message(self.db, mid)["status"])
            self.assertEqual(before, self.verify_root())
            self.assertEqual(
                20,
                self.db.execute(
                    "SELECT COUNT(*) FROM hook_events WHERE turn_id<>? AND action='noop' AND delivered_ids=''",
                    (TURN,),
                ).fetchone()[0],
            )
            self.assertIn("for root", self.fire(self.root)["hookSpecificOutput"]["additionalContext"])

        receipt = delivery.send(
            self.db, session=ROOT, text="for root", queue=self.queue, report=during, timeout=10
        )
        self.assertEqual(
            (ROOT, TURN, "PostToolUse"), (receipt["thread"], receipt["turn"], receipt["event"])
        )
        self.assertEqual({}, self.fire(self.root))
        self.queue.assert_not_called()

    def test_never_inherit_parent_identity_even_for_urgent_or_unpinned_rows(self):
        child = self.children[0]
        self.assertEqual({}, self.fire(child))
        self.assertIsNone(store.session(self.db, ROOT))
        self.fire(self.root, "UserPromptSubmit")
        before = self.verify_root()
        mid = store.enqueue_message(
            self.db, target_type="session", target_value=ROOT, text="urgent", priority="urgent"
        )
        other = store.enqueue_message(
            self.db, target_type="all", target_value="*", text="global", include_subagents=True
        )
        bare = dict(session_id=ROOT, turn_id=TURN)
        path = Path(child["transcript_path"])
        self.assertEqual({}, liveness.metadata(path, ROOT))
        custom = path.with_name("different.jsonl")
        with path.open("rb") as stream:
            custom.write_bytes(stream.read(liveness.HEAD_BYTES))
        unknown = path.with_name("not-flushed.jsonl")
        for bad in (
            dict(child, turn_id=TURN),
            dict(bare, agent_id=child["agent_id"]),
            dict(bare, transcript_path=str(custom)),
            dict(bare, transcript_path=str(unknown)),
            dict(bare, is_subagent=True),
            dict(self.root, thread_id=child["agent_id"]),
            dict(self.root, agent_type="default"),
            dict(self.root, source={"subagent": {"thread_spawn": {"parent_thread_id": ROOT}}}),
            dict(self.root, turn_id="foreign"),
            dict(session_id=ROOT, turn_id="foreign"),
            dict(self.root, turn_id=""),
            dict(
                bare, transcript_path=str(path.with_name("rollout-new-" + child["agent_id"] + ".jsonl"))
            ),
        ):
            for event in ("PreToolUse", "PostToolUse", "Stop"):
                self.assertEqual({}, self.fire(bad, event))
        self.assertEqual(before, self.verify_root())
        for i in (mid, other):
            self.assertEqual("pending", store.message(self.db, i)["status"])
        self.assertIn(
            "urgent",
            self.fire(self.root, "PreToolUse")["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertIn("global", self.fire(self.root, "Stop")["reason"])

    def test_recover_poisoned_020_row_before_first_new_root_hook(self):
        self.fire(self.root, "UserPromptSubmit")
        child = self.children[1]
        self.db.execute(
            """UPDATE sessions SET is_subagent=1,parent_thread_id=session_id,agent_label='agent',
          transcript_path=?,last_turn_id=?,last_event='Stop',stop_blocks_count=3""",
            (child["transcript_path"], child["turn_id"]),
        )
        # CLI must repair before filtering out subagents.
        args = SimpleNamespace(hooks_only=True, limit=20, include_subagents=False, idle_secs=30)
        self.assertEqual(TURN, cli.sessions(self.db, args)[0]["turn"])
        fixed = self.verify_root()
        self.assertEqual(self.root["transcript_path"], fixed["transcript_path"])
        self.assertEqual(TURN, fixed["last_turn_id"])
        self.assertIsNone(fixed["parent_thread_id"])
        self.assertIsNone(fixed["agent_label"])
        self.assertFalse(fixed["is_subagent"])
        self.assertFalse(fixed["stop_blocks_count"])
        self.assertEqual(
            "hook",
            delivery.send(
                self.db,
                session=ROOT,
                text="test",
                report=lambda _: self.fire(self.root),
                queue=self.queue,
            )["route"],
        )

    def test_root_marker_outranks_newer_wrong_heartbeat_and_real_change_cancels(self):
        self.fire(self.root, "UserPromptSubmit")
        self.db.execute("UPDATE sessions SET last_turn_id='foreign',updated_at_ms=updated_at_ms+100")
        self.assertEqual(TURN, liveness.Probe(ROOT)(self.db).turn)

        def during(mid):
            self.assertEqual(TURN, store.message(self.db, mid)["target_turn_id"])
            self.assertEqual({}, self.fire(dict(self.root, turn_id="foreign")))
            self.fire(self.root)

        self.assertEqual(
            TURN,
            delivery.send(self.db, session=ROOT, text="test", report=during, queue=self.queue)["turn"],
        )

        def change(mid):
            with Path(self.root["transcript_path"]).open("a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        dict(type="event_msg", payload=dict(type="task_started", turn_id="next-root"))
                    )
                    + "\n"
                )
            self.assertEqual({}, self.fire(self.root))
            self.assertEqual({}, self.fire(dict(self.root, turn_id="next-root")))

        with self.assertRaisesRegex(delivery.Cancelled, "different turn"):
            delivery.send(self.db, session=ROOT, text="test", report=change, queue=self.queue)
        self.queue.assert_not_called()

    def test_first_root_hook_clears_sticky_legacy_classification(self):
        self.fire(self.root, "UserPromptSubmit")
        self.db.execute(
            "UPDATE sessions SET is_subagent=1,parent_thread_id=session_id,agent_label='old'"
        )
        self.fire(self.root)
        row = store.session(self.db, ROOT)
        self.assertFalse(row["is_subagent"])
        self.assertIsNone(row["parent_thread_id"])
        self.assertIsNone(row["agent_label"])
        self.assertEqual("PostToolUse", row["last_event"])

    def test_bounded_head_and_tail_no_marker_and_long_turn(self):
        # Simulate a multi-GiB line without allocating a sparse file on Windows.
        size = 7 << 30
        reader = Mock()
        reader.read.side_effect = lambda n: b"x" * n
        self.assertEqual([], list(liveness._backwards(reader, size)))
        self.assertEqual(liveness.TAIL_BYTES, sum(call.args[0] for call in reader.read.call_args_list))
        self.assertGreaterEqual(
            min(call.args[0] for call in reader.seek.call_args_list), size - liveness.TAIL_BYTES
        )
        path = Path(self.root["transcript_path"])

        class HugeHead(io.BytesIO):
            def close(self):
                pass

        stream = HugeHead(b"z" * (2 * liveness.HEAD_BYTES))
        with patch.object(Path, "open", return_value=stream):
            self.assertEqual({}, liveness.metadata(path))
        self.assertLessEqual(stream.tell(), liveness.HEAD_BYTES)
        with path.open("ab") as f:
            f.write(b"z" * (liveness.TAIL_BYTES + 1) + b"\n")
            for sid, turn in [(ROOT, TURN), ("foreign", "other")]:
                f.write(
                    json.dumps(
                        dict(type="token_usage_record", payload=dict(thread_id=sid, turn_id=turn))
                    ).encode()
                    + b"\n"
                )
        self.assertEqual(TURN, liveness.Probe(ROOT)(self.db).turn)
