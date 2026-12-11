from __future__ import annotations

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import mkstemp

from mvp.c_task_service import TaskDataService
from mvp.data_trace import DataAction
from mvp.db import Database
from mvp.parser import MockParser
from mvp.reminders import SendResult
from mvp.role_two import RoleTwoService
from mvp.task_fields import business_today


DAY = "2026-12-01"
AT = "2026-12-01T12:00:00+08:00"
USER = "user-two"


class RoleTwoTest(unittest.TestCase):
    def setUp(self):
        fd, path = mkstemp(suffix=".sqlite3")
        os.close(fd)
        self.addCleanup(Path(path).unlink, missing_ok=True)
        self.db = Database(path)
        self.now = datetime(2026, 12, 1, 3, 55, tzinfo=timezone.utc)

    def service(self, parser=None):
        return RoleTwoService(self.db, parser=parser or MockParser(expanded=True), clock=lambda: self.now)

    def action(self, key, content="用户已确认", *, user=USER, action_key=None):
        return DataAction(user, "h5", key, content, action_key)

    def ingest(self, service, key, content, *, user=USER):
        return service.task_data.ingest(user_id=user, source="h5", source_message_id=key, content=content)

    def test_upgrade_twice_keeps_legacy_records_and_api(self):
        old = TaskDataService(self.db, MockParser())
        existing = old.ingest(user_id=USER, source="h5", source_message_id="old", content="待办：既有事项")
        service = self.service()
        self.service()
        self.assertEqual(service.task_data.event(user_id=USER, event_id=existing["event_id"])["content"], "待办：既有事项")
        with self.db.session() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_mixed_input_and_shared_trace_keep_diary_literal(self):
        service = self.service()
        self.ingest(service, "paper", "待办：毕业论文")
        content = "今天背完单词了，论文开头也改了，跟朋友聊完没那么焦虑了。"
        outcome = self.ingest(service, "mixed", content)
        event_id = outcome["event_id"]
        kinds = {row["kind"] for row in outcome["tasks"]}
        self.assertEqual(kinds, {"daily_task", "task_progress"})
        piece, = outcome["parse_result"]["diary_fragments"]
        self.assertEqual(piece["content"], "跟朋友聊完没那么焦虑了")
        self.assertEqual(piece["source_event_id"], event_id)
        self.assertEqual(service.habits.list(user_id=USER), [])
        trace = service.trace.read(user_id=USER, event_id=event_id)
        self.assertEqual(trace["content"], content)
        self.assertEqual([entry["stage"] for entry in trace["entries"]], ["input", "parse", "persist"])
        self.assertEqual(set(trace["entries"][-1]["data"]["record_ids"]), {row["record_id"] for row in outcome["tasks"]})
        service.trace.record(user_id=USER, event_id=event_id, stage="reply", key="reply-1", data={"text": "已记录"})
        service.trace.record(user_id=USER, event_id=event_id, stage="reply", key="reply-1", data={"text": "已记录"})
        with self.assertRaises(LookupError):
            service.trace.read(user_id="other", event_id=event_id)
        self.assertEqual(len(service.trace.read(user_id=USER, event_id=event_id)["entries"]), 4)

    def test_ambiguous_progress_preserves_other_actions_and_waits_for_choice(self):
        service = self.service()
        possible = [self.ingest(service, key, "待办：毕业论文")["tasks"][0]["record_id"] for key in ("a", "b")]
        self.ingest(service, "outside", "待办：毕业论文", user="other")
        result = self.ingest(service, "pending", "今天背完单词了，论文开头也改了")
        self.assertEqual([row["kind"] for row in result["tasks"]], ["daily_task"])
        candidate, = result["parse_result"]["pending_actions"]
        self.assertEqual({row["record_id"] for row in candidate["targets"]}, set(possible))
        event = result["event_id"]
        saved = service.task_data.confirm_progress(self.action("confirm"), event_id=event, candidate_index=0, target_record_id=possible[1])
        again = service.task_data.confirm_progress(self.action("confirm-again"), event_id=event, candidate_index=0, target_record_id=possible[1])
        self.assertEqual(again["task"]["record_id"], saved["task"]["record_id"])
        self.assertEqual(saved["task"]["source_event_id"], event)
        self.assertEqual(service.task_data.task_details(user_id=USER, record_id=possible[1])["tasks"][0]["status"], "pending")

    def test_model_cannot_link_unrelated_user_or_invent_diary(self):
        service = self.service()

        class Invented:
            def parse(self, content, session_id=None):
                return {"records": [], "clarification": None,
                        "diary_fragments": [{"content": "不存在的文字"}]}

        service.task_data.parser = Invented()
        result = self.ingest(service, "invalid", "今天很累")
        self.assertEqual(result["parse_status"], "failed")
        entries = service.trace.read(user_id=USER, event_id=result["event_id"])["entries"]
        self.assertEqual(entries[-1]["data"]["record_ids"], [])

    def test_habits_pause_resume_and_check_in_retries(self):
        service = self.service()
        habits = service.habits
        first = habits.define(self.action("habit"), name="背单词")
        identifier = first["habit"]["habit_id"]
        self.assertTrue(habits.define(self.action("habit"), name="背单词")["duplicate"])
        habits.set_state(self.action("pause"), habit_id=identifier, state="paused")
        with self.assertRaises(ValueError):
            habits.check_in(self.action("paused-check"), habit_id=identifier, occurred_on=DAY)
        habits.set_state(self.action("resume"), habit_id=identifier, state="active")
        check = habits.check_in(self.action("check"), habit_id=identifier, occurred_on=DAY, amount="50 个")
        retry = habits.check_in(self.action("check-2"), habit_id=identifier, occurred_on=DAY)
        self.assertFalse(retry["created"])
        self.assertEqual(check["task"]["record_id"], retry["task"]["record_id"])
        self.assertEqual(check["task"]["kind"], "daily_task")
        self.assertEqual(len(service.facts_day(user_id=USER, day=DAY)["checkins"]), 1)
        self.assertEqual(service.facts_week(user_id="other", day=DAY)["checkins"], [])

    def test_three_active_habits_and_week_boundary(self):
        service = self.service()
        for index in range(3):
            habit = service.habits.define(self.action(f"h{index}"), name=f"习惯{index}")["habit"]
        with self.assertRaises(ValueError):
            service.habits.define(self.action("fourth"), name="第四项")
        service.habits.check_in(self.action("sun"), habit_id=habit["habit_id"], occurred_on="2026-11-29")
        service.habits.check_in(self.action("mon"), habit_id=habit["habit_id"], occurred_on="2026-11-30")
        week = service.facts_week(user_id=USER, day=DAY)
        self.assertEqual((week["from_day"], week["to_day"]), ("2026-11-30", "2026-12-06"))
        self.assertEqual([entry["fact_day"] for entry in week["checkins"]], ["2026-11-30"])

    def test_weekly_facts_include_tasks_that_closed_this_week_but_started_earlier(self):
        service = self.service()
        today = business_today()

        class OldTask:
            def parse(self, content, session_id=None):
                return {"records": [{"kind": "task", "title": content, "content": content,
                                    "status": "pending", "occurred_on": (today - timedelta(days=14)).isoformat(),
                                    "confidence": 1, "evidence": content}], "clarification": None}

        service.task_data.parser = OldTask()
        task, = self.ingest(service, "old-task", "补交材料")["tasks"]
        service.task_data.correct(user_id=USER, source="h5", source_message_id="close", content="已交材料",
                                  target_record_id=task["record_id"], changes={"status": "done"})
        facts = service.facts_week(user_id=USER, day=today.isoformat())
        self.assertEqual(facts["tasks"], [])
        completed, = facts["completed_tasks"]
        self.assertEqual(completed["record_id"], task["record_id"])
        self.assertEqual(completed["completed_on"], today.isoformat())

    def test_explicit_named_habit_parse_counts_once_per_day(self):
        service = self.service()
        habit = service.habits.define(self.action("reading"), name="读书")["habit"]
        result = self.ingest(service, "reading-first", "今天打卡【读书】：20 分钟")
        self.assertEqual(len(result["tasks"]), 1)
        again = self.ingest(service, "reading-again", "今天打卡【读书】：20 分钟")
        self.assertEqual(again["tasks"], [])
        self.assertEqual(again["parse_result"]["duplicate_checkin_ids"], [result["tasks"][0]["record_id"]])
        fact, = service.facts_day(user_id=USER, day=business_today().isoformat())["checkins"]
        self.assertEqual((fact["habit_id"], fact["amount"]), (habit["habit_id"], "20 分钟"))

    def test_reminder_confirmation_retry_and_delivery_evidence(self):
        service = self.service()
        reminders = service.reminders
        with self.assertRaises(ValueError):
            reminders.confirm(self.action("unconfirmed"), text="提交材料", at=AT, confirmed=False)
        plan = reminders.confirm(self.action("confirm"), text="提交材料", at=AT, confirmed=True)["reminder"]
        self.assertEqual(reminders.confirm(self.action("confirm"), text="提交材料", at=AT, confirmed=True)["reminder"], plan)
        self.assertEqual(reminders.scan(), [])
        self.now += timedelta(minutes=5)
        self.assertEqual(len(reminders.scan()), 1)
        deliveries = []

        def sender(delivery):
            deliveries.append(delivery["delivery_id"])
            return SendResult("retryable", "BUSY") if len(deliveries) == 1 else SendResult("sent", "ACCEPTED")

        self.assertEqual(reminders.dispatch(sender)[0]["status"], "pending")
        self.assertEqual(reminders.dispatch(sender), [])
        self.now += timedelta(minutes=2)
        self.assertEqual(reminders.dispatch(sender)[0]["status"], "sent")
        self.assertEqual(deliveries[0], deliveries[1])
        self.assertEqual(reminders.dispatch(sender), [])
        trace = service.trace.read(user_id=USER, event_id=plan["source_event_id"])
        self.assertEqual(sum(entry["stage"] == "delivery" for entry in trace["entries"]), 2)

    def test_task_completion_cancellation_expiration_and_daily_reminders(self):
        service = self.service()
        reminders = service.reminders
        task = self.ingest(service, "task", "待办：交材料")["tasks"][0]
        plan = reminders.confirm(self.action("attached"), text="交材料", at=AT, confirmed=True,
                                 task_id=task["record_id"])["reminder"]
        daily = reminders.confirm(self.action("daily"), text="喝水", at=AT, confirmed=True,
                                  repeat="daily", valid_for_seconds=600)["reminder"]
        cancel = reminders.confirm(self.action("other-reminder"), text="另一件事", at=AT, confirmed=True)["reminder"]
        reminders.cancel(self.action("cancel"), reminder_id=cancel["reminder_id"])
        service.task_data.correct(user_id=USER, source="h5", source_message_id="done", content="已完成",
                                  target_record_id=task["record_id"], changes={"status": "done"})
        self.assertEqual(reminders.get(user_id=USER, reminder_id=plan["reminder_id"])["state"], "cancelled")
        self.now += timedelta(minutes=16)
        self.assertEqual(reminders.dispatch(lambda delivery: self.fail("不应补发")), [])
        self.assertEqual(reminders.history(user_id=USER, reminder_id=daily["reminder_id"])[0]["status"], "expired")
        events = service.trace.read(user_id=USER, event_id=daily["source_event_id"])["entries"]
        self.assertTrue(any(entry["stage"] == "delivery" and entry["data"]["status"] == "expired" for entry in events))
        self.now += timedelta(days=1, minutes=-11)
        sent, = reminders.dispatch(lambda delivery: SendResult("sent"))
        self.assertEqual((sent["reminder_id"], sent["status"]), (daily["reminder_id"], "sent"))

    def test_parallel_workers_claim_same_delivery_once(self):
        service = self.service()
        service.reminders.confirm(self.action("plan"), text="喝水", at=AT, confirmed=True)
        self.now += timedelta(minutes=5)
        calls = []

        def sender(delivery):
            calls.append(delivery["delivery_id"])
            return SendResult("sent")

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: service.reminders.dispatch(sender), range(4)))
        self.assertEqual(len(calls), 1)

    def test_indeterminate_sender_result_is_preserved_without_automatic_resend(self):
        service = self.service()
        plan = service.reminders.confirm(self.action("plan"), text="喝水", at=AT, confirmed=True)["reminder"]
        self.now += timedelta(minutes=5)

        def broken(delivery):
            raise TimeoutError("发送方可能已收到")

        result, = service.reminders.dispatch(broken)
        self.assertEqual((result["status"], result["last_code"]), ("failed", "DELIVERY_UNKNOWN"))
        self.now += timedelta(minutes=6)
        self.assertEqual(service.reminders.dispatch(lambda delivery: self.fail("不应重发")), [])
        self.assertEqual(service.reminders.history(user_id=USER, reminder_id=plan["reminder_id"])[0]["attempts"], 1)

    def test_confirmed_reschedule_cancels_old_slot_before_send(self):
        service = self.service()
        old = service.reminders.confirm(self.action("plan"), text="发材料", at=AT, confirmed=True)["reminder"]
        self.now += timedelta(minutes=5)
        old_delivery, = service.reminders.scan()
        with self.assertRaises(LookupError):
            service.reminders.confirm(self.action("other", user="other"), text="改期", at=AT, confirmed=True,
                                      replace_reminder_id=old["reminder_id"])
        new = service.reminders.confirm(self.action("move"), text="发材料", at="2026-12-01T12:15:00+08:00",
                                       confirmed=True, replace_reminder_id=old["reminder_id"])["reminder"]
        self.assertEqual(service.reminders.dispatch(lambda delivery: self.fail("旧计划已改期")), [])
        history, = service.reminders.history(user_id=USER, reminder_id=old["reminder_id"])
        self.assertEqual((history["delivery_id"], history["status"]), (old_delivery["delivery_id"], "cancelled"))
        self.now += timedelta(minutes=15)
        sent, = service.reminders.dispatch(lambda delivery: SendResult("sent"))
        self.assertEqual(sent["reminder_id"], new["reminder_id"])
