from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Callable

from .c_task_service import TaskDataService
from .data_trace import TraceLog
from .db import Database
from .habits import HabitService
from .parser import Parser, build_parser
from .reminders import ReminderService
from .task_fields import require_text, validate_task_date
from .task_planning import read_payload


def _now() -> datetime:
    return datetime.now(timezone.utc)


class RoleTwoService:
    """队员②的进程内装配入口。其他模块通过各自接口调用。"""

    def __init__(self, db: Database, *, parser: Parser | None = None, clock: Callable[[], datetime] = _now):
        self.db = db
        self.task_data = TaskDataService(db, parser if parser is not None else build_parser(expanded=True), expanded=True)
        self.habits = HabitService(db, clock)
        self.reminders = ReminderService(db, clock)
        self.trace = TraceLog(db)

    def facts_day(self, *, user_id: str, day: str) -> dict:
        return self._facts(user_id, day, day)

    def facts_week(self, *, user_id: str, day: str) -> dict:
        require_text("day", day)
        validate_task_date(day)
        current = date.fromisoformat(day)
        first = current - timedelta(days=current.weekday())
        return self._facts(user_id, first.isoformat(), (first + timedelta(days=6)).isoformat())

    def _facts(self, user_id: str, first: str, last: str) -> dict:
        require_text("user_id", user_id)
        require_text("day", first)
        validate_task_date(first)
        tasks, checkins, completed = [], [], []
        with self.db.session() as conn:
            rows = conn.execute(
                """WITH facts AS (
                       SELECT t.record_id,t.kind,t.title,t.content,t.status,t.source_event_id,t.occurred_on,
                              t.payload_json,coalesce(t.occurred_on,date(t.created_at,'+8 hours')) AS fact_day,
                              CASE WHEN t.kind='task' AND t.status='done' AND json_valid(t.payload_json)
                                   THEN date(json_extract(t.payload_json,'$.closed_at'),'+8 hours') END AS completed_on,
                              h.habit_id,t.rowid AS source_order
                       FROM tasks t LEFT JOIN habit_checkins link ON t.record_id=link.record_id
                       LEFT JOIN habits h ON h.habit_id=link.habit_id AND h.user_id=t.user_id
                       WHERE t.user_id=? AND t.status NOT IN ('revoked','cancelled')
                   ) SELECT * FROM facts WHERE fact_day BETWEEN ? AND ? OR completed_on BETWEEN ? AND ?
                     ORDER BY fact_day,source_order""", (user_id, first, last, first, last),
            )
            for row in rows:
                entry = dict(row)
                payload = read_payload(entry)
                entry.pop("payload_json")
                entry.pop("source_order")
                own_task = payload.get("assignee") in (None, "", "我", "本人")
                completed_on = entry["completed_on"]
                if own_task and completed_on is not None and first <= completed_on <= last:
                    completed.append(entry)
                if not entry["fact_day"] or not first <= entry["fact_day"] <= last:
                    continue
                if entry["kind"] == "daily_task" and entry["status"] == "done":
                    entry.update(amount=payload.get("amount"), partial=payload.get("partial", False))
                    checkins.append(entry)
                elif own_task:
                    tasks.append(entry)
        completed.sort(key=lambda entry: entry["completed_on"])
        return {"from_day": first, "to_day": last, "tasks": tasks, "checkins": checkins,
                "completed_tasks": completed}
