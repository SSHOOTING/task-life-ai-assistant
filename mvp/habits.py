from __future__ import annotations

from datetime import datetime
from typing import Callable
from uuid import uuid4

from .channel import utc_now
from .data_trace import DataAction, execute_action
from .db import Database
from .records import get_task, insert_tasks, update_task
from .task_fields import BUSINESS_TIMEZONE, require_text, validate_task_date


def _get_habit(conn, user_id: str, habit_id: str) -> dict:
    habit = conn.execute("SELECT * FROM habits WHERE user_id=? AND habit_id=?", (user_id, habit_id)).fetchone()
    if habit is None:
        raise LookupError("找不到习惯")
    return dict(habit)


def _require_available_slot(conn, user_id: str) -> None:
    active = conn.execute("SELECT count(*) FROM habits WHERE user_id=? AND state='active'", (user_id,)).fetchone()[0]
    if active >= 3:
        raise ValueError("同时最多有三项进行中的习惯")


class HabitService:
    def __init__(self, db: Database, clock: Callable[[], datetime]):
        self.db = db
        self.clock = clock

    def define(self, action: DataAction, *, name: str, frequency: str = "daily", min_version: str | None = None) -> dict:
        require_text("name", name)
        if frequency not in ("daily", "weekly"):
            raise ValueError("frequency 须为 daily 或 weekly")
        if min_version is not None:
            require_text("min_version", min_version)
        cleaned = name.strip()

        def apply(conn, event_id):
            _require_available_slot(conn, action.user_id)
            if conn.execute("SELECT 1 FROM habits WHERE user_id=? AND name_key=?",
                            (action.user_id, cleaned.casefold())).fetchone():
                raise ValueError("同名习惯已存在")
            habit_id, now = str(uuid4()), utc_now()
            conn.execute(
                """INSERT INTO habits (habit_id,user_id,name,name_key,frequency,state,min_version,
                                       source_event_id,created_at,updated_at)
                   VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)""",
                (habit_id, action.user_id, cleaned, cleaned.casefold(), frequency, min_version, event_id, now, now),
            )
            return {"habit": _get_habit(conn, action.user_id, habit_id), "created": True}

        return execute_action(self.db, action, "habit.define", apply)

    def set_state(self, action: DataAction, *, habit_id: str, state: str) -> dict:
        require_text("habit_id", habit_id)
        if state not in ("active", "paused", "dormant", "retired"):
            raise ValueError("习惯状态无效")

        def apply(conn, _):
            before = _get_habit(conn, action.user_id, habit_id)["state"]
            if state != before:
                if state == "active":
                    _require_available_slot(conn, action.user_id)
                conn.execute("UPDATE habits SET state=?, updated_at=? WHERE habit_id=? AND user_id=?",
                             (state, utc_now(), habit_id, action.user_id))
            return {"habit": _get_habit(conn, action.user_id, habit_id), "previous_state": before,
                    "changed": state != before}

        return execute_action(self.db, action, "habit.state", apply)

    def check_in(self, action: DataAction, *, habit_id: str, occurred_on: str, amount: str | None = None,
                 partial: bool = False) -> dict:
        require_text("habit_id", habit_id)
        require_text("occurred_on", occurred_on)
        validate_task_date(occurred_on)
        if occurred_on > self.clock().astimezone(BUSINESS_TIMEZONE).date().isoformat():
            raise ValueError("打卡日期不能在未来")
        if amount is not None:
            require_text("amount", amount)
        if type(partial) is not bool:
            raise ValueError("partial 须为布尔值")

        def apply(conn, event_id):
            habit = _get_habit(conn, action.user_id, habit_id)
            linked = conn.execute("SELECT record_id FROM habit_checkins WHERE habit_id=? AND occurred_on=?",
                                  (habit_id, occurred_on)).fetchone()
            task = get_task(conn, record_id=linked["record_id"], user_id=action.user_id) if linked else None
            if task and task["status"] == "done":
                return {"task": task, "created": False, "restored": False}
            if habit["state"] != "active":
                raise ValueError("须先恢复该习惯再打卡")
            if task:
                updated = update_task(conn, record_id=task["record_id"], user_id=action.user_id,
                                      changes={"status": "done"})
                return {"task": updated, "created": False, "restored": True}
            record, = insert_tasks(conn, user_id=action.user_id, source_event_id=event_id, records=[{
                "kind": "daily_task", "title": habit["name"], "content": action.content, "status": "done",
                "occurred_on": occurred_on, "confidence": 1, "evidence": action.content,
                "payload": {"habit_id": habit_id, "amount": amount, "partial": partial},
            }])
            conn.execute("INSERT INTO habit_checkins VALUES (?, ?, ?)",
                         (habit_id, occurred_on, record["record_id"]))
            return {"task": record, "created": True, "restored": False}

        return execute_action(self.db, action, "habit.check_in", apply)

    def list(self, *, user_id: str) -> list[dict]:
        require_text("user_id", user_id)
        with self.db.session() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM habits WHERE user_id=? ORDER BY created_at, rowid", (user_id,),
            )]
