from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Protocol

from .llm_client import OpenCodeGoClient, build_client_or_none
from .task_fields import (
    business_today,
    validate_task_date,
    validate_task_state,
    validate_task_timestamp,
)


class Parser(Protocol):
    def parse(self, content: str, session_id: str | None = None) -> dict:
        ...


class MockParser:
    """Deterministic local equivalent of the C parser output contract."""

    def __init__(self, *, expanded: bool = False):
        self.expanded = expanded

    def parse(self, content: str, session_id: str | None = None) -> dict:
        if not self.expanded:
            return self._parse_tasks(content)

        records, diary = [], []
        clarification = None
        for part in re.split(r"[；;\n]", content):
            part = part.strip()
            if not part:
                continue
            note = re.fullmatch(r"(?:日记|随手记)[：:]\s*(.+)", part)
            if note:
                diary.append({"content": note[1], "occurred_on": None})
                continue
            targeted = re.fullmatch(r"(昨天|前天|今天)?(进展|打卡)【([^】]+)】[：:]\s*(.+)", part)
            if targeted:
                day, action, title, details = targeted.groups()
                offset = {"今天": 0, "昨天": -1, "前天": -2}
                checkin = action == "打卡"
                records.append({"kind": "daily_task" if checkin else "task_progress",
                                "title": title, "content": details,
                                "status": "done" if checkin else "active",
                                "occurred_on": (business_today() + timedelta(days=offset[day])).isoformat() if day else None,
                                "confidence": 1.0, "evidence": part,
                                "payload": {"habit_name": title, "amount": details} if checkin else {}})
                continue
            result = self._parse_tasks(part)
            records.extend(result["records"])
            clarification = clarification or result["clarification"]
            feeling = "跟朋友聊完没那么焦虑了"
            if feeling in part:
                diary.append({"content": feeling, "occurred_on": None})
        if not records and not diary and not clarification:
            clarification = "需要确认要记录的内容。"
        if diary and not records:
            clarification = None
        return {"records": records, "clarification": clarification, "diary_fragments": diary}

    def _parse_tasks(self, content: str) -> dict:
        today = business_today()
        offset = {"前天": -2, "昨天": -1, "今天": 0}
        explicit = re.fullmatch(
            r"(?:新增)?(?:待办|任务)[：:]\s*(?P<task>\S[^\n]*)"
            r"|(?:补记)?(?:(?P<day>昨天|今天|前天)的?)?进展[：:]\s*(?P<progress>\S[^\n]*)",
            content.strip(),
        )
        if explicit:
            task = explicit.group("task")
            details = (task or explicit.group("progress")).strip()
            day = explicit.group("day")
            occurred_on = (today + timedelta(days=offset[day])).isoformat() if day else None
            record = {
                "kind": "task" if task else "task_progress",
                "title": task,
                "content": details,
                "status": "pending" if task else "active",
                "occurred_on": occurred_on,
                "due_at": None,
                "confidence": 1.0,
                "evidence": explicit[0],
                "payload": {},
            }
            return {"records": [record], "clarification": None}

        records: list[dict] = []
        for clause in re.split(r"[，,。；;！!？?\n]", content):
            clause = clause.strip()
            demo = re.fullmatch(
                r"(前天|昨天|今天)?\s*(背完单词了?|论文开头(?:也|已经|已)?改(?:完|好)?了)",
                clause,
            )
            if not demo:
                continue
            day, fact = demo.groups()
            daily = fact.startswith("背完单词")
            records.append({
                "kind": "daily_task" if daily else "task_progress",
                "title": "背单词" if daily else "毕业论文",
                "content": clause if daily else "论文开头已经修改",
                "status": "done" if daily else "active",
                "occurred_on": (today + timedelta(days=offset.get(day, 0))).isoformat(),
                "due_at": None,
                "confidence": 0.98 if daily else 0.94,
                "evidence": clause,
                "payload": {},
            })
        clarification = None
        if not records:
            clarification = "我没判断出这句要记成任务还是进展，你是想记录哪一件？"
        return {"records": records, "clarification": clarification}


class OpenCodeGoParser:
    def __init__(self, client: OpenCodeGoClient | None = None, *, expanded: bool = False):
        self.client = client or build_client_or_none()
        if self.client is None:
            raise RuntimeError("OpenCode Go parser requires OPENCODE_API_KEY")
        self.version = f"{self.client.primary_model}:spec-v1.0"
        self.expanded = expanded

    def parse(self, content: str, session_id: str | None = None) -> dict:
        today = business_today().isoformat()
        prompt = f"""
# 模块身份
你是 MVP 的 C 解析与数据服务中的 LLM 解析器。你只负责把用户原话解析成
records 和 clarification。你不负责生成固定回执，不负责生成教练建议，
不修改数据库，不创建或修改任务状态。

# 其他模块边界
- A：渠道适配与前端，只收集输入和展示结果。
- B：请求编排与教练，负责回执、重复处理、失败降级和教练建议。
- C：你和数据服务，负责解析、校验、落库和查询。

# 输入
当前用户原话：
{content}

当前日期：{today}（Asia/Shanghai）。

# 输出协议
只能输出一个 JSON 对象，顶层必须且只能有：
{{
  "records": [],
  "clarification": null
}}

records 中每条只能包含以下字段：
- kind: task | task_progress | daily_task
- title: 可空字符串
- content: 必填，保留动作或事实；不要在这里写系统解释
- status: 按 kind 严格取值
  - task: pending | in_progress | done | cancelled | revoked
  - daily_task: pending | done | cancelled | revoked
  - task_progress: active | revoked
- occurred_on: YYYY-MM-DD 或 null
- due_at: RFC3339 或 null
- confidence: 0 到 1 之间的数字
- evidence: 原文中的连续片段
- payload: 对象，可放扩展字段

# 业务规则
1. 完成一次习惯动作生成 daily_task，状态必须是 done。
2. 对已有任务的局部进展生成 task_progress，状态必须是 active；不得把整项任务标完成。
3. 生活感受、情绪、生活片段不生成 tasks；它们保留在 raw_events.content 原话中。
4. 没有证据的日期、时间、对象、状态必须留空或要求 clarification，不得猜测。
5. 一句话可以生成多条 records。
6. 如果无法判断是否要形成记录，records 为空并给出 clarification。
7. 只输出合法 JSON，不要 Markdown、代码围栏、解释或前后缀。
8. 明确补记昨天等相对日期时，以当前日期为基准计算 occurred_on。截止时间只明确到日期时，用 payload.due_on（YYYY-MM-DD），due_at 留空。
9. 对同一输入中的项目、步骤或进展，仅在原话明确说明关系时建立关联。用 payload.item_ref 为新条目指定本次输入内的临时编号；子事项或进展用 parent_ref，依赖用 depends_on_refs（临时编号数组）。可以先引用后定义。不要生成已有事项的编号，也不要把对旧事项的交接、撤销、返工或改期解析成新任务。需要确认时用 clarification。
10. 本人执行的事项省略 assignee；明确是他人交付并影响用户行动时，在 payload.assignee 保留执行人，用 follow_up_by 单独保留明确的跟进人，用 source_person 保留提出人。原话给出条件时用 trigger_condition，录入不代替用户确认条件。明确暂缓用 paused；新期限未定用 deadline_pending；已确认的下次处理时刻、计划起止时刻分别用 next_action_at、planned_start_at、planned_end_at（RFC3339）。不要推断用户未给出的角色、条件或时间。

# 示例
输入：今天背完单词了，论文开头也改了，跟朋友聊完没那么焦虑了。
输出：
{{
  "records": [
    {{
      "kind": "daily_task",
      "title": "背单词",
      "content": "今天背完单词了",
      "status": "done",
      "occurred_on": "{today}",
      "due_at": null,
      "confidence": 0.98,
      "evidence": "今天背完单词了",
      "payload": {{}}
    }},
    {{
      "kind": "task_progress",
      "title": "毕业论文",
      "content": "论文开头已经修改",
      "status": "active",
      "occurred_on": "{today}",
      "due_at": null,
      "confidence": 0.94,
      "evidence": "论文开头也改了",
      "payload": {{}}
    }}
  ],
  "clarification": null
}}
""".strip()
        if self.expanded:
            prompt += """

# 本次启用事项扩展解析
- 顶层再允许 diary_fragments 数组，每条只含 content（原话连续片段）与 occurred_on（日期未知用 null）。
- 生活感受和生活经历放到 diary_fragments，保留原话。不生成情绪标签、日记摘要、任务或虚构关联。
- 进展的 title 只给原话中的明确事项名称，目标范围无法确定时留下 clarification。禁止推测已有事项 ID。
- 打卡使用 daily_task。仅在用户明确指定长期习惯时填写 payload.habit_name，并提供包含该习惯名的 evidence。原话明确说出实际量时填写 payload.amount。
- 事项、打卡与日记片段可以同源。只输出真实片段，提醒、旧事项修改和习惯定义由后续明确确认调用执行。
"""
        failures: list[str] = []
        for model in self.client.models:
            try:
                response = self.client.complete(
                    [
                        {
                            "role": "system",
                            "content": "你只输出符合协议的 JSON 对象。",
                        },
                        {"role": "user", "content": prompt},
                    ],
                    model=model,
                    session_id=session_id,
                    temperature=0,
                    max_tokens=4000,
                    reasoning_effort="none" if model == "hy4-flash-free" else None,
                )
                text = response["content"]
                match = re.search(r"\{[\s\S]*\}", text)
                if not match:
                    raise RuntimeError(
                        f"model={model} did not return a JSON object "
                        f"(finish_reason={response['finish_reason']}, "
                        f"content={text[:300]!r})"
                    )
                result = json.loads(match.group(0))
                return validate_parse_result(result, expanded=self.expanded,
                                             source_content=content if self.expanded else None)
            except Exception as exc:
                failures.append(str(exc))
        raise RuntimeError("OpenCode Go parse failed: " + " | ".join(failures))


def validate_parse_result(result: dict, *, expanded: bool = False, source_content: str | None = None) -> dict:
    if not isinstance(result, dict):
        raise ValueError("parse result must be an object")
    required = {"records", "clarification"}
    allowed = required | {"diary_fragments"} if expanded else required
    if not required <= set(result) <= allowed:
        raise ValueError("parse result contains unsupported fields")
    records = result["records"]
    clarification = result["clarification"]
    if not isinstance(records, list):
        raise ValueError("records must be a list")
    if clarification is not None and not isinstance(clarification, str):
        raise ValueError("clarification must be null or a string")
    diary = result.get("diary_fragments", [])
    if not isinstance(diary, list):
        raise ValueError("diary_fragments 必须为数组")
    for piece in diary:
        if not isinstance(piece, dict) or not piece.keys() <= {"content", "occurred_on"}:
            raise ValueError("日记片段字段无效")
        snippet = piece.get("content")
        if not isinstance(snippet, str) or not snippet.strip() or (source_content is not None and snippet not in source_content):
            raise ValueError("日记片段须来自用户原话")
        validate_task_date(piece.get("occurred_on"))
    if not records and not diary and (clarification is None or not clarification.strip()):
        raise ValueError("解析结果没有事项或澄清内容")
    allowed_record_keys = {
        "kind",
        "title",
        "content",
        "status",
        "occurred_on",
        "due_at",
        "confidence",
        "evidence",
        "payload",
    }
    for item in records:
        if not isinstance(item, dict):
            raise ValueError("each record must be an object")
        if not set(item).issubset(allowed_record_keys):
            raise ValueError("record contains unsupported fields")
        kind = item.get("kind")
        status = item.get("status")
        validate_task_state(kind, status)
        content = item.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("record content is required")
        evidence = item.get("evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError("record evidence is required")
        if source_content is not None and evidence not in source_content:
            raise ValueError("事项证据须来自用户原话")
        if item.get("title") is not None and not isinstance(item["title"], str):
            raise ValueError("title must be a string or null")
        confidence = item.get("confidence")
        if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
            raise ValueError("confidence must be a number between 0 and 1")
        validate_task_date(item.get("occurred_on"))
        validate_task_timestamp("due_at", item.get("due_at"))
        if not isinstance(item.get("payload", {}), dict):
            raise ValueError("payload must be an object")
    parsed = {"records": records, "clarification": clarification}
    if expanded:
        parsed["diary_fragments"] = diary
    return parsed


def build_parser(*, expanded: bool = False) -> Parser:
    client = build_client_or_none()
    if client is None:
        return MockParser(expanded=expanded)
    return OpenCodeGoParser(client, expanded=expanded)

