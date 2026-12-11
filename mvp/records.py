from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone

from .task_fields import (
    business_today,
    validate_task_date,
    validate_task_state,
    validate_task_timestamp,
)
from .task_planning import (
    dependencies_of,
    prepare_batch,
    read_payload,
    revise_plan,
    validate_links,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def insert_tasks(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    source_event_id: str,
    records: list[dict],
) -> list[dict]:
    if not records:
        return []
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    conn.execute("SAVEPOINT task_batch")
    try:
        created = _insert_task_rows(conn, user_id=user_id, source_event_id=source_event_id, records=records)
    except Exception:
        # 即使调用者捕获异常并继续事务，失败批次也不能留下部分事项。
        if conn.in_transaction:
            conn.execute("ROLLBACK TO SAVEPOINT task_batch")
            conn.execute("RELEASE SAVEPOINT task_batch")
        raise
    conn.execute("RELEASE SAVEPOINT task_batch")
    return created


def _insert_task_rows(
    conn: sqlite3.Connection, *, user_id: str, source_event_id: str, records: list[dict],
) -> list[dict]:
    created: list[dict] = []
    now = utc_now()
    prepared = prepare_batch(records, now)
    if any(_link_signature(item["payload"]) != (None, []) for item in prepared):
        graph = _user_links(conn, user_id)
        graph.update({item["record_id"]: (item["kind"], item["payload"]) for item in prepared})
        validate_links(graph)
    for item in prepared:
        record_id = item["record_id"]
        payload = item["payload"]
        payload.setdefault("confidence", item.get("confidence"))
        payload.setdefault("evidence", item.get("evidence"))
        conn.execute(
            """
            INSERT INTO tasks
                (record_id, user_id, source_event_id, kind, title, content,
                 status, occurred_on, due_at, payload_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                user_id,
                source_event_id,
                item["kind"],
                item.get("title"),
                item["content"],
                item["status"],
                item.get("occurred_on"),
                item.get("due_at"),
                json.dumps(payload, ensure_ascii=False),
                now,
                now,
            ),
        )
        created.append(
            {
                "record_id": record_id,
                "kind": item["kind"],
                "title": item.get("title"),
                "content": item["content"],
                "status": item["status"],
                "occurred_on": item.get("occurred_on"),
                "due_at": item.get("due_at"),
                "source_event_id": source_event_id,
            }
        )
    return created


def list_tasks(
    conn: sqlite3.Connection, *, user_id: str, date: str | None = None
) -> list[dict]:
    date = date or business_today().isoformat()
    rows = conn.execute(
        """
        SELECT record_id, user_id, source_event_id, kind, title, content,
               status, occurred_on, due_at, payload_json, revoked_at,
               created_at, updated_at
        FROM tasks
        WHERE user_id = ?
          AND COALESCE(occurred_on, date(created_at, '+8 hours')) = ?
        ORDER BY created_at ASC, rowid ASC
        """,
        (user_id, date),
    ).fetchall()
    return [dict(row) for row in rows if read_payload(row).get("assignee") in (None, "", "我", "本人")]


def _link_signature(payload: dict) -> tuple:
    return payload.get("parent_record_id"), dependencies_of(payload)


def _user_links(conn: sqlite3.Connection, user_id: str) -> dict[str, tuple[str, dict]]:
    rows = conn.execute(
        "SELECT record_id, kind, payload_json FROM tasks WHERE user_id = ?", (user_id,)
    )
    return {row["record_id"]: (row["kind"], read_payload(row)) for row in rows}


def task_details(
    conn: sqlite3.Connection, *, user_id: str, record_id: str | None,
    project_id: str | None, day: str | None,
) -> dict:
    if record_id is not None and (project_id is not None or day is not None):
        raise ValueError("record_id 详情不能同时指定项目或日期")
    validate_task_date(day)
    rows = conn.execute(
        """
        SELECT *, COALESCE(occurred_on, date(created_at, '+8 hours')) AS business_day
        FROM tasks WHERE user_id = ? ORDER BY created_at, rowid
        """,
        (user_id,),
    )
    tasks = {row["record_id"]: dict(row) for row in rows}
    selected_id = record_id if record_id is not None else project_id
    if selected_id not in tasks or (project_id is not None and tasks[selected_id]["kind"] != "task"):
        raise LookupError("task not found")
    payloads = {key: read_payload(row) for key, row in tasks.items()}
    selected = {selected_id}
    if project_id is not None:
        children = defaultdict(list)
        for key, payload in payloads.items():
            parent = payload.get("parent_record_id")
            if isinstance(parent, str):
                children[parent].append(key)
        pending = [project_id]
        while pending:
            new_children = set(children[pending.pop()]) - selected
            selected.update(new_children)
            pending.extend(new_children)

    result = {"tasks": []}
    for key, task in tasks.items():
        business_day = task.pop("business_day")
        if key not in selected or (day is not None and business_day != day):
            continue
        payload = payloads[key]
        task["payload"] = payload
        task["blocked_by"] = [
            dependency for dependency in dependencies_of(payload)
            if tasks.get(dependency, {}).get("status") != "done"
        ]
        task["waiting_for_condition"] = bool(
            payload.get("trigger_condition") and payload.get("condition_met") is not True
        )
        result["tasks"].append(task)
    if record_id is not None:
        history = conn.execute(
            """
            SELECT event_id, related_event_id, content, source, created_at, parse_result_json
            FROM raw_events WHERE user_id = ? AND target_record_id = ? AND event_type = 'correction'
            ORDER BY rowid
            """,
            (user_id, record_id),
        )
        result["history"] = []
        for row in history:
            item = dict(row)
            snapshot = json.loads(item.pop("parse_result_json") or "null")
            item["changes"] = (
                {key: snapshot[key] for key in ("before", "after") if key in snapshot}
                if isinstance(snapshot, dict) else None
            )
            result["history"].append(item)
    return result


def get_task(
    conn: sqlite3.Connection, *, record_id: str, user_id: str
) -> dict | None:
    row = conn.execute(
        "SELECT * FROM tasks WHERE record_id = ? AND user_id = ?",
        (record_id, user_id),
    ).fetchone()
    return dict(row) if row else None


def update_task(
    conn: sqlite3.Connection,
    *,
    record_id: str,
    user_id: str,
    changes: dict,
) -> dict:
    current = get_task(conn, record_id=record_id, user_id=user_id)
    if not current:
        raise LookupError("task not found")
    fields = {
        "kind",
        "title",
        "content",
        "status",
        "occurred_on",
        "due_at",
        "revoked_at",
        "payload",
    }
    if not isinstance(changes, dict) or not changes or not changes.keys() <= fields:
        raise ValueError("changes 须包含至少一个可修改的事项字段")

    values = dict(changes)
    title = values.get("title")
    if title is not None and not isinstance(title, str):
        raise ValueError("标题须为字符串或 null")
    if "content" in values:
        content = values["content"]
        if not isinstance(content, str) or not content.strip():
            raise ValueError("事项内容不能为空")
    validate_task_date(values.get("occurred_on"))
    validate_task_timestamp("due_at", values.get("due_at"))
    validate_task_timestamp("revoked_at", values.get("revoked_at"))

    next_status = values.get("status", current["status"])
    next_kind = values.get("kind", current["kind"])
    if "kind" in values or "status" in values:
        validate_task_state(next_kind, next_status)
    if "status" in values or "revoked_at" in values:
        if next_status == "revoked":
            values["revoked_at"] = (
                values.get("revoked_at") or current["revoked_at"] or utc_now()
            )
        elif values.get("revoked_at") is not None:
            raise ValueError("只有已撤销事项可设置撤销时间")
        else:
            values["revoked_at"] = None

    now = utc_now()
    if {"payload", "kind", "status", "due_at"} & values.keys():
        existing = read_payload(current)
        payload, due_at = revise_plan(
            existing, values.pop("payload", {}), kind=next_kind, status=next_status,
            due_at=values.get("due_at", current["due_at"]), due_changed="due_at" in values,
            timestamp=now,
        )
        if due_at != current["due_at"]:
            values["due_at"] = due_at
        if payload != existing:
            values["payload_json"] = json.dumps(payload, ensure_ascii=False)
        if next_kind != current["kind"] or _link_signature(payload) != _link_signature(existing):
            graph = _user_links(conn, user_id)
            graph[record_id] = (next_kind, payload)
            validate_links(graph)

    values["updated_at"] = now
    assignments = ", ".join(f"{key} = ?" for key in values)
    conn.execute(
        f"UPDATE tasks SET {assignments} WHERE record_id = ? AND user_id = ?",
        (*values.values(), record_id, user_id),
    )
    return get_task(conn, record_id=record_id, user_id=user_id) or current


def get_event(
    conn: sqlite3.Connection, *, event_id: str, user_id: str | None = None
) -> dict | None:
    sql = "SELECT * FROM raw_events WHERE event_id = ?"
    args: list[str] = [event_id]
    if user_id is not None:
        sql += " AND user_id = ?"
        args.append(user_id)
    row = conn.execute(sql, args).fetchone()
    if not row:
        return None
    event = dict(row)
    tasks = conn.execute(
        """
        SELECT record_id, user_id, source_event_id, kind, title, content,
               status, occurred_on, due_at, payload_json, revoked_at,
               created_at, updated_at
        FROM tasks WHERE source_event_id = ? AND user_id = ? ORDER BY created_at ASC
        """,
        (event_id, event["user_id"]),
    ).fetchall()
    event["tasks"] = [dict(task) for task in tasks]
    return event

