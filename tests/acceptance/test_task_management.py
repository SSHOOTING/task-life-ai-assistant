from __future__ import annotations

import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import mkstemp
from threading import Barrier, Thread
from urllib.parse import urlencode

from mvp.app import Handler
from mvp.db import Database
from mvp.parser import MockParser, OpenCodeGoParser
from mvp.pipeline import Pipeline


INPUT = "今天背完单词了，论文开头也改了，跟朋友聊完没那么焦虑了。"
USER = "task-test-user"
BUSINESS_TZ = timezone(timedelta(hours=8))


class TaskManagementAcceptanceTest(unittest.TestCase):
    def setUp(self) -> None:
        fd, path = mkstemp(suffix=".sqlite3")
        os.close(fd)
        self.addCleanup(Path(path).unlink, missing_ok=True)
        self.db = Database(path)

        class TestHandler(Handler):
            def log_message(self, fmt, *args):
                pass

        TestHandler.pipeline = Pipeline(self.db, MockParser())
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        self.addCleanup(self.server.server_close)
        worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body else None
            conn.request(method, path, payload, {"Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.load(response)
        finally:
            conn.close()

    def turn(self, key="turn-1", content=INPUT, user=USER):
        return self.request("POST", "/api/v1/turns", {
            "request_id": key, "user_id": user, "source": "h5",
            "source_message_id": key, "content": content,
        })

    def correct(self, task, changes, key="edit-1", user=USER):
        return self.request("POST", "/api/v1/corrections", {
            "user_id": user, "source": "h5", "source_message_id": key,
            "target_record_id": task, "content": "用户修正事项", "changes": changes,
        })

    def event(self, event_id, user=USER):
        return self.request("GET", f"/api/v1/events/{event_id}?{urlencode({'user_id': user})}")

    def tasks(self, day, user=USER):
        return self.request("GET", f"/api/v1/tasks?{urlencode({'user_id': user, 'date': day})}")

    def counts(self):
        with self.db.session() as conn:
            events = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
            tasks = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        return events, tasks

    def planning_turn(self, specifications, *, key="plan", user=USER):
        records = []
        for title, kind, payload in specifications:
            records.append({
                "kind": kind, "title": title, "content": title,
                "status": "pending" if kind == "task" else "active",
                "confidence": 0.99, "evidence": title, "payload": payload,
            })

        class FixedModel:
            primary_model = "test-model"
            models = (primary_model,)

            def complete(self, messages, **options):
                return {
                    "content": json.dumps({"records": records, "clarification": None}),
                    "finish_reason": "stop",
                }

        self.server.RequestHandlerClass.pipeline.parser = OpenCodeGoParser(FixedModel())
        return self.turn(key, "，".join(record["evidence"] for record in records), user)

    def details(self, user=USER, **selector):
        return self.request("GET", f"/api/v1/tasks?{urlencode({'user_id': user, **selector})}")

    def test_meeting_children_handoff_and_rework_keep_stable_ids(self):
        status, result = self.planning_turn([
            ("发最终名单", "task", {"parent_ref": "meeting", "depends_on_refs": ["draft"]}),
            ("名单初版", "task", {"item_ref": "draft", "parent_ref": "meeting",
                              "assignee": "小李", "follow_up_by": "本人", "due_on": "2026-11-25"}),
            ("订盒饭", "task", {"parent_ref": "meeting", "assignee": "小周",
                            "trigger_condition": "人数确定"}),
            ("学术会议", "task", {"item_ref": "meeting"}),
        ])
        self.assertEqual((status, result["code"]), (200, "OK"))
        ids = {row["title"]: row["record_id"] for row in result["data"]["tasks"]}
        _, replay = self.turn("plan", "同一消息重试")
        self.assertTrue(replay["data"]["duplicate"])
        self.assertEqual(replay["data"]["tasks"], result["data"]["tasks"])
        root, draft, final = (ids[title] for title in ("学术会议", "名单初版", "发最终名单"))
        status, data = self.details(project_id=root)
        self.assertEqual(status, 200)
        rows = {row["title"]: row for row in data["data"]["tasks"]}
        self.assertEqual({row["record_id"] for row in rows.values()}, set(ids.values()))
        self.assertEqual(rows["名单初版"]["payload"]["parent_record_id"], root)
        self.assertNotIn("parent_ref", rows["名单初版"]["payload"])
        self.assertEqual(rows["发最终名单"]["blocked_by"], [draft])
        self.assertTrue(rows["订盒饭"]["waiting_for_condition"])
        _, daily = self.tasks(datetime.now(BUSINESS_TZ).date().isoformat())
        self.assertEqual({row["record_id"] for row in daily["data"]["tasks"]}, {root, final})

        self.assertEqual(self.correct(draft, {"payload": {"assignee": "小王"}})[0], 200)
        self.assertEqual(self.correct(draft, {"status": "done"}, key="submit-draft")[0], 200)
        _, ready = self.details(record_id=final)
        self.assertEqual(ready["data"]["tasks"][0]["blocked_by"], [])
        rework = {"status": "in_progress", "content": "缺两位，补齐名单后重新提交",
                  "due_at": "2026-11-26T10:00:00+08:00"}
        self.assertEqual(self.correct(draft, rework, key="rework")[0], 200)
        self.assertTrue(self.correct(draft, rework, key="rework")[1]["data"]["duplicate"])
        _, detail = self.details(record_id=draft)
        task, = detail["data"]["tasks"]
        self.assertEqual((task["record_id"], task["status"], task["due_at"]),
                         (draft, "in_progress", rework["due_at"]))
        self.assertEqual(task["payload"]["assignee"], "小王")
        self.assertNotIn("due_on", task["payload"])
        handoff, submission, rework_event = detail["data"]["history"]
        self.assertEqual(json.loads(handoff["changes"]["before"]["payload_json"])["assignee"], "小李")
        self.assertEqual(submission["changes"]["after"]["status"], "done")
        self.assertEqual(rework_event["changes"]["before"]["status"], "done")
        _, ready = self.details(record_id=final)
        self.assertEqual(ready["data"]["tasks"][0]["blocked_by"], [draft])
        _, project = self.details(record_id=root)
        self.assertEqual(project["data"]["tasks"][0]["status"], "pending")
        self.assertEqual(self.counts(), (4, 4))

    def test_condition_and_pending_deadline_require_explicit_changes(self):
        _, turn = self.planning_turn([
            ("联系出版社", "task", {"trigger_condition": "通过初审", "due_on": "2026-11-25"}),
        ])
        record = turn["data"]["tasks"][0]["record_id"]
        change = {"condition_met": True, "deadline_pending": True, "paused": True,
                  "next_action_at": "2026-11-26T09:00:00+08:00"}
        self.assertEqual(self.correct(record, {"payload": change})[0], 200)
        _, detail = self.details(record_id=record)
        task, = detail["data"]["tasks"]
        self.assertFalse(task["waiting_for_condition"])
        self.assertTrue(task["payload"]["deadline_pending"])
        self.assertTrue(task["payload"]["paused"])
        self.assertIsNone(task["due_at"])
        self.assertNotIn("due_on", task["payload"])
        previous = json.loads(detail["data"]["history"][0]["changes"]["before"]["payload_json"])
        self.assertEqual(previous["due_on"], "2026-11-25")
        self.assertEqual(self.correct(record, {"payload": {"trigger_condition": "终审通过",
                         "due_on": "2026-12-01", "paused": False}}, key="renew-plan")[0], 200)
        _, detail = self.details(record_id=record)
        task, = detail["data"]["tasks"]
        self.assertTrue(task["waiting_for_condition"])
        self.assertFalse(task["payload"].get("deadline_pending", False))
        self.assertEqual(task["payload"]["due_on"], "2026-12-01")

    def test_invalid_relationships_fail_atomically_and_cannot_cross_users(self):
        _, turn = self.planning_turn([
            ("项目", "task", {"item_ref": "root"}),
            ("子事项", "task", {"parent_ref": "root", "depends_on_refs": ["root"]}),
        ])
        root, child = [row["record_id"] for row in turn["data"]["tasks"]]
        for update in ({"parent_record_id": child}, {"depends_on_record_ids": [child]}):
            self.assertEqual(self.correct(root, {"payload": update})[0], 400)
        self.assertEqual(self.details(user="other", project_id=root)[0], 404)
        self.assertEqual(self.details(user="other", record_id=child)[0], 404)
        _, other_turn = self.planning_turn([("另一人事项", "task", {})], key="outside", user="other")
        other = other_turn["data"]["tasks"][0]["record_id"]
        self.assertEqual(self.correct(child, {"payload": {"parent_record_id": other}})[0], 400)
        self.assertEqual(self.counts(), (2, 3))
        _, bad = self.planning_turn([
            ("循环甲", "task", {"item_ref": "a", "depends_on_refs": ["b"]}),
            ("循环乙", "task", {"item_ref": "b", "depends_on_refs": ["a"]}),
        ], key="bad-cycle")
        self.assertEqual(bad["code"], "PARSE_REJECTED")
        self.assertEqual(self.counts(), (3, 3))

    def test_progress_links_to_parent_without_finishing_it(self):
        _, turn = self.planning_turn([
            ("毕业论文", "task", {"item_ref": "paper"}),
            ("完成开头初稿", "task_progress", {"parent_ref": "paper"}),
        ])
        records = turn["data"]["tasks"]
        root, progress = [row["record_id"] for row in records]
        _, group = self.details(project_id=root)
        rows = {row["record_id"]: row for row in group["data"]["tasks"]}
        self.assertEqual(rows[root]["status"], "pending")
        self.assertEqual(rows[progress]["payload"]["parent_record_id"], root)
        self.assertEqual(rows[progress]["source_event_id"], rows[root]["source_event_id"])

    def test_racing_corrections_cannot_create_a_dependency_cycle(self):
        _, turn = self.planning_turn([("事项甲", "task", {}), ("事项乙", "task", {})])
        first, second = [row["record_id"] for row in turn["data"]["tasks"]]
        barrier = Barrier(2, timeout=10)

        def link(pair):
            target, prerequisite = pair
            barrier.wait()
            change = {"payload": {"depends_on_record_ids": [prerequisite]}}
            return self.correct(target, change, key=target)[0]

        with ThreadPoolExecutor(max_workers=2) as executor:
            statuses = list(executor.map(link, [(first, second), (second, first)]))
        self.assertEqual(sorted(statuses), [200, 400])
        self.assertEqual(self.counts(), (2, 2))

    def test_schedule_keeps_deadline_and_execution_window_separate(self):
        _, result = self.planning_turn([("发申请材料", "task", {"due_on": "2026-11-27"})])
        record = result["data"]["tasks"][0]["record_id"]
        interval = {"planned_start_at": "2026-11-26T14:00:00+08:00",
                    "planned_end_at": "2026-11-26T07:00:00Z"}
        self.assertEqual(self.correct(record, {"payload": interval})[0], 200)
        _, detail = self.details(record_id=record)
        task, = detail["data"]["tasks"]
        self.assertEqual(task["payload"]["due_on"], "2026-11-27")
        self.assertIsNone(task["due_at"])
        self.assertEqual({key: task["payload"][key] for key in interval}, interval)
        earlier = {"payload": {"planned_end_at": "2026-11-26T05:00:00Z"}}
        self.assertEqual(self.correct(record, earlier, key="invalid-interval")[0], 400)
        self.assertEqual(self.counts(), (2, 1))

    def test_explicit_named_task_and_relative_progress(self):
        status, turn = self.turn(content="待办：准备开题材料")
        self.assertEqual(status, 200)
        self.assertEqual(turn["data"]["status"], "recorded")
        task, = turn["data"]["tasks"]
        self.assertEqual((task["kind"], task["title"], task["status"]),
                         ("task", "准备开题材料", "pending"))
        self.assertIsNone(task["due_at"])
        status, turn = self.turn("turn-2", "补记昨天的进展：开题材料已完成初稿")
        self.assertEqual(status, 200)
        progress, = turn["data"]["tasks"]
        _, event = self.event(turn["data"]["event_id"])
        created_at = datetime.fromisoformat(event["data"]["created_at"].replace("Z", "+00:00"))
        self.assertEqual(created_at.utcoffset(), timedelta(0))
        today = created_at.astimezone(BUSINESS_TZ).date()
        yesterday = (today - timedelta(days=1)).isoformat()
        self.assertEqual((progress["kind"], progress["status"], progress["occurred_on"]),
                         ("task_progress", "active", yesterday))
        _, yesterday_list = self.tasks(yesterday)
        self.assertEqual([row["record_id"] for row in yesterday_list["data"]["tasks"]],
                         [progress["record_id"]])
        _, today_list = self.tasks(today.isoformat())
        self.assertEqual([row["record_id"] for row in today_list["data"]["tasks"]],
                         [task["record_id"]])

    def test_correction_records_before_after_and_replays_first_result(self):
        _, turn = self.turn()
        event_id = turn["data"]["event_id"]
        _, original = self.event(event_id)
        task = next(row for row in turn["data"]["tasks"] if row["kind"] == "task_progress")
        record_id = task["record_id"]
        change = {"kind": "task", "status": "in_progress", "title": "提交论文初稿",
                  "content": "先完成初稿，再提交导师",
                  "due_at": "2026-12-03T17:00:00+08:00"}
        status, corrected = self.correct(record_id, change)
        self.assertEqual(status, 200)
        data = corrected["data"]
        self.assertEqual(data["task"]["record_id"], record_id)
        self.assertEqual({key: data["task"][key] for key in change}, change)
        _, event = self.event(data["event_id"])
        self.assertEqual(event["data"]["related_event_id"], event_id)
        self.assertEqual(event["data"]["target_record_id"], record_id)
        self.assertEqual(event["data"]["content"], "用户修正事项")
        audit = json.loads(event["data"]["parse_result_json"])
        self.assertEqual(audit, {"before": {key: task[key] for key in change}, "after": change})
        _, repeated = self.correct(record_id, {"title": "不应覆盖首个结果"})
        self.assertEqual(repeated["data"], {**data, "duplicate": True})
        _, after = self.event(event_id)
        for key in ("event_id", "content", "created_at"):
            self.assertEqual(after["data"][key], original["data"][key])
        self.assertEqual(self.counts(), (2, 2))

    def test_correction_key_cannot_refer_to_another_task(self):
        _, turn = self.turn()
        first, second = turn["data"]["tasks"]
        self.assertEqual(self.correct(first["record_id"], {"status": "revoked"})[0], 200)
        status, result = self.correct(second["record_id"], {"status": "revoked"})
        self.assertEqual((status, result["code"]), (400, "VALIDATION_ERROR"))
        self.assertEqual(self.counts(), (2, 2))

    def test_correction_rolls_back_both_task_update_and_history_on_cache_failure(self):
        _, turn = self.turn()
        task = turn["data"]["tasks"][0]
        with self.db.session() as conn:
            conn.execute("""
                CREATE TRIGGER reject_correction_cache BEFORE UPDATE OF response_payload_json ON raw_events
                WHEN NEW.event_type = 'correction'
                BEGIN SELECT RAISE(ABORT, 'test: correction cache write failed'); END
            """)
        self.assertEqual(self.correct(task["record_id"], {"status": "revoked"})[0], 500)
        _, event = self.event(task["source_event_id"])
        original = next(row for row in event["data"]["tasks"] if row["record_id"] == task["record_id"])
        self.assertEqual(original["status"], task["status"])
        self.assertIsNone(original["revoked_at"])
        self.assertEqual(self.counts(), (1, 2))

    def test_demo_does_not_treat_a_plan_as_recorded_progress(self):
        _, result = self.turn(content="我打算明天改论文开头，还没开始。")
        self.assertNotIn("task_progress", [row["kind"] for row in result["data"]["tasks"]])

    def test_task_revocation_keeps_source_and_records_time(self):
        _, turn = self.turn()
        task = turn["data"]["tasks"][0]
        status, result = self.correct(task["record_id"], {"status": "revoked"})
        self.assertEqual(status, 200)
        saved = result["data"]["task"]
        self.assertEqual(saved["status"], "revoked")
        self.assertTrue(saved["revoked_at"])
        self.assertEqual(saved["source_event_id"], task["source_event_id"])
        _, restored = self.correct(task["record_id"], {"status": "done"}, key="edit-2")
        self.assertIsNone(restored["data"]["task"]["revoked_at"])
        self.assertEqual(self.counts(), (3, 2))

    def test_invalid_correction_returns_400_without_writing_history(self):
        _, turn = self.turn()
        progress = next(row for row in turn["data"]["tasks"] if row["kind"] == "task_progress")
        record_id = progress["record_id"]
        bad_changes = [
            {"status": "done"}, {"kind": "task"}, {"occurred_on": "2026-02-30"},
            {"due_at": "下周三"}, {"content": "  "}, {"user_id": "other"}, [],
        ]
        for changes in bad_changes:
            with self.subTest(changes=changes):
                status, error = self.correct(record_id, changes)
                self.assertEqual((status, error["code"]), (400, "VALIDATION_ERROR"))
        _, source = self.event(turn["data"]["event_id"])
        saved = next(row for row in source["data"]["tasks"] if row["record_id"] == record_id)
        self.assertEqual(saved["status"], "active")
        self.assertEqual(self.counts(), (1, 2))

    def test_second_task_write_failure_rolls_back_first_task(self):
        with self.db.session() as conn:
            conn.execute("""
                CREATE TRIGGER reject_progress BEFORE INSERT ON tasks
                WHEN NEW.kind = 'task_progress'
                BEGIN SELECT RAISE(ABORT, 'test: second insert failed'); END
            """)
        status, result = self.turn()
        self.assertEqual((status, result["code"]), (200, "PARSE_REJECTED"))
        self.assertEqual(self.counts(), (1, 0))
        _, event = self.event(result["data"]["event_id"])
        self.assertEqual(event["data"]["content"], INPUT)
        self.assertEqual(event["data"]["parse_status"], "failed")
        self.assertEqual(event["data"]["tasks"], [])

    def test_parser_failure_keeps_raw_input_without_tasks(self):
        class FailingParser:
            def __init__(self, case):
                self.case = case

            def parse(self, content, session_id=None):
                if self.case == "timeout":
                    raise TimeoutError("test: parser timeout")
                if self.case == "empty":
                    return {"records": [], "clarification": None}
                parsed = MockParser().parse(content, session_id=session_id)
                parsed["records"][1]["status"] = "done"
                return parsed

        pipeline = self.server.RequestHandlerClass.pipeline
        for index, case in enumerate(("timeout", "invalid", "empty"), 1):
            with self.subTest(case=case):
                pipeline.parser = FailingParser(case)
                status, result = self.turn(key=f"failed-{case}")
                self.assertEqual((status, result["code"]), (200, "PARSE_REJECTED"))
                self.assertEqual(result["data"]["status"], "clarification_required")
                self.assertEqual(result["data"]["tasks"], [])
                _, event = self.event(result["data"]["event_id"])
                self.assertEqual(event["data"]["content"], INPUT)
                self.assertEqual(event["data"]["parse_status"], "failed")
                self.assertEqual(self.counts(), (index, 0))

    def test_source_and_tasks_are_scoped_to_owner(self):
        raw = INPUT + " \n"
        _, turn = self.turn(content=raw)
        data = turn["data"]
        for task in data["tasks"]:
            status, source = self.event(task["source_event_id"])
            self.assertEqual(status, 200)
            self.assertEqual(source["data"]["content"], raw)
            self.assertEqual(source["data"]["event_id"], data["event_id"])
            self.assertEqual(self.event(task["source_event_id"], "other")[0], 404)
            self.assertEqual(self.correct(task["record_id"], {"status": "revoked"},
                                          user="other")[0], 404)
        today = datetime.now(BUSINESS_TZ).date().isoformat()
        status, result = self.tasks(today, "other")
        self.assertEqual((status, result["data"]["tasks"]), (200, []))
        self.assertEqual(self.counts(), (1, 2))

    def test_concurrent_identical_turns_create_one_set_of_tasks(self):
        parties = 6
        barrier = Barrier(parties, timeout=10)

        def submit(_):
            barrier.wait()
            return self.turn()

        with ThreadPoolExecutor(max_workers=parties) as executor:
            results = list(executor.map(submit, range(parties)))
        self.assertEqual([status for status, _ in results], [200] * parties)
        self.assertEqual(len({payload["data"]["event_id"] for _, payload in results}), 1)
        self.assertEqual(sum(result["data"].get("duplicate", False) for _, result in results),
                         parties - 1)
        _, first = next(result for result in results if not result[1]["data"].get("duplicate"))
        _, replay = self.turn()
        self.assertEqual(replay["data"], {**first["data"], "duplicate": True})
        self.assertEqual(self.counts(), (1, 2))
