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
from mvp.parser import MockParser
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
