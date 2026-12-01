from __future__ import annotations

import json
from uuid import UUID, uuid5

from .data_trace import write_trace
from .records import get_event, get_task, insert_tasks
from .task_fields import business_today, require_text


def _task_targets(conn, user_id: str, title: str) -> list[dict]:
    rows = conn.execute(
        """SELECT record_id,title,status FROM tasks WHERE user_id=? AND kind='task'
           AND status NOT IN ('cancelled','revoked') ORDER BY rowid""", (user_id,),
    )
    match = title.strip().casefold()
    return [dict(row) for row in rows if (row["title"] or "").strip().casefold() == match]


def save_parsed_items(conn, event: dict, parsed: dict) -> tuple[dict, list[dict]]:
    user_id, event_id = event["user_id"], event["event_id"]
    records, pending, duplicates = [], [], []
    checkins: set[tuple[str, str]] = set()
    for candidate in parsed["records"]:
        payload = dict(candidate.get("payload", {}))
        candidate = {**candidate, "payload": payload}
        title = candidate.get("title")
        parent_id = payload.get("parent_record_id")
        if parent_id is not None and (not isinstance(parent_id, str) or parent_id not in event["content"]):
            payload.pop("parent_record_id", None)
        dependencies = payload.get("depends_on_record_ids", [])
        if not isinstance(dependencies, list) or any(
            not isinstance(record_id, str) or record_id not in event["content"] for record_id in dependencies
        ):
            raise ValueError("依赖已有事项时须提供明确编号")
        if candidate["kind"] == "task_progress" and title and not (payload.get("parent_ref") or payload.get("parent_record_id")):
            targets = _task_targets(conn, user_id, title)
            if len(targets) != 1:
                pending.append({"kind": "link_progress", "record": candidate, "targets": targets})
                continue
            payload["parent_record_id"] = targets[0]["record_id"]

        # 模型只能提供明确习惯名。数据库编号由 C 重新查找。
        payload.pop("habit_id", None)
        habit_name = payload.pop("habit_name", None)
        evidence = candidate["evidence"]
        amount = payload.get("amount")
        if not isinstance(amount, str) or not amount.strip() or amount not in evidence:
            payload.pop("amount", None)
        if type(payload.get("partial")) is not bool:
            payload.pop("partial", None)
        if (candidate["kind"] == "daily_task" and candidate["status"] == "done"
                and isinstance(habit_name, str) and habit_name.strip() and habit_name in evidence
                and ("打卡" in evidence or "习惯" in evidence)):
            habit = conn.execute("SELECT habit_id,name,state FROM habits WHERE user_id=? AND name_key=?",
                                 (user_id, habit_name.strip().casefold())).fetchone()
            day = candidate.get("occurred_on")
            if not habit or habit["state"] != "active" or not day or day > business_today().isoformat():
                pending.append({"kind": "confirm_habit_checkin", "record": candidate,
                                "targets": [dict(habit)] if habit else []})
                continue
            key = (habit["habit_id"], day)
            previous = conn.execute("SELECT record_id FROM habit_checkins WHERE habit_id=? AND occurred_on=?", key).fetchone()
            if key in checkins or previous:
                if previous:
                    duplicates.append(previous["record_id"])
                continue
            checkins.add(key)
            payload["habit_id"] = habit["habit_id"]
        records.append(candidate)

    created = insert_tasks(conn, user_id=user_id, source_event_id=event_id, records=records)
    for record, source in zip(created, records):
        if habit_id := source["payload"].get("habit_id"):
            conn.execute("INSERT INTO habit_checkins VALUES (?, ?, ?)",
                         (habit_id, record["occurred_on"], record["record_id"]))
    diary = []
    seen = set()
    for piece in parsed["diary_fragments"]:
        key = (piece["content"], piece.get("occurred_on"))
        if key in seen:
            continue
        seen.add(key)
        diary.append({**piece, "source_event_id": event_id,
                      "fragment_id": str(uuid5(UUID(event_id), json.dumps(key, ensure_ascii=False)))})
    return {
        **parsed, "records": records, "diary_fragments": diary, "pending_actions": pending,
        "duplicate_checkin_ids": list(dict.fromkeys(duplicates)),
    }, created


def confirm_progress(conn, *, user_id: str, event_id: str, candidate_index: int,
                     target_record_id: str, confirmation_event_id: str) -> dict:
    require_text("target_record_id", target_record_id)
    if type(candidate_index) is not int or candidate_index < 0:
        raise ValueError("候选编号无效")
    event = get_event(conn, user_id=user_id, event_id=event_id)
    if event is None:
        raise LookupError("找不到待确认原话")
    key = f"resolved-progress:{candidate_index}"
    previous = conn.execute("SELECT data_json FROM trace_entries WHERE event_id=? AND step_key=?",
                            (event_id, key)).fetchone()
    if previous:
        saved = json.loads(previous["data_json"])
        if saved["target_record_id"] != target_record_id:
            raise ValueError("该进展已关联其他事项，可通过纠正更新")
        return {"task": get_task(conn, record_id=saved["record_id"], user_id=user_id), "created": False}

    parsed = json.loads(event["parse_result_json"] or "{}")
    pending = parsed.get("pending_actions", [])
    if candidate_index >= len(pending) or pending[candidate_index]["kind"] != "link_progress":
        raise ValueError("没有对应的待确认进展")
    candidate = pending[candidate_index]
    choices = {row["record_id"] for row in candidate["targets"]}
    task = get_task(conn, record_id=target_record_id, user_id=user_id)
    if task is None or task["kind"] != "task" or task["status"] in ("cancelled", "revoked"):
        raise LookupError("找不到可关联事项")
    if choices and target_record_id not in choices:
        raise ValueError("请从本次返回的候选中选择")
    record = {**candidate["record"], "payload": {**candidate["record"]["payload"],
                                                   "parent_record_id": target_record_id}}
    saved, = insert_tasks(conn, user_id=user_id, source_event_id=event_id, records=[record])
    write_trace(conn, event_id, key, "persist", {
        "record_id": saved["record_id"], "target_record_id": target_record_id,
        "confirmation_event_id": confirmation_event_id,
    })
    return {"task": saved, "created": True}
