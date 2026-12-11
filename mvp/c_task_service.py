from __future__ import annotations

import json
import sqlite3

from .channel import append_event, update_event
from .db import Database
from .parser import Parser, validate_parse_result
from .records import get_event, get_task, insert_tasks, list_tasks, task_details, update_task
from .task_fields import validate_task_date


def _require_text(field: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 须为非空字符串")


def _validate_message(user_id: str, source: str, source_message_id: str, content: str) -> None:
    _require_text("user_id", user_id)
    _require_text("source_message_id", source_message_id)
    _require_text("content", content)
    if source not in ("h5", "wechat"):
        raise ValueError("source 须为 h5 或 wechat")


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

    def __init__(self, db: Database, parser: Parser):
        self.db = db
        self.parser = parser
        self.db.init()

    def ingest(self, *, user_id: str, source: str, source_message_id: str, content: str) -> dict:
        _validate_message(user_id, source, source_message_id, content)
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

        # 先提交原话，模型调用期间不持有数据库写锁。
        try:
            parsed = validate_parse_result(self.parser.parse(content, session_id=user_id))
        except Exception:
            error_code = "PARSE_REJECTED"
        else:
            try:
                with self.db.session() as conn:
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
            return _ingest_result(get_event(conn, event_id=event_id, user_id=user_id), duplicate=False)

    def store_response(self, *, user_id: str, event_id: str, response: dict) -> None:
        _require_text("user_id", user_id)
        _require_text("event_id", event_id)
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

    def correct(
        self, *, user_id: str, source: str, source_message_id: str,
        target_record_id: str, content: str, changes: dict,
    ) -> dict:
        _validate_message(user_id, source, source_message_id, content)
        _require_text("target_record_id", target_record_id)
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
            return {"event_id": event_id, "duplicate": duplicate, "target_record_id": target_record_id,
                    "task": updated}

    def tasks(self, *, user_id: str, date: str | None = None) -> list[dict]:
        _require_text("user_id", user_id)
        validate_task_date(date)
        with self.db.session() as conn:
            return list_tasks(conn, user_id=user_id, date=date)

    def event(self, *, user_id: str, event_id: str) -> dict | None:
        _require_text("user_id", user_id)
        _require_text("event_id", event_id)
        with self.db.session() as conn:
            conn.execute("BEGIN")
            return get_event(conn, event_id=event_id, user_id=user_id)

    def task_details(
        self, *, user_id: str, record_id: str | None = None,
        project_id: str | None = None, date: str | None = None,
    ) -> dict:
        _require_text("user_id", user_id)
        with self.db.session() as conn:
            conn.execute("BEGIN")
            return task_details(conn, user_id=user_id, record_id=record_id, project_id=project_id, day=date)
