from __future__ import annotations

import json
import re
from collections import defaultdict, deque
from datetime import datetime
from uuid import uuid4

from .task_fields import validate_task_date, validate_task_timestamp


TEXT_FIELDS = {"parent_record_id", "assignee", "follow_up_by", "source_person", "trigger_condition"}
TIME_FIELDS = {"next_action_at", "planned_start_at", "planned_end_at"}
FLAG_FIELDS = {"condition_met", "deadline_pending", "paused"}
PLAN_FIELDS = TEXT_FIELDS | TIME_FIELDS | FLAG_FIELDS | {
    "depends_on_record_ids", "due_on", "quadrant", "category",
}


def read_payload(row: dict) -> dict:
    try:
        payload = json.loads(row["payload_json"])
    except (ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _time_value(value: str) -> datetime:
    # 兼容 Python 3.10，并保留原字段中调用方提供的精度。
    value = re.sub(r"\.(\d+)", lambda match: "." + match[1][:6].ljust(6, "0"), value)
    return datetime.fromisoformat(value.upper().replace("Z", "+00:00"))


def _validate_metadata(patch: dict) -> None:
    for field in TEXT_FIELDS & patch.keys():
        value = patch[field]
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{field} 须为非空字符串或 null")
    for field in TIME_FIELDS & patch.keys():
        validate_task_timestamp(field, patch[field])
    for field in FLAG_FIELDS & patch.keys():
        if patch[field] is not None and type(patch[field]) is not bool:
            raise ValueError(f"{field} 须为布尔值或 null")
    validate_task_date(patch.get("due_on"))
    quadrant = patch.get("quadrant")
    if quadrant is not None and (type(quadrant) is not int or quadrant not in range(1, 5)):
        raise ValueError("quadrant 须为 1 至 4")
    if patch.get("category") not in (None, "work", "life"):
        raise ValueError("category 须为 work 或 life")
    dependencies = patch.get("depends_on_record_ids")
    if dependencies is not None and (
        not isinstance(dependencies, list)
        or any(not isinstance(item, str) or not item.strip() for item in dependencies)
    ):
        raise ValueError("depends_on_record_ids 须为事项编号数组")


def revise_plan(
    existing: dict, patch: dict, *, kind: str, status: str,
    due_at: str | None, due_changed: bool, timestamp: str,
) -> tuple[dict, str | None]:
    if not isinstance(patch, dict) or not patch.keys() <= PLAN_FIELDS:
        raise ValueError("payload 包含无法修改的事项属性")
    _validate_metadata(patch)
    ordinary_fields = PLAN_FIELDS - {"parent_record_id"}
    if kind != "task" and any(patch[field] is not None for field in ordinary_fields & patch.keys()):
        raise ValueError("计划属性仅用于普通任务")

    payload = dict(existing)
    if kind != "task":
        for field in ordinary_fields | {"closed_at"}:
            payload.pop(field, None)
    for field, value in patch.items():
        if value is None:
            payload.pop(field, None)
        else:
            payload[field] = value
    if payload.get("assignee") in ("我", "本人"):
        payload.pop("assignee")
    if "depends_on_record_ids" in patch and payload.get("depends_on_record_ids") is not None:
        payload["depends_on_record_ids"] = list(dict.fromkeys(payload["depends_on_record_ids"]))

    condition = payload.get("trigger_condition")
    condition_changed = condition != existing.get("trigger_condition")
    if condition_changed and "condition_met" not in patch:
        payload.pop("condition_met", None)
    if payload.get("condition_met") and not condition:
        raise ValueError("没有触发条件可确认")

    date_only = patch.get("due_on") is not None
    timed = due_changed and due_at is not None
    if date_only and timed or patch.get("deadline_pending") is True and (date_only or timed):
        raise ValueError("截止日期、确切时刻或期限待定只能选一项")
    if patch.get("deadline_pending") is True:
        payload.pop("due_on", None)
        due_at = None
    elif date_only or timed:
        payload.pop("deadline_pending", None)
        if timed:
            payload.pop("due_on", None)
        else:
            due_at = None

    start = payload.get("planned_start_at")
    end = payload.get("planned_end_at")
    if ({"planned_start_at", "planned_end_at"} & patch.keys()) and end and (
        not start or _time_value(end) <= _time_value(start)
    ):
        raise ValueError("计划结束时间须晚于开始时间")

    if kind == "task" and status in {"done", "cancelled"}:
        payload.setdefault("closed_at", timestamp)
    else:
        payload.pop("closed_at", None)
    return payload, due_at


def prepare_batch(records: list[dict], timestamp: str) -> list[dict]:
    prepared = [dict(record, record_id=str(uuid4())) for record in records]
    aliases: dict[str, str] = {}
    for record in prepared:
        ref = record.get("payload", {}).get("item_ref")
        if ref is None:
            continue
        if not isinstance(ref, str) or not ref.strip() or ref in aliases:
            raise ValueError("同一次输入中的 item_ref 必须唯一且非空")
        aliases[ref] = record["record_id"]

    def resolve(ref: object) -> str:
        if not isinstance(ref, str) or ref not in aliases:
            raise ValueError("本次输入中没有对应的事项引用")
        return aliases[ref]

    for record in prepared:
        payload = dict(record.get("payload", {}))
        payload.pop("item_ref", None)
        if "parent_ref" in payload:
            if "parent_record_id" in payload:
                raise ValueError("上级事项不能同时使用两种引用")
            payload["parent_record_id"] = resolve(payload.pop("parent_ref"))
        if "depends_on_refs" in payload:
            if "depends_on_record_ids" in payload:
                raise ValueError("依赖不能同时使用两种引用")
            refs = payload.pop("depends_on_refs")
            if not isinstance(refs, list):
                raise ValueError("depends_on_refs 须为事项引用数组")
            payload["depends_on_record_ids"] = [resolve(ref) for ref in refs]
        if payload.get("condition_met") is True or "closed_at" in payload:
            raise ValueError("录入不能直接确认条件或设置关闭时间")
        plan = {field: payload.pop(field) for field in PLAN_FIELDS & payload.keys()}
        record["payload"], record["due_at"] = revise_plan(
            payload, plan, kind=record["kind"], status=record["status"], due_at=record.get("due_at"),
            due_changed="due_at" in record, timestamp=timestamp,
        )
    return prepared


def dependencies_of(payload: dict) -> list[str]:
    values = payload.get("depends_on_record_ids")
    if isinstance(values, list):
        return [value for value in values if isinstance(value, str) and value]
    return []


def validate_links(rows: dict[str, tuple[str, dict]]) -> None:
    def parent_of(payload: dict) -> list[str]:
        parent = payload.get("parent_record_id")
        return [parent] if isinstance(parent, str) and parent else []

    for targets in (parent_of, dependencies_of):
        counts = {}
        dependents = defaultdict(list)
        for record_id, (_, payload) in rows.items():
            links = set(targets(payload))
            counts[record_id] = len(links)
            for link in links:
                if link not in rows or rows[link][0] != "task":
                    raise ValueError("上级和依赖必须指向当前用户的普通任务")
                dependents[link].append(record_id)
        pending = deque(record_id for record_id, count in counts.items() if count == 0)
        visited = 0
        while pending:
            visited += 1
            for dependent in dependents[pending.popleft()]:
                counts[dependent] -= 1
                if counts[dependent] == 0:
                    pending.append(dependent)
        if visited != len(rows):
            raise ValueError("事项的上级关系或前置依赖不能成环")
