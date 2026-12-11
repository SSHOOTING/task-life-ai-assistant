from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .data_trace import DataAction, execute_action, write_trace
from .db import Database
from .records import get_task
from .task_fields import BUSINESS_TIMEZONE, require_text, validate_task_timestamp
from .task_planning import read_payload


MAX_ATTEMPTS = 3
DELIVERY_LEASE = timedelta(minutes=5)
TERMINAL_TASKS = {"done", "cancelled", "revoked"}


@dataclass(frozen=True)
class SendResult:
    status: str
    code: str | None = None


def _timestamp(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("提醒时间须包含时区")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _datetime(value: str) -> datetime:
    # 统一小数秒精度，兼容 Python 3.10 和上游 RFC3339 输入。
    value = re.sub(r"\.(\d+)", lambda match: "." + match[1][:6].ljust(6, "0"), value.upper())
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _zone(name: str):
    require_text("timezone", name)
    if name == "Asia/Shanghai":
        return BUSINESS_TIMEZONE
    if name == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("无法读取该时区") from exc


def _get_reminder(conn, user_id: str, reminder_id: str) -> dict:
    row = conn.execute("SELECT * FROM reminders WHERE user_id=? AND reminder_id=?", (user_id, reminder_id)).fetchone()
    if row is None:
        raise LookupError("找不到提醒")
    return dict(row)


def _cancel(conn, reminder_id: str, code: str) -> None:
    conn.execute("UPDATE reminders SET state='cancelled', next_fire_at=NULL WHERE reminder_id=? AND state='active'",
                 (reminder_id,))
    pending = conn.execute("""SELECT d.*, r.source_event_id FROM reminder_deliveries d
                              JOIN reminders r USING (reminder_id)
                              WHERE d.reminder_id=? AND d.status='pending'""", (reminder_id,)).fetchall()
    conn.execute("UPDATE reminder_deliveries SET status='cancelled', last_code=? WHERE reminder_id=? AND status='pending'",
                 (code, reminder_id))
    for row in pending:
        _trace_delivery(conn, {**dict(row), "status": "cancelled", "last_code": code}, step="cancelled")


def cancel_task_reminders(conn, task: dict) -> list[str]:
    if task["status"] not in TERMINAL_TASKS:
        return []
    ids = [row[0] for row in conn.execute(
        "SELECT reminder_id FROM reminders WHERE user_id=? AND task_id=? AND state='active'",
        (task["user_id"], task["record_id"]),
    )]
    for reminder_id in ids:
        _cancel(conn, reminder_id, "TASK_CLOSED")
    return ids


def _daily_occurrences(plan: dict, first: datetime, now: datetime) -> tuple[datetime, datetime]:
    zone = _zone(plan["timezone"])
    wall_time = _datetime(plan["scheduled_at"]).astimezone(zone).time()
    local_day = now.astimezone(zone).date()
    latest = datetime.combine(local_day, wall_time, tzinfo=zone)
    if latest > now:
        latest = datetime.combine(local_day - timedelta(days=1), wall_time, tzinfo=zone)
    latest = max(first, latest)
    next_day = latest.astimezone(zone).date() + timedelta(days=1)
    return latest, datetime.combine(next_day, wall_time, tzinfo=zone)


def _record_occurrence(conn, plan: dict, due: datetime, now: datetime) -> None:
    expires = due + timedelta(seconds=plan["valid_for_seconds"])
    status = "pending" if now < expires else "expired"
    delivery_id = str(uuid4())
    insert = conn.execute(
        """INSERT INTO reminder_deliveries (delivery_id,reminder_id,due_at,expires_at,status,retry_at,last_code)
           VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(reminder_id,due_at) DO NOTHING""",
        (delivery_id, plan["reminder_id"], _timestamp(due), _timestamp(expires), status, _timestamp(due),
         None if status == "pending" else "EXPIRED"),
    )
    if insert.rowcount and status == "expired":
        _trace_delivery(conn, {"source_event_id": plan["source_event_id"], "delivery_id": delivery_id,
                               "status": status, "attempts": 0, "last_code": "EXPIRED", "sent_at": None},
                        step="expired")


def _finish_plans(conn) -> None:
    conn.execute("""UPDATE reminders SET state='completed' WHERE state='active' AND next_fire_at IS NULL
                    AND NOT EXISTS (SELECT 1 FROM reminder_deliveries d WHERE d.reminder_id=reminders.reminder_id
                                    AND d.status IN ('pending','sending'))""")


def _trace_delivery(conn, delivery: dict, *, step: str | None = None) -> None:
    step = step or f"attempt:{delivery['attempts']}"
    write_trace(conn, delivery["source_event_id"], f"schedule:{delivery['delivery_id']}:{step}",
                "delivery", {key: delivery[key] for key in ("delivery_id", "status", "attempts", "last_code", "sent_at")})


def _refresh_schedule(conn, now: datetime) -> None:
    stamp = _timestamp(now)
    closed = conn.execute("""SELECT r.reminder_id FROM reminders r
                             JOIN tasks t ON t.record_id=r.task_id AND t.user_id=r.user_id
                             WHERE r.state='active' AND t.status IN ('done','cancelled','revoked')""").fetchall()
    for row in closed:
        _cancel(conn, row["reminder_id"], "TASK_CLOSED")
    expired = conn.execute("""SELECT d.*,r.source_event_id FROM reminder_deliveries d
                              JOIN reminders r USING (reminder_id)
                              WHERE d.status='pending' AND d.expires_at <= ?""", (stamp,)).fetchall()
    conn.execute("""UPDATE reminder_deliveries SET status='expired', last_code='EXPIRED'
                    WHERE status='pending' AND expires_at <= ?""", (stamp,))
    for row in expired:
        _trace_delivery(conn, {**dict(row), "status": "expired", "last_code": "EXPIRED"}, step="expired")
    stale = conn.execute("""SELECT d.*, r.source_event_id FROM reminder_deliveries d
                            JOIN reminders r USING (reminder_id)
                            WHERE d.status='sending' AND d.lease_until <= ?""", (stamp,)).fetchall()
    for row in stale:
        # 进程中断后无法证明平台没收到，保留未知结果供复核。
        conn.execute("UPDATE reminder_deliveries SET status='failed', last_code='DELIVERY_UNKNOWN', lease_until=NULL "
                     "WHERE delivery_id=?", (row["delivery_id"],))
        _trace_delivery(conn, {**dict(row), "status": "failed", "last_code": "DELIVERY_UNKNOWN"})

    plans = conn.execute("SELECT * FROM reminders WHERE state='active' AND next_fire_at <= ? ORDER BY next_fire_at",
                         (stamp,)).fetchall()
    for row in plans:
        plan = dict(row)
        first = _datetime(plan["next_fire_at"])
        if plan["repeat_rule"] == "daily":
            latest, upcoming = _daily_occurrences(plan, first, now)
            if latest > first:
                _record_occurrence(conn, plan, first, now)
            _record_occurrence(conn, plan, latest, now)
            next_fire_at = _timestamp(upcoming)
        else:
            _record_occurrence(conn, plan, first, now)
            next_fire_at = None
        conn.execute("UPDATE reminders SET next_fire_at=? WHERE reminder_id=?", (next_fire_at, plan["reminder_id"]))
    _finish_plans(conn)


def _delivery_rows(conn, now: str, delivery_id: str | None = None) -> list[dict]:
    params = [now, now]
    exact = ""
    if delivery_id is not None:
        exact = "AND d.delivery_id=?"
        params.append(delivery_id)
    rows = conn.execute(
        f"""SELECT d.*, r.user_id, r.task_id, r.text, r.source_event_id, t.payload_json AS task_payload
            FROM reminder_deliveries d JOIN reminders r USING (reminder_id)
            LEFT JOIN tasks t ON t.record_id=r.task_id AND t.user_id=r.user_id
            WHERE r.state='active' AND d.status='pending' AND d.retry_at <= ? AND d.expires_at > ? {exact}
              AND (r.task_id IS NULL OR t.status NOT IN ('done','cancelled','revoked'))
            ORDER BY d.retry_at,d.due_at,d.rowid""", params,
    )
    available = []
    for row in rows:
        delivery = dict(row)
        payload = read_payload({"payload_json": delivery.pop("task_payload")})
        if payload.get("paused") is not True:
            available.append(delivery)
    return available


class ReminderService:
    def __init__(self, db: Database, clock: Callable[[], datetime]):
        self.db = db
        self.clock = clock

    def confirm(self, action: DataAction, *, text: str, at: str, confirmed: bool, task_id: str | None = None,
                repeat: str = "once", time_zone: str = "Asia/Shanghai", valid_for_seconds: int = 1800,
                replace_reminder_id: str | None = None) -> dict:
        if confirmed is not True:
            raise ValueError("用户确认后才能保存提醒")
        require_text("text", text)
        require_text("at", at)
        validate_task_timestamp("at", at)
        _zone(time_zone)
        if repeat not in ("once", "daily"):
            raise ValueError("repeat 须为 once 或 daily")
        if type(valid_for_seconds) is not int or not 0 < valid_for_seconds <= 86400:
            raise ValueError("提醒有效期须在 1 秒至 24 小时之间")
        at_utc = _timestamp(_datetime(at))

        def apply(conn, event_id):
            if task_id is not None:
                task = get_task(conn, record_id=task_id, user_id=action.user_id)
                if task is None:
                    raise LookupError("找不到提醒关联的事项")
                if task["status"] in TERMINAL_TASKS:
                    raise ValueError("已结束事项不能创建提醒")
            if replace_reminder_id is not None:
                _get_reminder(conn, action.user_id, replace_reminder_id)
                _cancel(conn, replace_reminder_id, "RESCHEDULED")
            reminder_id = str(uuid4())
            conn.execute(
                """INSERT INTO reminders (reminder_id,user_id,source_event_id,task_id,text,timezone,
                                         repeat_rule,scheduled_at,next_fire_at,valid_for_seconds,state)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')""",
                (reminder_id, action.user_id, event_id, task_id, text, time_zone, repeat, at_utc, at_utc,
                 valid_for_seconds),
            )
            return {"reminder": _get_reminder(conn, action.user_id, reminder_id), "replaced": replace_reminder_id}

        return execute_action(self.db, action, "reminder.confirm", apply)

    def cancel(self, action: DataAction, *, reminder_id: str) -> dict:
        def apply(conn, _):
            old = _get_reminder(conn, action.user_id, reminder_id)
            _cancel(conn, reminder_id, "USER_CANCELLED")
            return {"reminder": _get_reminder(conn, action.user_id, reminder_id), "changed": old["state"] == "active"}

        return execute_action(self.db, action, "reminder.cancel", apply)

    def get(self, *, user_id: str, reminder_id: str) -> dict:
        with self.db.session() as conn:
            return _get_reminder(conn, user_id, reminder_id)

    def history(self, *, user_id: str, reminder_id: str) -> list[dict]:
        with self.db.session() as conn:
            _get_reminder(conn, user_id, reminder_id)
            return [dict(row) for row in conn.execute(
                "SELECT * FROM reminder_deliveries WHERE reminder_id=? ORDER BY due_at", (reminder_id,),
            )]

    def scan(self, *, limit: int = 20) -> list[dict]:
        if type(limit) is not int or limit < 1:
            raise ValueError("limit 须为正整数")
        now = self.clock()
        stamp = _timestamp(now)
        with self.db.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _refresh_schedule(conn, now)
            return _delivery_rows(conn, stamp)[:limit]

    def dispatch(self, sender: Callable[[dict], SendResult], *, limit: int = 20) -> list[dict]:
        if not callable(sender):
            raise ValueError("须显式传入①负责的发送适配器")
        results = []
        for due in self.scan(limit=limit):
            claimed = self._claim(due["delivery_id"])
            if claimed is None:
                continue
            try:
                result = sender(dict(claimed))
            except Exception:
                result = SendResult("failed", "DELIVERY_UNKNOWN")
            if not isinstance(result, SendResult) or result.status not in ("sent", "retryable", "failed"):
                result = SendResult("failed", "INVALID_ADAPTER_RESULT")
            results.append(self._finish(claimed, result))
        return results

    def _claim(self, delivery_id: str) -> dict | None:
        now = self.clock()
        with self.db.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = _delivery_rows(conn, _timestamp(now), delivery_id)
            if not current:
                return None
            delivery, = current
            lease_until = _timestamp(now + DELIVERY_LEASE)
            conn.execute("UPDATE reminder_deliveries SET status='sending', attempts=attempts+1, lease_until=? "
                         "WHERE delivery_id=?", (lease_until, delivery_id))
            return {**delivery, "status": "sending", "attempts": delivery["attempts"] + 1, "lease_until": lease_until}

    def _finish(self, leased: dict, result: SendResult) -> dict:
        now = self.clock()
        stamp = _timestamp(now)
        code = result.code if isinstance(result.code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", result.code) else None
        with self.db.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM reminder_deliveries WHERE delivery_id=?", (leased["delivery_id"],)).fetchone()
            if row["status"] != "sending" or row["attempts"] != leased["attempts"]:
                return dict(row)
            retry_at = row["retry_at"]
            sent_at = stamp if result.status == "sent" else None
            status = "sent" if result.status == "sent" else "failed"
            if result.status == "retryable":
                retry = _timestamp(now + timedelta(minutes=2 * row["attempts"]))
                plan = _get_reminder(conn, leased["user_id"], leased["reminder_id"])
                if plan["state"] != "active":
                    status = "cancelled"
                elif row["attempts"] < MAX_ATTEMPTS and retry < row["expires_at"]:
                    status, retry_at = "pending", retry
            conn.execute("""UPDATE reminder_deliveries SET status=?, retry_at=?, last_code=?, sent_at=?, lease_until=NULL
                            WHERE delivery_id=?""", (status, retry_at, code, sent_at, leased["delivery_id"]))
            updated = {**dict(row), "status": status, "retry_at": retry_at, "last_code": code,
                       "sent_at": sent_at, "lease_until": None}
            _trace_delivery(conn, {**updated, "source_event_id": leased["source_event_id"]})
            _finish_plans(conn)
            return updated
