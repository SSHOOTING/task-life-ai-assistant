"""队员③内部事务工具。公共事件、追踪和迁移沿用②实现。"""
from __future__ import annotations

import hashlib
import json
from uuid import uuid4

from .channel import utc_now
from .data_migrations import migrate
from .data_trace import trace_input, write_trace
from .task_fields import require_text, validate_task_date


class ConflictError(ValueError):
    """旧版本、过期来源或同一个请求号携带了不同参数。"""


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def strict_loads(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"JSON 重复字段：{key}")
            result[key] = value
        return result

    def constant(value):
        raise ValueError(f"JSON 不允许 {value}")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


def positive(name, value, *, zero=False):
    if type(value) is not int or value < (0 if zero else 1):
        raise ValueError(f"{name} 须为{'非负' if zero else '正'}整数")


def day_value(value, *, nullable=False):
    if value is None and not nullable:
        raise ValueError("日期不能为空")
    validate_task_date(value)


def boolean(name, value):
    if type(value) is not bool:
        raise ValueError(f"{name} 须为布尔值")


def version_matches(row, expected):
    positive("expected_version", expected)
    if row["version"] != expected:
        raise ConflictError("版本冲突，请重新读取")


def source(conn, user_id, event_id, *, expected=None, review=False, allow_purged=False):
    require_text("user_id", user_id)
    require_text("source_event_id", event_id)
    row = conn.execute(
        """SELECT e.*,coalesce(s.version,1) AS version,coalesce(s.excluded,0) AS excluded,
                  s.purged_at FROM raw_events e LEFT JOIN r3_sources s ON s.event_id=e.event_id
           WHERE e.user_id=? AND e.event_id=?""", (user_id, event_id)).fetchone()
    if row is None:
        raise LookupError("找不到来源")
    row = dict(row)
    if row["purged_at"] and not allow_purged:
        raise ConflictError("该来源已从③模块清除")
    if expected is not None:
        version_matches(row, expected)
    if review and row["excluded"]:
        raise ConflictError("来源已排除回顾")
    return row


def task(conn, user_id, record_id):
    require_text("task_id", record_id)
    row = conn.execute("SELECT * FROM tasks WHERE user_id=? AND record_id=?",
                       (user_id, record_id)).fetchone()
    if row is None:
        raise LookupError("找不到任务")
    return dict(row)


class Store:
    def __init__(self, db):
        self.db = db
        migrate(db)

    def command(self, *, user_id, request_id, source_event_id, operation, params, apply):
        require_text("request_id", request_id)
        digest = hashlib.sha256(dumps([operation, source_event_id, params]).encode()).hexdigest()
        with self.db.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            event = source(conn, user_id, source_event_id)
            previous = conn.execute("SELECT * FROM r3_commands WHERE user_id=? AND request_id=?",
                                    (user_id, request_id)).fetchone()
            if previous:
                if previous["fingerprint"] != digest:
                    raise ConflictError("同一 request_id 已用于不同参数")
                return {**json.loads(previous["result_json"]), "duplicate": True}
            result = {**apply(conn), "event_id": source_event_id}
            evidence = result.pop("_evidence", None)
            evidence_sources = result.pop("_source_event_ids", [])
            conn.execute("INSERT INTO r3_commands VALUES (?,?,?,?,?,?)",
                         (user_id, request_id, source_event_id, digest, dumps(result), utc_now()))
            trace_input(conn, event)
            write_trace(conn, source_event_id, f"r3:{request_id}", "persist",
                        {"operation": operation, "result": result, "saved": evidence})
            trace_id = conn.execute("SELECT trace_entry_id FROM trace_entries WHERE event_id=? AND step_key=?",
                                    (source_event_id, f"r3:{request_id}")).fetchone()[0]
            for event_id in set(evidence_sources) | {source_event_id}:
                source(conn, user_id, event_id, allow_purged=True)
                conn.execute("INSERT INTO r3_trace_sources VALUES (?,?)", (trace_id, event_id))
            return {**result, "duplicate": False}

    @staticmethod
    def identifier():
        return str(uuid4())
