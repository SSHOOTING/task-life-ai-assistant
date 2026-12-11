from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Callable

from .channel import append_event, utc_now, validate_message
from .db import Database
from .task_fields import require_text


@dataclass(frozen=True)
class DataAction:
    user_id: str
    source: str
    source_message_id: str
    content: str
    action_key: str | None = None


def write_trace(conn: sqlite3.Connection, event_id: str, key: str, stage: str, data: dict) -> None:
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)
    cursor = conn.execute(
        """INSERT INTO trace_entries (event_id, step_key, stage, data_json, created_at)
           VALUES (?, ?, ?, ?, ?) ON CONFLICT(event_id, step_key) DO NOTHING""",
        (event_id, key, stage, payload, utc_now()),
    )
    if cursor.rowcount == 0:
        found = conn.execute(
            "SELECT stage, data_json FROM trace_entries WHERE event_id=? AND step_key=?",
            (event_id, key),
        ).fetchone()
        if (found["stage"], found["data_json"]) != (stage, payload):
            raise ValueError("同一追踪步骤已有不同的结果")


def trace_input(conn: sqlite3.Connection, event: dict) -> None:
    write_trace(conn, event["event_id"], "input", "input", {
        "source": event["source"], "source_message_id": event["source_message_id"],
    })


class TraceLog:
    def __init__(self, db: Database):
        self.db = db

    def record(self, *, user_id: str, event_id: str, stage: str, key: str, data: dict) -> None:
        require_text("key", key)
        if stage not in ("reply", "delivery", "review") or not isinstance(data, dict):
            raise ValueError("模块证据须包含回复、投递或复核阶段的对象")
        with self.db.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._source(conn, user_id, event_id)
            write_trace(conn, event_id, f"partner:{stage}:{key}", stage, data)

    def read(self, *, user_id: str, event_id: str) -> dict:
        with self.db.session() as conn:
            conn.execute("BEGIN")
            event = self._source(conn, user_id, event_id)
            rows = conn.execute(
                """SELECT step_key, stage, data_json, created_at FROM trace_entries
                   WHERE event_id=? ORDER BY trace_entry_id""", (event_id,),
            ).fetchall()
            entries = [{"key": row["step_key"], "stage": row["stage"], "created_at": row["created_at"],
                        "data": json.loads(row["data_json"])} for row in rows]
            return {"event_id": event_id, "content": event["content"], "entries": entries}

    @staticmethod
    def _source(conn: sqlite3.Connection, user_id: str, event_id: str) -> sqlite3.Row:
        require_text("user_id", user_id)
        require_text("event_id", event_id)
        event = conn.execute("SELECT content FROM raw_events WHERE user_id=? AND event_id=?",
                             (user_id, event_id)).fetchone()
        if event is None:
            raise LookupError("找不到原始事件")
        return event


def execute_action(
    db: Database, action: DataAction, operation: str, apply: Callable[[sqlite3.Connection, str], dict],
) -> dict:
    """同一输入可以确认多个动作，每个动作键保留首次执行结果。"""
    validate_message(action.user_id, action.source, action.source_message_id, action.content)
    key = operation if action.action_key is None else action.action_key
    require_text("action_key", key)
    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        event, _ = append_event(
            conn, user_id=action.user_id, source=action.source, source_message_id=action.source_message_id,
            event_type="utterance", content=action.content, parse_status="parsed",
        )
        if event["event_type"] != "utterance" or event["content"] != action.content:
            raise ValueError("来源消息编号与已保存的原话不一致")
        if event["parse_status"] == "received":
            raise ValueError("原话仍在处理")
        event_id = event["event_id"]
        replay = conn.execute("SELECT operation, result_json FROM action_results WHERE event_id=? AND action_key=?",
                              (event_id, key)).fetchone()
        if replay:
            if replay["operation"] != operation:
                raise ValueError("动作键已用于其他操作")
            return {**json.loads(replay["result_json"]), "duplicate": True}
        trace_input(conn, event)
        result = {**apply(conn, event_id), "event_id": event_id}
        conn.execute("INSERT INTO action_results VALUES (?, ?, ?, ?)",
                     (event_id, key, operation, json.dumps(result, ensure_ascii=False)))
        write_trace(conn, event_id, f"action:{key}", "persist", {"operation": operation, "result": result})
        return {**result, "duplicate": False}
