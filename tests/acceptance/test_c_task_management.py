from __future__ import annotations

import json
import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import mkstemp
from threading import Barrier

from mvp.c_task_service import TaskDataService
from mvp.channel import append_event
from mvp.db import Database
from mvp.parser import MockParser, OpenCodeGoParser
from mvp.records import insert_tasks


USER = "c-acceptance-user"
INPUT = "今天背完单词了，论文开头也改了，跟朋友聊完没那么焦虑了。"
BUSINESS_TZ = timezone(timedelta(hours=8))


class CTaskManagementTest(unittest.TestCase):
    def setUp(self) -> None:
        descriptor, path = mkstemp(suffix=".sqlite3")
        os.close(descriptor)
        self.addCleanup(Path(path).unlink, missing_ok=True)
        self.db = Database(path)
        self.service = TaskDataService(self.db, MockParser())

    def ingest(self, key="input-1", content=INPUT, *, user=USER):
        return self.service.ingest(
            user_id=user, source="h5", source_message_id=key, content=content,
        )

    def correct(self, record_id, changes, *, key="edit-1", user=USER):
        return self.service.correct(
            user_id=user, source="h5", source_message_id=key,
            target_record_id=record_id, content="用户修正事项", changes=changes,
        )

    def details(self, user=USER, **selector):
        return self.service.task_details(user_id=user, **selector)

    def counts(self):
        with self.db.session() as conn:
            return (
                conn.execute("SELECT count(*) FROM raw_events").fetchone()[0],
                conn.execute("SELECT count(*) FROM tasks").fetchone()[0],
            )

    def planning_turn(self, *specifications, key="plan", user=USER):
        records = [
            {"kind": kind, "title": title, "content": title,
             "status": "pending" if kind == "task" else "active",
             "confidence": 0.99, "evidence": title, "payload": payload}
            for title, kind, payload in specifications
        ]

        class FixedModel:
            primary_model = "test-model"
            models = (primary_model,)

            def complete(self, messages, **options):
                return {
                    "content": json.dumps({"records": records, "clarification": None}),
                    "finish_reason": "stop",
                }

        self.service.parser = OpenCodeGoParser(FixedModel())
        return self.ingest(key, "，".join(row["evidence"] for row in records), user=user)

    def test_meeting_assignment_handoff_rework_and_dependencies(self):
        turn = self.planning_turn(
            ("发最终名单", "task", {"parent_ref": "meeting", "depends_on_refs": ["draft"]}),
            ("名单初版", "task", {"item_ref": "draft", "parent_ref": "meeting", "assignee": "小李",
                               "follow_up_by": "本人", "due_on": "2026-12-02"}),
            ("订盒饭", "task", {"parent_ref": "meeting", "assignee": "小周",
                              "trigger_condition": "人数确定"}),
            ("学术会议", "task", {"item_ref": "meeting"}),
        )
        self.assertEqual(turn["parse_status"], "parsed")
        ids = {row["title"]: row["record_id"] for row in turn["tasks"]}
        root, draft, final = (ids[title] for title in ("学术会议", "名单初版", "发最终名单"))
        duplicate = self.ingest("plan")
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["event_id"], turn["event_id"])
        self.assertEqual(duplicate["tasks"], turn["tasks"])
        rows = {row["title"]: row for row in self.details(project_id=root)["tasks"]}
        self.assertEqual({row["record_id"] for row in rows.values()}, set(ids.values()))
        self.assertEqual(rows["名单初版"]["payload"]["parent_record_id"], root)
        self.assertNotIn("parent_ref", rows["名单初版"]["payload"])
        self.assertEqual(rows["发最终名单"]["blocked_by"], [draft])
        self.assertTrue(rows["订盒饭"]["waiting_for_condition"])
        self.assertEqual({row["record_id"] for row in self.service.tasks(user_id=USER)}, {root, final})

        handoff = self.correct(draft, {"payload": {"assignee": "小王"}}, key="handoff")
        self.assertFalse(handoff["duplicate"])
        self.correct(draft, {"status": "done"}, key="submit")
        self.assertEqual(self.details(record_id=final)["tasks"][0]["blocked_by"], [])
        rework = {"status": "in_progress", "content": "缺两位，补齐名单后重新提交",
                  "due_at": "2026-12-03T10:00:00+08:00"}
        self.correct(draft, rework, key="rework")
        replay = self.correct(draft, {"content": "不会覆盖历史"}, key="handoff")
        self.assertEqual(replay, {**handoff, "duplicate": True})
        detail = self.details(record_id=draft)
        task, = detail["tasks"]
        self.assertEqual((task["record_id"], task["status"], task["due_at"]),
                         (draft, "in_progress", rework["due_at"]))
        self.assertEqual(task["payload"]["assignee"], "小王")
        self.assertNotIn("due_on", task["payload"])
        first, submitted, returned = detail["history"]
        self.assertEqual(json.loads(first["changes"]["before"]["payload_json"])["assignee"], "小李")
        self.assertEqual(submitted["changes"]["after"]["status"], "done")
        self.assertEqual(returned["changes"]["before"]["status"], "done")
        self.assertEqual(self.details(record_id=final)["tasks"][0]["blocked_by"], [draft])
        self.assertEqual(self.details(record_id=root)["tasks"][0]["status"], "pending")
        self.assertEqual(self.counts(), (4, 4))

    def test_conditions_and_deadline_precision(self):
        result = self.planning_turn(
            ("联系出版社", "task", {"trigger_condition": "通过初审", "due_on": "2026-12-02"}),
        )
        record = result["tasks"][0]["record_id"]
        self.correct(record, {"payload": {"condition_met": True, "deadline_pending": True,
                                        "paused": True, "next_action_at": "2026-12-03T09:00:00+08:00"}})
        detail = self.details(record_id=record)
        task, = detail["tasks"]
        self.assertFalse(task["waiting_for_condition"])
        self.assertTrue(task["payload"]["deadline_pending"])
        self.assertTrue(task["payload"]["paused"])
        self.assertIsNone(task["due_at"])
        self.assertNotIn("due_on", task["payload"])
        previous = json.loads(detail["history"][0]["changes"]["before"]["payload_json"])
        self.assertEqual(previous["due_on"], "2026-12-02")
        self.correct(record, {"payload": {"trigger_condition": "终审通过", "due_on": "2026-12-05",
                                        "planned_start_at": "2026-12-04T14:00:00+08:00",
                                        "planned_end_at": "2026-12-04T07:00:00Z"}}, key="new-plan")
        task, = self.details(record_id=record)["tasks"]
        self.assertTrue(task["waiting_for_condition"])
        self.assertFalse(task["payload"].get("deadline_pending", False))
        self.assertEqual(task["payload"]["due_on"], "2026-12-05")
        self.assertEqual(task["payload"]["planned_end_at"], "2026-12-04T07:00:00Z")
        with self.assertRaises(ValueError):
            self.correct(record, {"payload": {"planned_end_at": "2026-12-04T05:00:00Z"}}, key="invalid")
        self.assertEqual(self.counts(), (3, 1))

    def test_relationships_reject_cycles_and_cross_account_references(self):
        turn = self.planning_turn(
            ("项目", "task", {"item_ref": "root"}),
            ("子事项", "task", {"parent_ref": "root", "depends_on_refs": ["root"]}),
        )
        root, child = [row["record_id"] for row in turn["tasks"]]
        for update in ({"parent_record_id": child}, {"depends_on_record_ids": [child]}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                self.correct(root, {"payload": update})
        with self.assertRaises(LookupError):
            self.details(user="other", project_id=root)
        with self.assertRaises(LookupError):
            self.details(user="other", record_id=child)
        other = self.planning_turn(("另一人事项", "task", {}), key="other", user="other")["tasks"][0]
        with self.assertRaises(ValueError):
            self.correct(child, {"payload": {"parent_record_id": other["record_id"]}})
        self.assertEqual(self.counts(), (2, 3))
        bad = self.planning_turn(
            ("循环甲", "task", {"item_ref": "a", "depends_on_refs": ["b"]}),
            ("循环乙", "task", {"item_ref": "b", "depends_on_refs": ["a"]}),
            key="cycle",
        )
        self.assertEqual(bad["parse_status"], "failed")
        self.assertEqual(self.counts(), (3, 3))

    def test_linked_progress_does_not_change_project_status(self):
        data = self.planning_turn(
            ("毕业论文", "task", {"item_ref": "paper"}),
            ("完成开头初稿", "task_progress", {"parent_ref": "paper"}),
        )
        project, progress = data["tasks"]
        rows = {row["record_id"]: row for row in self.details(project_id=project["record_id"])["tasks"]}
        self.assertEqual(rows[project["record_id"]]["status"], "pending")
        self.assertEqual(rows[progress["record_id"]]["payload"]["parent_record_id"], project["record_id"])
        self.assertEqual(progress["source_event_id"], project["source_event_id"])

    def test_racing_corrections_cannot_create_a_cycle(self):
        result = self.planning_turn(("事项甲", "task", {}), ("事项乙", "task", {}))
        first, second = [row["record_id"] for row in result["tasks"]]
        barrier = Barrier(2, timeout=8)

        def link(pair):
            target, dependency = pair
            barrier.wait()
            try:
                self.correct(target, {"payload": {"depends_on_record_ids": [dependency]}}, key=target)
            except ValueError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(link, [(first, second), (second, first)]))
        self.assertEqual(sorted(outcomes), [False, True])
        self.assertEqual(self.counts(), (2, 2))

    def test_named_task_and_yesterdays_progress_have_separate_dates(self):
        task, = self.ingest(content="待办：准备开题材料")["tasks"]
        result = self.ingest("input-2", "补记昨天的进展：开题材料已完成初稿")
        progress, = result["tasks"]
        self.assertEqual((task["kind"], task["title"], task["status"]), ("task", "准备开题材料", "pending"))
        event = self.service.event(user_id=USER, event_id=result["event_id"])
        created_at = datetime.fromisoformat(event["created_at"].replace("Z", "+00:00"))
        self.assertEqual(created_at.utcoffset(), timedelta(0))
        today = created_at.astimezone(BUSINESS_TZ).date()
        yesterday = (today - timedelta(days=1)).isoformat()
        self.assertEqual(progress["occurred_on"], yesterday)
        previous, = self.service.tasks(user_id=USER, date=yesterday)
        self.assertEqual(previous["record_id"], progress["record_id"])

    def test_revocation_and_restore_keep_source_id(self):
        task = self.ingest()["tasks"][0]
        record = task["record_id"]
        revoked = self.correct(record, {"status": "revoked"})["task"]
        self.assertTrue(revoked["revoked_at"])
        self.assertEqual(revoked["source_event_id"], task["source_event_id"])
        restored = self.correct(record, {"status": "done"}, key="restore")["task"]
        self.assertIsNone(restored["revoked_at"])
        self.assertEqual(self.counts(), (3, 2))

    def test_invalid_corrections_and_conflicting_message_key_leave_no_history(self):
        first, progress = self.ingest()["tasks"]
        for changes in ({"status": "done"}, {"occurred_on": "2026-02-30"},
                        {"due_at": "下周三"}, {"content": " "}, {"user_id": "other"}, []):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.correct(progress["record_id"], changes)
        with self.assertRaises(LookupError):
            self.correct(progress["record_id"], {"status": "revoked"}, user="other")
        self.assertEqual(self.counts(), (1, 2))
        self.correct(first["record_id"], {"status": "revoked"})
        with self.assertRaises(ValueError):
            self.correct(progress["record_id"], {"status": "revoked"})
        self.assertEqual(self.counts(), (2, 2))

    def test_correction_and_snapshot_rollback_together(self):
        task = self.ingest()["tasks"][0]
        with self.db.session() as conn:
            conn.execute("""
                CREATE TRIGGER reject_correction_snapshot BEFORE UPDATE OF parse_result_json ON raw_events
                WHEN NEW.event_type = 'correction'
                BEGIN SELECT RAISE(ABORT, 'test snapshot failure'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.correct(task["record_id"], {"status": "revoked"})
        after = self.details(record_id=task["record_id"])
        self.assertEqual(after["tasks"][0]["status"], task["status"])
        self.assertEqual(after["history"], [])
        self.assertEqual(self.counts(), (1, 2))

    def test_invalid_or_failed_parse_still_preserves_input(self):
        class FailedParser:
            def __init__(self, case):
                self.case = case

            def parse(self, content, session_id=None):
                if self.case == "timeout":
                    raise TimeoutError("test timeout")
                if self.case == "empty":
                    return {"records": [], "clarification": None}
                parsed = MockParser().parse(content, session_id)
                parsed["records"][1]["status"] = "done"
                return parsed

        for index, case in enumerate(("timeout", "empty", "invalid"), 1):
            with self.subTest(case=case):
                self.service.parser = FailedParser(case)
                result = self.ingest(case)
                self.assertEqual((result["parse_status"], result["tasks"]), ("failed", []))
                self.assertEqual(self.service.event(user_id=USER, event_id=result["event_id"])["content"], INPUT)
                self.assertEqual(self.counts(), (index, 0))

    def test_failed_second_write_does_not_commit_first_task_with_legacy_caller(self):
        with self.db.session() as conn:
            event, _ = append_event(
                conn, user_id=USER, source="h5", source_message_id="original",
                event_type="utterance", content=INPUT,
            )
            conn.execute("""
                CREATE TRIGGER reject_progress BEFORE INSERT ON tasks WHEN NEW.kind = 'task_progress'
                BEGIN SELECT RAISE(ABORT, 'test second write failed'); END
            """)
        with self.db.session() as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                insert_tasks(conn, user_id=USER, source_event_id=event["event_id"],
                             records=MockParser().parse(INPUT)["records"])
        self.assertEqual(self.counts(), (1, 0))
        result = self.ingest("service-write-failure")
        self.assertEqual((result["parse_status"], result["tasks"]), ("failed", []))
        self.assertEqual(self.counts(), (2, 0))

    def test_concurrent_ingest_has_one_source_and_no_duplicate_records(self):
        parties = 6
        barrier = Barrier(parties, timeout=8)

        def submit(_):
            barrier.wait()
            return self.ingest()

        with ThreadPoolExecutor(max_workers=parties) as pool:
            results = list(pool.map(submit, range(parties)))
        self.assertEqual(len({item["event_id"] for item in results}), 1)
        self.assertEqual(sum(item["duplicate"] for item in results), parties - 1)
        self.assertEqual(self.counts(), (1, 2))
        first = next(item for item in results if not item["duplicate"])
        self.assertEqual(self.ingest(), {**first, "duplicate": True})
        for task in first["tasks"]:
            event = self.service.event(user_id=USER, event_id=task["source_event_id"])
            self.assertEqual(event["content"], INPUT)
            self.assertIsNone(self.service.event(user_id="other", event_id=task["source_event_id"]))

    def test_bad_ingest_arguments_create_no_events(self):
        for key, content in (("", INPUT), ("not-a-task", " ")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.ingest(key, content)
        self.assertEqual(self.counts(), (0, 0))

    def test_first_response_snapshot_remains_available_for_duplicate_ingest(self):
        event_id = self.ingest()["event_id"]
        response = {"code": "OK", "data": {"event_id": event_id, "reply_text": "第一次回执"}}
        with self.assertRaises(LookupError):
            self.service.store_response(user_id="other", event_id=event_id, response=response)
        self.service.store_response(user_id=USER, event_id=event_id, response=response)
        self.service.store_response(user_id=USER, event_id=event_id, response={"code": "FAILED"})
        duplicate = self.ingest()
        self.assertEqual(json.loads(duplicate["response_payload_json"]), response)
        self.assertEqual(self.service.event(user_id=USER, event_id=event_id)["content"], INPUT)
        self.assertEqual(self.counts(), (1, 2))
