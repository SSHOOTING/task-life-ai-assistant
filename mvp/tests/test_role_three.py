from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
import io
import json
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mvp.channel import append_event
from mvp.annotations import records_from_csv
from mvp.data_migrations import migrate
from mvp.data_trace import DataAction
from mvp.db import Database
from mvp.parser import MockParser
from mvp.role_three import RoleThreeService
from mvp.role_three_cli import loads, main
from mvp.role_three_common import ConflictError
from mvp.role_two import RoleTwoService


class RoleThreeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.db = Database(self.directory / "test.sqlite3")
        self.two = RoleTwoService(self.db, parser=MockParser(expanded=True))
        self.service = RoleThreeService(self.db, role_two=self.two)
        self.user = "synthetic-user"
        self.event = self.event_for("跟朋友聊完没那么焦虑了。先做小步骤。")

    def event_for(self, content, user=None):
        with self.db.session() as conn:
            event, _ = append_event(conn, user_id=user or self.user, source="h5",
                                    source_message_id=RoleThreeService.__name__ + str(conn.execute("SELECT count(*) FROM raw_events").fetchone()[0]),
                                    event_type="utterance", content=content, parse_status="parsed")
        return event["event_id"]

    def write_args(self, key="request", event=None):
        return {"user_id": self.user, "request_id": key, "source_event_id": event or self.event}

    def diary(self, **kwargs):
        args = {**self.write_args("diary"), "source_version": 1, "fragment_id": "fragment-1",
                "content": "跟朋友聊完没那么焦虑了", "occurred_on": "2026-11-29"}
        args.update(kwargs)
        return self.service.diary.save(**args)

    def candidate(self, **kwargs):
        args = {**self.write_args("candidate"), "source_version": 1, "start": 0, "end": 12}
        args.update(kwargs)
        return self.service.experiences.candidate(**args)

    def task(self, key="task", user=None):
        result = self.two.task_data.ingest(user_id=user or self.user, source="h5", source_message_id=key, content="待办：合成测试任务")
        return result["tasks"][0]["record_id"]

    def case(self, case_id="case-1"):
        return {"case_id": case_id, "conversation_id": "synthetic-conversation", "event_id": self.event,
                "requirement_ids": ["R3-DIARY-01"], "operation_keys": [], "expected": "保存一条日记", "actual": "尚未检查"}

    def judgement(self, review_id="review-1", **changes):
        data = {"review_id": review_id, "stage": "initial", "function_result": "pass", "expression_result": "pass",
                "error_tags": [], "severity": "none", "comment": "合成样例", "reviewer": "reviewer-a",
                "reviewed_at": "2026-12-01T08:00:00Z", "fix_version": "", "regression_result": "not_run", "supersedes": []}
        data.update(changes)
        return data

    def import_case(self, case=None, review=None, version=0):
        item = {"case": case or self.case(), "expected_version": version}
        if review is not None:
            item["review"] = review
        return self.service.annotations.import_records(user_id=self.user, records=[item])[0]

    def test_diary_literal_date_and_idempotency(self):
        result = self.diary()
        self.assertTrue(self.diary()["duplicate"])
        second = self.diary(request_id="other-request")
        self.assertEqual(second["entry_id"], result["entry_id"])
        self.assertFalse(second["created"])
        row, = self.service.diary.read_day(user_id=self.user, day="2026-11-29")
        self.assertEqual(row["original"], "跟朋友聊完没那么焦虑了")
        self.assertNotEqual(row["created_at"][:10], row["occurred_on"])
        self.assertEqual(row["source_version"], 1)
        with self.assertRaises(ConflictError):
            self.diary(content="先做小步骤")
        with self.assertRaises(ValueError):
            self.diary(request_id="fabricated", content="用户没有说的话")
        with self.assertRaises(ValueError):
            self.diary(request_id="date", occurred_on="2026-02-30")

    def test_unknown_date_does_not_use_creation_date(self):
        self.diary(occurred_on=None)
        self.assertEqual(len(self.service.diary.read_day(user_id=self.user, day=None)), 1)
        report = self.service.reviews.week(user_id=self.user, day="2026-11-29")
        self.assertEqual(report["summary"]["diary_count"], 0)
        self.assertEqual(report["unplaced_diary_count"], 1)

    def test_diary_foreign_source_and_link_are_rejected(self):
        foreign = self.event_for("跟朋友聊完没那么焦虑了", user="other")
        with self.assertRaises(LookupError):
            self.diary(source_event_id=foreign)
        with self.assertRaises(LookupError):
            self.diary(linked_task_id=self.task("foreign", user="other"))
        self.assertEqual(self.service.diary.read_day(user_id="other", day="2026-11-29"), [])

    def test_diary_correction_version_and_candidate_invalidation(self):
        saved = self.diary()
        candidate = self.candidate(entry_id=saved["entry_id"], end=len("跟朋友聊完没那么焦虑了"))
        args = {**self.write_args("diary-edit"), "entry_id": saved["entry_id"], "expected_version": 1,
                "occurred_on": "2026-11-28", "excluded": True}
        self.service.diary.update(**args)
        with self.assertRaises(ConflictError):
            self.service.diary.update(**{**args, "request_id": "stale"})
        self.assertEqual(self.service.diary.read_day(user_id=self.user, day="2026-11-28"), [])
        self.assertEqual(len(self.service.diary.read_day(user_id=self.user, day="2026-11-28", include_excluded=True)), 1)
        with self.assertRaises(ConflictError):
            self.service.experiences.change(**self.write_args("confirm"), experience_id=candidate["experience_id"], expected_version=1, action="confirm")

    def test_ingest_diary_fragments_use_role_two_stable_identifiers(self):
        result = self.two.task_data.ingest(user_id=self.user, source="h5", source_message_id="mixed", content="今天背完单词了，跟朋友聊完没那么焦虑了。")
        saved = self.service.diary.save_parsed(user_id=self.user, event_id=result["event_id"])
        again = self.service.diary.save_parsed(user_id=self.user, event_id=result["event_id"])
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["entry_id"], again[0]["entry_id"])
        self.assertTrue(again[0]["duplicate"])

    def test_concurrent_diary_retry_and_conflict(self):
        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(lambda _: self.diary(), range(2)))
        self.assertEqual(len({o["entry_id"] for o in outcomes}), 1)
        self.assertEqual(sum(o["duplicate"] for o in outcomes), 1)

    def test_transaction_rolls_back_business_write_if_trace_fails(self):
        with patch("mvp.role_three_common.write_trace", side_effect=ValueError("injected failure")):
            with self.assertRaises(ValueError):
                self.diary()
        self.assertEqual(self.service.diary.read_day(user_id=self.user, day="2026-11-29"), [])
        self.assertFalse(self.diary()["duplicate"])

    def test_plan_confirmation_order_versions_and_history(self):
        task_a, task_b = self.task("a"), self.task("b")
        args = {**self.write_args("plan"), "day": "2026-12-02", "items": [{"task_id": task_b, "note": "先做"}, {"task_id": task_a, "note": "后做"}], "confirmed": False}
        with self.assertRaises(ValueError):
            self.service.plans.save(**args)
        self.assertIsNone(self.service.plans.read(user_id=self.user, day="2026-12-02"))
        result = self.service.plans.save(**{**args, "confirmed": True})
        self.assertEqual(result["version"], 1)
        row = self.service.plans.read(user_id=self.user, day="2026-12-02")
        self.assertEqual([i["task_id"] for i in row["items"]], [task_b, task_a])
        with self.assertRaises(ConflictError):
            self.service.plans.save(**{**args, "confirmed": True, "request_id": "stale"})
        self.service.plans.save(**{**args, "confirmed": True, "request_id": "new", "expected_version": 1, "items": []})
        with self.db.session() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM r3_plan_history").fetchone()[0], 2)

    def test_plan_rejects_other_users_duplicate_and_closed_tasks(self):
        foreign = self.task("foreign", user="other")
        args = {**self.write_args("plan"), "day": "2026-12-02", "items": [{"task_id": foreign, "note": ""}], "confirmed": True}
        with self.assertRaises(LookupError):
            self.service.plans.save(**args)
        own = self.task()
        with self.assertRaises(ValueError):
            self.service.plans.save(**{**args, "items": [{"task_id": own, "note": ""}] * 2})
        self.two.task_data.correct(user_id=self.user, source="h5", source_message_id="done", target_record_id=own, content="完成", changes={"status": "done"})
        with self.assertRaises(ValueError):
            self.service.plans.save(**{**args, "items": [{"task_id": own, "note": ""}]})

    def test_experience_selected_fallback_edit_confirm_search_and_withdraw(self):
        candidate = self.candidate()
        self.assertEqual(self.service.experiences.search(user_id=self.user), [])
        row = self.service.experiences.get(user_id=self.user, experience_id=candidate["experience_id"])
        self.assertEqual(row["text"], row["original"])
        self.assertEqual(row["source"]["event_id"], self.event)
        edit = self.service.experiences.change(**self.write_args("edit"), experience_id=candidate["experience_id"], expected_version=1,
            action="edit", text="先完成一个小步骤", tags=["行动", "行动"])
        confirm_args = {**self.write_args("confirm"), "experience_id": candidate["experience_id"], "expected_version": edit["version"], "action": "confirm"}
        confirmed = self.service.experiences.change(**confirm_args)
        again = self.service.experiences.change(**{**confirm_args, "request_id": "confirm-again"})
        self.assertFalse(again["created"])
        found, = self.service.experiences.search(user_id=self.user, query="小步骤", tags=["行动"])
        self.assertEqual(found["tags"], ["行动"])
        self.assertEqual(self.service.experiences.search(user_id=self.user, query="%"), [])
        self.service.experiences.change(**self.write_args("withdraw"), experience_id=candidate["experience_id"], expected_version=confirmed["version"], action="withdraw")
        self.assertEqual(self.service.experiences.search(user_id=self.user), [])

    def test_cancel_never_collects_and_invalid_selections_fail(self):
        candidate = self.candidate()
        self.service.experiences.change(**self.write_args("cancel"), experience_id=candidate["experience_id"], expected_version=1, action="cancel")
        with self.assertRaises(ConflictError):
            self.service.experiences.change(**self.write_args("confirm"), experience_id=candidate["experience_id"], expected_version=2, action="confirm")
        for changes in ({"end": 999}, {"start": True}, {"end": 0}, {"start": 5, "end": 3}, {"source_version": True}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.candidate(request_id="bad", **changes)
        with self.assertRaises(LookupError):
            self.service.experiences.get(user_id="other", experience_id=candidate["experience_id"])

    def test_source_exclusion_filters_review_but_keeps_confirmed_private(self):
        self.diary()
        candidate = self.candidate()
        self.service.experiences.change(**self.write_args("confirm"), experience_id=candidate["experience_id"], expected_version=1, action="confirm")
        self.service.sources.set_excluded(**self.write_args("exclude"), expected_version=1, excluded=True)
        self.assertEqual(self.service.diary.read_day(user_id=self.user, day="2026-11-29"), [])
        self.assertEqual(len(self.service.experiences.search(user_id=self.user)), 1)
        self.assertEqual(self.service.experiences.search(user_id=self.user, for_review=True), [])
        with self.assertRaises(ConflictError):
            self.candidate(request_id="old-source")
        self.service.sources.set_excluded(**self.write_args("include"), expected_version=2, excluded=False)
        with self.assertRaises(ConflictError):
            self.candidate(request_id="stale-source")

    def test_local_purge_clears_module_copies_and_exports_without_claiming_global_delete(self):
        saved = self.diary()
        candidate = self.candidate()
        self.import_case(review=self.judgement(comment="跟朋友聊完没那么焦虑了"))
        args = {**self.write_args("purge"), "expected_version": 1}
        result = self.service.sources.purge_local(**args)
        self.assertFalse(result["global_deletion_complete"])
        self.assertTrue(self.service.sources.purge_local(**args)["duplicate"])
        with self.assertRaises(ConflictError):
            self.diary()
        row = self.service.experiences.get(user_id=self.user, experience_id=candidate["experience_id"])
        self.assertEqual(row["text"], "")
        self.assertIsNone(row["source"]["content"])
        self.assertEqual(self.service.annotations.regression_jsonl(user_id=self.user), "")
        self.assertEqual(self.service.annotations.trace_jsonl(user_id=self.user), "")
        with self.db.session() as conn:
            self.assertEqual(conn.execute("SELECT original FROM r3_diary WHERE entry_id=?", (saved["entry_id"],)).fetchone()[0], "")
            self.assertNotIn("焦虑", conn.execute("SELECT data_json FROM r3_reviews").fetchone()[0])
            # 公共层尚未删除，接口必须诚实返回局部完成。
            self.assertIn("焦虑", conn.execute("SELECT content FROM raw_events WHERE event_id=?", (self.event,)).fetchone()[0])

    def test_weekly_review_historical_week_and_unavailable_completion_count(self):
        self.diary()
        habit = self.two.habits.define(DataAction(self.user, "h5", "habit", "定义散步习惯"), name="散步")
        self.two.habits.check_in(DataAction(self.user, "h5", "check", "散步十分钟"), habit_id=habit["habit"]["habit_id"], occurred_on="2026-11-29", amount="十分钟", partial=True)
        report = self.service.reviews.week(user_id=self.user, day="2026-11-29")
        self.assertEqual((report["from_day"], report["to_day"]), ("2026-11-23", "2026-11-29"))
        self.assertEqual(report["summary"]["diary_count"], 1)
        self.assertEqual(report["summary"]["checkin_count"], 1)
        self.assertEqual(report["summary"]["partial_checkin_count"], 1)
        self.assertIsNone(report["summary"]["completed_task_count"])
        self.assertFalse(report["statistics_complete"])
        self.assertEqual(self.service.reviews.week(user_id=self.user, day="2026-11-30")["summary"]["diary_count"], 0)

    def test_annotation_idempotency_validation_and_versioned_update(self):
        case, review = self.case(), self.judgement()
        self.import_case(case, review)
        duplicate = self.import_case(case, review)
        self.assertTrue(duplicate["review_duplicate"])
        with self.assertRaises(ConflictError):
            self.import_case({**case, "actual": "修改"})
        self.import_case({**case, "actual": "修改"}, version=1)
        self.assertEqual(self.service.annotations.summary(user_id=self.user)["pending_cases"], 1)
        for bad in ({"error_tags": ["其他"]}, {"function_result": "fail"}, {"regression_result": "pass"}, {"reviewed_at": "昨天"}, {"extra": "value"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.import_case(review={**review, **bad})
        with self.assertRaises(LookupError):
            self.service.annotations.import_records(user_id="other", records=[{"case": case, "expected_version": 0}])

    def test_annotation_disagreement_adjudication_and_new_round_keep_history(self):
        initial = self.judgement()
        self.import_case(review=initial)
        second = self.judgement("review-2", stage="second", function_result="fail", error_tags=["日期"],
                                severity="major", reviewer="reviewer-b", supersedes=["review-1"])
        self.import_case(review=second, version=1)
        self.assertEqual(self.service.annotations.summary(user_id=self.user)["pending_cases"], 1)
        with self.assertRaises(ConflictError):
            self.import_case(review=self.judgement("new-initial", supersedes=["review-2"]), version=1)
        dispute = {**second, "review_id": "dispute", "stage": "disagreement", "supersedes": ["review-1", "review-2"]}
        self.import_case(review=dispute, version=1)
        adjudicated = {**second, "review_id": "decision", "stage": "adjudication", "supersedes": ["dispute"]}
        self.import_case(review=adjudicated, version=1)
        summary = self.service.annotations.summary(user_id=self.user)
        self.assertEqual(summary["review_history_count"], 4)
        self.assertEqual(summary["error_tags"]["日期"], 1)
        self.assertEqual(summary["denominators"]["judgements"], 1)
        self.import_case(review=self.judgement("regression", supersedes=["decision"], fix_version="abc123", regression_result="pass"), version=1)
        self.assertEqual(self.service.annotations.summary(user_id=self.user)["review_history_count"], 5)

    def test_import_batch_is_atomic_and_operation_links_are_real(self):
        with self.assertRaises(ValueError):
            self.service.annotations.import_records(user_id=self.user, records=[
                {"case": self.case("good"), "expected_version": 0},
                {"case": {**self.case("bad"), "operation_keys": ["model-planned-save"]}, "expected_version": 0}])
        self.assertEqual(self.service.annotations.summary(user_id=self.user)["total_cases"], 0)
        self.diary()
        self.import_case({**self.case(), "operation_keys": ["r3:diary"]})

    def test_exports_preserve_every_review_and_missing_evidence(self):
        self.diary()
        case = {**self.case(), "expected": "=SUM(1,2)", "actual": "多行\n含逗号,与引号\""}
        self.import_case(case, self.judgement())
        self.import_case(case, self.judgement("again", supersedes=["review-1"]), version=1)
        csv_rows = list(csv.DictReader(io.StringIO(self.service.annotations.annotations_csv(user_id=self.user))))
        self.assertEqual(len(csv_rows), 2)
        self.assertEqual(csv_rows[0]["actual"], case["actual"])
        self.assertTrue(csv_rows[0]["expected"].startswith("'="))
        trace, = [json.loads(line) for line in self.service.annotations.trace_jsonl(user_id=self.user).splitlines()]
        self.assertIn("delivery", trace["missing_stages"])
        self.assertIn("reply", trace["missing_stages"])
        self.assertNotIn("persist", trace["missing_stages"])
        self.assertEqual(len(trace["reviews"]), 2)
        regression = json.loads(self.service.annotations.regression_jsonl(user_id=self.user))
        self.assertFalse(regression["real_delivery_enabled"])
        self.assertEqual(self.service.annotations.trace_jsonl(user_id="other"), "")

    def test_migrations_upgrade_old_and_version_one_and_are_repeatable(self):
        for version in (0, 1):
            db = Database(self.directory / f"old-{version}.sqlite3")
            db.init()
            with db.session() as conn:
                event, _ = append_event(conn, user_id=self.user, source="h5", source_message_id="legacy", event_type="utterance", content="旧原话")
                if version:
                    sql = Path("mvp/migrations/001_role_two.sql").read_text()
                    conn.executescript(sql)
                    conn.execute("PRAGMA user_version=1")
            migrate(db)
            migrate(db)
            with db.session() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(conn.execute("SELECT content FROM raw_events WHERE event_id=?", (event["event_id"],)).fetchone()[0], "旧原话")
        with self.db.session() as conn:
            conn.execute("PRAGMA user_version=999")
        with self.assertRaises(RuntimeError):
            migrate(self.db)

    def test_cli_import_export_and_strict_json(self):
        fixture = self.directory / "input.jsonl"
        fixture.write_text(json.dumps({"case": self.case(), "expected_version": 0, "review": self.judgement()}, ensure_ascii=False) + "\n")
        with patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(main(["--db", str(self.db.path), "--user", self.user, "import-annotations", "--input", str(fixture)]), 0)
            self.assertEqual(main(["--db", str(self.db.path), "--user", self.user, "export", "--directory", str(self.directory / "exports")]), 0)
        self.assertEqual({p.name for p in (self.directory / "exports").iterdir()}, {"trace.jsonl", "annotations.csv", "regression.jsonl"})
        for value in ('{"x":1,"x":2}', '{"x":NaN}'):
            with self.assertRaises(ValueError):
                loads(value)

    def completion(self, task_id, key, day, *, parent=None):
        completed = self.two.task_data.correct(user_id=self.user, source="h5", source_message_id=key,
            target_record_id=task_id, content=f"{day} 完成合成测试任务", changes={"status": "done"})
        with self.db.session() as conn:
            event_id = conn.execute("SELECT source_event_id FROM tasks WHERE record_id=?", (task_id,)).fetchone()[0]
        return {"completion_id": key, "completion_version": 1, "record_id": task_id,
                "source_event_id": event_id, "completion_event_id": completed["event_id"],
                "evidence_sources": [{"event_id": event_id, "source_version": 1}, {"event_id": completed["event_id"], "source_version": 1}],
                "completed_on": day, "completed_at": None, "recorded_at": "2026-11-30T04:00:00Z",
                "completion_date_source": "explicit_date", "completion_evidence": f"{day} 完成合成测试任务",
                "task_level": "step" if parent else "root", "parent_record_id": parent,
                "root_record_id": parent or task_id, "is_user_action": True}

    def attach_completion_reader(self, roots, steps=None, unplaced=None):
        def reader(*, conn, user_id, from_day, to_day):
            return {"contract_version": "2", "time_zone": "Asia/Shanghai", "from_day": from_day, "to_day": to_day,
                    "completed_tasks": [r for r in roots if from_day <= r["completed_on"] <= to_day],
                    "completed_steps": [r for r in (steps or []) if from_day <= r["completed_on"] <= to_day],
                    "unplaced_completions": unplaced or [], "unplaced_scope": "all_user_history"}
        self.service.reviews.completion_reader = reader

    def test_completion_adapter_backfill_parent_step_and_repeat_week_count(self):
        root, child = self.task("root"), self.task("child")
        self.two.task_data.correct(user_id=self.user, source="h5", source_message_id="link", target_record_id=child,
            content="关联子步骤", changes={"payload": {"parent_record_id": root}})
        first = self.completion(root, "done-first", "2026-11-24")
        self.two.task_data.correct(user_id=self.user, source="h5", source_message_id="reopen", target_record_id=root,
            content="返工", changes={"status": "in_progress"})
        second = self.completion(root, "done-second", "2026-11-29")
        step = self.completion(child, "done-step", "2026-11-25", parent=root)
        self.attach_completion_reader([first, second, second], [step])
        report = self.service.reviews.week(user_id=self.user, day="2026-11-29")
        self.assertEqual(report["summary"]["completed_task_count"], 1)
        self.assertEqual(report["summary"]["completed_step_count"], 1)
        self.assertEqual(report["daily_completed_task_counts"]["2026-11-24"], 1)
        self.assertEqual(sum(report["daily_completed_task_counts"].values()), 1)
        self.assertTrue(report["statistics_complete"])
        self.assertEqual(self.service.reviews.day(user_id=self.user, day="2026-11-29")["summary"]["completed_task_count"], 1)
        self.assertEqual(self.service.reviews.week(user_id=self.user, day="2026-11-30")["summary"]["completed_task_count"], 0)

    def test_completion_adapter_rework_history_exclusion_and_stale_sources(self):
        identifier = self.task()
        completed = self.completion(identifier, "done", "2026-11-29")
        self.attach_completion_reader([completed])
        self.two.task_data.correct(user_id=self.user, source="h5", source_message_id="rework", target_record_id=identifier,
                                  content="继续返工", changes={"status": "in_progress"})
        self.assertEqual(self.service.reviews.week(user_id=self.user, day="2026-11-29")["summary"]["completed_task_count"], 1)
        self.service.sources.set_excluded(**self.write_args("exclude", event=completed["completion_event_id"]), expected_version=1, excluded=True)
        self.assertEqual(self.service.reviews.week(user_id=self.user, day="2026-11-29")["summary"]["completed_task_count"], 0)
        self.service.sources.set_excluded(**self.write_args("include", event=completed["completion_event_id"]), expected_version=2, excluded=False)
        with self.assertRaises(ConflictError):
            self.service.reviews.week(user_id=self.user, day="2026-11-29")

    def test_completion_adapter_rejects_inferred_dates_conflicting_ids_and_foreign_tasks(self):
        identifier = self.task()
        completion = self.completion(identifier, "done", "2026-11-29")
        for changes in ({"completion_date_source": "unknown"}, {"task_level": "unknown"}, {"completion_version": True},
                        {"completion_evidence": "虚构原话"}, {"completed_at": "2026-11-28T02:00:00Z"}, {"evidence_sources": []}):
            self.attach_completion_reader([{**completion, **changes}])
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.service.reviews.week(user_id=self.user, day="2026-11-29")
        self.attach_completion_reader([completion, {**completion, "completion_version": 2}])
        with self.assertRaises(ConflictError):
            self.service.reviews.week(user_id=self.user, day="2026-11-29")
        self.attach_completion_reader([{**completion, "record_id": self.task("foreign", user="other")}])
        with self.assertRaises(LookupError):
            self.service.reviews.week(user_id=self.user, day="2026-11-29")

    def test_unknown_completion_has_global_scope_and_never_counts_as_this_week(self):
        identifier = self.task()
        with self.db.session() as conn:
            event_id = conn.execute("SELECT source_event_id FROM tasks WHERE record_id=?", (identifier,)).fetchone()[0]
        self.attach_completion_reader([], unplaced=[{"record_id": identifier, "source_event_id": event_id,
                                                     "missing_fields": ["completed_on", "task_level"]}])
        report = self.service.reviews.week(user_id=self.user, day="2026-11-29")
        self.assertEqual(report["summary"]["completed_task_count"], 0)
        self.assertEqual(report["unplaced_scope"], "all_user_history")
        self.assertFalse(report["statistics_complete"])

    def test_annotation_new_review_rejects_stale_case_version(self):
        self.import_case()
        with self.assertRaises(ConflictError):
            self.import_case(review=self.judgement(), version=0)
        self.assertEqual(self.service.annotations.summary(user_id=self.user)["review_history_count"], 0)

    def test_local_purge_cleans_plan_current_and_historical_notes(self):
        identifier = self.task()
        with self.db.session() as conn:
            event_id = conn.execute("SELECT source_event_id FROM tasks WHERE record_id=?", (identifier,)).fetchone()[0]
        self.service.plans.save(**self.write_args("plan"), day="2026-12-02", confirmed=True,
                                items=[{"task_id": identifier, "note": "该来源的私人备注"}])
        self.service.sources.purge_local(**self.write_args("purge", event=event_id), expected_version=1)
        plan = self.service.plans.read(user_id=self.user, day="2026-12-02")
        self.assertEqual(plan["items"], [])
        self.assertEqual(plan["version"], 2)
        with self.db.session() as conn:
            self.assertTrue(all(r[0] == "[]" for r in conn.execute("SELECT items_json FROM r3_plan_history")))

    def test_migration_failure_rolls_back_schema_and_version(self):
        migration_dir = self.directory / "bad-migrations"
        migration_dir.mkdir()
        (migration_dir / "001_role_two.sql").write_text(Path("mvp/migrations/001_role_two.sql").read_text())
        (migration_dir / "002_bad.sql").write_text("CREATE TABLE r3_test (id TEXT);\nINVALID SQL;\n")
        old = Database(self.directory / "rollback.sqlite3")
        with patch("mvp.data_migrations.MIGRATIONS", migration_dir), self.assertRaises(sqlite3.OperationalError):
            migrate(old)
        with old.session() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='r3_test'").fetchone())
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='habits'").fetchone())

    def test_csv_round_trip_history_pending_and_literal_formula_text(self):
        case = {**self.case(), "expected": "'=仅为原文", "actual": "\t=不是公式"}
        self.import_case(case, self.judgement())
        updated = {**case, "actual": "新版本"}
        self.import_case(updated, version=1)
        csv_text = self.service.annotations.annotations_csv(user_id=self.user)
        records = records_from_csv(csv_text)
        self.assertEqual(records[0]["case"], case)
        self.assertNotIn("review", records[1])
        self.service.annotations.import_records(user_id=self.user, records=records)
        self.assertEqual(self.service.annotations.summary(user_id=self.user)["review_history_count"], 1)
        records[1]["review"] = self.judgement("version-two-review")
        self.service.annotations.import_records(user_id=self.user, records=records)
        self.assertEqual(self.service.annotations.summary(user_id=self.user)["reviewed_cases"], 1)

    def test_csv_rejects_missing_review_id_duplicate_headers_and_bad_array(self):
        self.import_case()
        rows = list(csv.DictReader(io.StringIO(self.service.annotations.annotations_csv(user_id=self.user))))
        fields = list(rows[0])
        for changes in ({"reviewer": "new-reviewer"}, {"requirement_ids": "R3-1"}, {"case_version": "True"}):
            output = io.StringIO()
            writer = csv.DictWriter(output, fieldnames=fields)
            writer.writeheader()
            writer.writerow({**rows[0], **changes})
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                records_from_csv(output.getvalue())
        with self.assertRaises(ValueError):
            records_from_csv("case_id,case_id\nx,x\n")

    def test_cli_csv_can_save_manual_judgement(self):
        self.import_case()
        rows = list(csv.DictReader(io.StringIO(self.service.annotations.annotations_csv(user_id=self.user))))
        review = self.judgement()
        rows[0].update({key: json.dumps(value, ensure_ascii=False) if isinstance(value, list) else value for key, value in review.items()})
        fixture = self.directory / "filled.csv"
        with fixture.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        with patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(main(["--db", str(self.db.path), "--user", self.user,
                                   "import-annotations", "--format", "csv", "--input", str(fixture)]), 0)
        self.assertEqual(self.service.annotations.summary(user_id=self.user)["reviewed_cases"], 1)

    def test_saved_evidence_is_actual_and_purged_across_confirmation_events(self):
        saved = self.diary()
        candidate = self.candidate()
        confirm_event = self.event_for("确认收录")
        self.service.experiences.change(**self.write_args("confirm", event=confirm_event),
            experience_id=candidate["experience_id"], expected_version=1, action="confirm")
        with self.db.session() as conn:
            trace = json.loads(conn.execute("SELECT data_json FROM trace_entries WHERE event_id=? AND step_key='r3:diary'", (self.event,)).fetchone()[0])
            self.assertEqual(trace["saved"]["entry_id"], saved["entry_id"])
            self.assertEqual(trace["saved"]["original"], "跟朋友聊完没那么焦虑了")
            self.assertEqual(trace["saved"]["occurred_on"], "2026-11-29")
            self.assertTrue(all("焦虑" not in r[0] for r in conn.execute("SELECT result_json FROM r3_commands")))
        self.service.sources.purge_local(**self.write_args("purge"), expected_version=1)
        exported = self.service.annotations.trace_jsonl(user_id=self.user)
        self.assertNotIn("焦虑", exported)
        self.assertIn("redacted_by_role_three", exported)
        self.assertIn(confirm_event, exported)

    def test_null_or_boolean_versions_cannot_disable_optimistic_locking(self):
        for version in (None, True, 0, "1"):
            with self.subTest(version=version):
                with self.assertRaises(ValueError):
                    self.diary(source_version=version)
                with self.assertRaises(ValueError):
                    self.candidate(source_version=version)
                with self.assertRaises(ValueError):
                    self.service.sources.set_excluded(**self.write_args("exclude"), expected_version=version, excluded=True)
        self.assertEqual(self.service.sources.read(user_id=self.user, event_id=self.event)["source_version"], 1)


if __name__ == "__main__":
    unittest.main()
