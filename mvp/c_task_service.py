from __future__ import annotations

import json
import sqlite3

from .channel import append_event, update_event, validate_message
from .data_migrations import migrate
from .data_trace import DataAction, execute_action, trace_input, write_trace
from .db import Database
from .parser import Parser, validate_parse_result
from .records import get_event, get_task, insert_tasks, list_tasks, task_details, update_task
from .reminders import cancel_task_reminders
from .role_two_parsing import confirm_progress, save_parsed_items
from .task_fields import business_today, require_text, validate_task_date


def _ingest_result(event: dict, *, duplicate: bool) -> dict:
    return {
        "event_id": event["event_id"],
        "duplicate": duplicate,
        "parse_status": event["parse_status"],
        "tasks": event["tasks"],
        "parse_result": json.loads(event["parse_result_json"] or "null"),
        "response_payload_json": event["response_payload_json"],
    }


class TaskDataService:
    """C 层事项服务，负责解析与 SQLite 读写。"""

    def __init__(self, db: Database, parser: Parser, *, expanded: bool = False):
        self.db = db
        self.parser = parser
        self.expanded = expanded
        if expanded:
            migrate(db)
        else:
            db.init()

    def ingest(self, *, user_id: str, source: str, source_message_id: str, content: str) -> dict:
        validate_message(user_id, source, source_message_id, content)
        with self.db.session() as conn:
            event, duplicate = append_event(
                conn, user_id=user_id, source=source, source_message_id=source_message_id,
                event_type="utterance", content=content,
            )
            event_id = event["event_id"]
            if duplicate:
                if event["event_type"] != "utterance":
                    raise ValueError("消息编号已用于其他操作")
                return _ingest_result(get_event(conn, event_id=event_id, user_id=user_id), duplicate=True)
            if self.expanded:
                trace_input(conn, event)

        # 先提交原话，模型调用期间不持有数据库写锁。
        try:
            parsed = validate_parse_result(
                self.parser.parse(content, session_id=user_id), expanded=self.expanded,
                source_content=content if self.expanded else None,
            )
        except Exception:
            error_code = "PARSE_REJECTED"
        else:
            try:
                with self.db.session() as conn:
                    if self.expanded:
                        conn.execute("BEGIN IMMEDIATE")
                        parser_result = parsed
                        parsed, created = save_parsed_items(conn, event, parsed)
                        write_trace(conn, event_id, "parse", "parse", {
                            "parser_result": parser_result, "pending_actions": parsed["pending_actions"],
                            "diary_fragment_ids": [piece["fragment_id"] for piece in parsed["diary_fragments"]],
                        })
                        write_trace(conn, event_id, "persist", "persist", {
                            "record_ids": [item["record_id"] for item in created],
                            "duplicate_checkin_ids": parsed["duplicate_checkin_ids"],
                        })
                    else:
                        insert_tasks(conn, user_id=user_id, source_event_id=event_id, records=parsed["records"])
                    update_event(
                        conn, event_id=event_id, parse_status="parsed",
                        parse_result_json=json.dumps(parsed, ensure_ascii=False),
                    )
                    return _ingest_result(get_event(conn, event_id=event_id, user_id=user_id), duplicate=False)
            except (ValueError, sqlite3.IntegrityError):
                error_code = "TASK_BATCH_REJECTED"

        with self.db.session() as conn:
            update_event(
                conn, event_id=event_id, parse_status="failed",
                parse_result_json=json.dumps({"error": error_code}),
            )
            if self.expanded:
                write_trace(conn, event_id, "parse", "parse", {"error": error_code})
                write_trace(conn, event_id, "persist", "persist", {"record_ids": []})
            return _ingest_result(get_event(conn, event_id=event_id, user_id=user_id), duplicate=False)

    def confirm_progress(self, action: DataAction, *, event_id: str, candidate_index: int, target_record_id: str) -> dict:
        if not self.expanded:
            raise ValueError("事项服务尚未启用候选确认")

        def apply(conn, confirmation_event_id):
            return confirm_progress(conn, user_id=action.user_id, event_id=event_id,
                                    candidate_index=candidate_index, target_record_id=target_record_id,
                                    confirmation_event_id=confirmation_event_id)

        return execute_action(self.db, action, "task.confirm_progress", apply)

    def store_response(self, *, user_id: str, event_id: str, response: dict) -> None:
        require_text("user_id", user_id)
        require_text("event_id", event_id)
        if not isinstance(response, dict):
            raise ValueError("response 须为对象")
        payload = json.dumps(response, ensure_ascii=False, allow_nan=False)
        with self.db.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            event = get_event(conn, event_id=event_id, user_id=user_id)
            if event is None:
                raise LookupError("event not found")
            if event["event_type"] != "utterance" or event["parse_status"] == "received":
                raise ValueError("回执只能关联已经处理的原话事件")
            if event["response_payload_json"] is None:
                update_event(conn, event_id=event_id, response_payload_json=payload)
                if self.expanded:
                    write_trace(conn, event_id, "response", "reply", response)

    def correct(
        self, *, user_id: str, source: str, source_message_id: str,
        target_record_id: str, content: str, changes: dict,
    ) -> dict:
        validate_message(user_id, source, source_message_id, content)
        require_text("target_record_id", target_record_id)
        with self.db.session() as conn:
            # 上锁后读当前任务，避免并发纠正记录错误的修改前状态。
            conn.execute("BEGIN IMMEDIATE")
            current = get_task(conn, record_id=target_record_id, user_id=user_id)
            if current is None:
                raise LookupError("task not found")
            event, duplicate = append_event(
                conn, user_id=user_id, source=source, source_message_id=source_message_id,
                event_type="correction", content=content, related_event_id=current["source_event_id"],
                target_record_id=target_record_id, parse_status="parsed",
            )
            event_id = event["event_id"]
            if duplicate:
                if event["event_type"] != "correction" or event["target_record_id"] != target_record_id:
                    raise ValueError("消息编号已用于其他操作或事项")
                snapshot = json.loads(event["parse_result_json"] or "{}")
                updated = snapshot.get("task_snapshot")
                if updated is None:
                    # 兼容旧单进程版本已经保存的纠正回执。
                    cached = json.loads(event["response_payload_json"] or "{}")
                    updated = cached.get("data", {}).get("task")
                if not isinstance(updated, dict):
                    raise ValueError("该纠正已存在，首个任务快照不可用")
            else:
                updated = update_task(conn, record_id=target_record_id, user_id=user_id, changes=changes)
                after = {key: value for key, value in updated.items()
                         if key != "updated_at" and value != current[key]}
                snapshot = {"before": {key: current[key] for key in after}, "after": after,
                            "task_snapshot": updated}
                update_event(conn, event_id=event_id, parse_result_json=json.dumps(snapshot, ensure_ascii=False))
                if self.expanded:
                    _sync_checkin_date(conn, updated)
                    cancelled = cancel_task_reminders(conn, updated)
                    trace_input(conn, event)
                    write_trace(conn, event_id, "persist", "persist", {
                        "target_record_id": target_record_id, "before": snapshot["before"],
                        "after": after, "cancelled_reminder_ids": cancelled,
                    })
            return {"event_id": event_id, "duplicate": duplicate, "target_record_id": target_record_id,
                    "task": updated}

    def tasks(self, *, user_id: str, date: str | None = None) -> list[dict]:
        require_text("user_id", user_id)
        validate_task_date(date)
        with self.db.session() as conn:
            return list_tasks(conn, user_id=user_id, date=date)

    def event(self, *, user_id: str, event_id: str) -> dict | None:
        require_text("user_id", user_id)
        require_text("event_id", event_id)
        with self.db.session() as conn:
            conn.execute("BEGIN")
            return get_event(conn, event_id=event_id, user_id=user_id)

    def task_details(
        self, *, user_id: str, record_id: str | None = None,
        project_id: str | None = None, date: str | None = None,
    ) -> dict:
        require_text("user_id", user_id)
        with self.db.session() as conn:
            conn.execute("BEGIN")
            return task_details(conn, user_id=user_id, record_id=record_id, project_id=project_id, day=date)


def _sync_checkin_date(conn, updated: dict) -> None:
    record_id = updated["record_id"]
    link = conn.execute("SELECT * FROM habit_checkins WHERE record_id=?", (record_id,)).fetchone()
    if link is None:
        return
    day = updated["occurred_on"]
    if updated["kind"] != "daily_task" or not day or day > business_today().isoformat():
        raise ValueError("已关联习惯的打卡须保留有效发生日期和打卡类型")
    if day != link["occurred_on"]:
        duplicate = conn.execute("SELECT 1 FROM habit_checkins WHERE habit_id=? AND occurred_on=?",
                                 (link["habit_id"], day)).fetchone()
        if duplicate:
            raise ValueError("该习惯在目标日期已有打卡")
        conn.execute("UPDATE habit_checkins SET occurred_on=? WHERE record_id=?", (day, record_id))
