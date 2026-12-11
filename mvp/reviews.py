from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from .channel import utc_now
from .diary import DiaryService
from .role_three_common import ConflictError, Store, day_value, positive, source, task
from .task_fields import BUSINESS_TIMEZONE, require_text, validate_task_timestamp


class ReviewService(Store):
    def __init__(self, db, facts, *, completion_reader=None):
        super().__init__(db)
        self.facts = facts
        self.completion_reader = completion_reader

    def day(self, *, user_id, day):
        return self._read(user_id, day, weekly=False)

    def week(self, *, user_id, day):
        return self._read(user_id, day, weekly=True)

    def _read(self, user_id, day, *, weekly):
        require_text("user_id", user_id)
        day_value(day)
        first = date.fromisoformat(day)
        if weekly:
            first -= timedelta(days=first.weekday())
        last = first + timedelta(days=6 if weekly else 0)
        first, last = first.isoformat(), last.isoformat()
        with self.db.session() as conn:
            # ②当前接口另开读取连接；短事务排除并发写入，保证它与③取数属于同一稳定视图。
            # facts 必须是本地只读接口，不能在其中写库或调用模型/网络。
            conn.execute("BEGIN IMMEDIATE")
            facts = (self.facts.facts_week if weekly else self.facts.facts_day)(user_id=user_id, day=day)
            if facts.get("from_day") != first or facts.get("to_day") != last:
                raise ValueError("事实查询区间不匹配")
            tasks, checkins, seen_checkins = [], [], set()
            for item in facts["tasks"]:
                current = task(conn, user_id, item["record_id"])
                if self._visible(conn, user_id, current["source_event_id"]) and current["status"] not in ("revoked", "cancelled"):
                    payload = json.loads(current["payload_json"])
                    tasks.append({**item, "parent_record_id": payload.get("parent_record_id"),
                                  "task_level": "step" if payload.get("parent_record_id") else "root",
                                  "hierarchy_scope": "current", "completed_on": None})
            for item in facts["checkins"]:
                current = task(conn, user_id, item["record_id"])
                actual_day = current["occurred_on"]
                if current["kind"] != "daily_task" or current["status"] != "done" or not actual_day or not first <= actual_day <= last:
                    continue
                if not self._visible(conn, user_id, current["source_event_id"]):
                    continue
                key = ("habit", item["habit_id"], actual_day) if item.get("habit_id") else ("record", item["record_id"])
                if key not in seen_checkins:
                    seen_checkins.add(key)
                    checkins.append({**item, "occurred_on": actual_day, "completed_on": None})
            diary = DiaryService.rows(conn, user_id, first, last)
            unknown_diary = len(DiaryService.rows(conn, user_id, None, None))
            # 完成日期与完成时层级尚待②提供。绝不将 closed_at 当作实际完成日。
            quality = [{"code": "COMPLETION_FACTS_UNAVAILABLE", "message": "②尚未提供可靠的实际完成日期和完成时任务层级，完成数量未知"}]
            completed, steps, unplaced, daily = None, None, None, None
            if self.completion_reader is not None:
                snapshot = self.completion_reader(conn=conn, user_id=user_id, from_day=first, to_day=last)
                completed, steps, unplaced = self._completions(conn, user_id, first, last, snapshot)
                daily = {(date.fromisoformat(first) + timedelta(days=i)).isoformat(): 0
                         for i in range((date.fromisoformat(last) - date.fromisoformat(first)).days + 1)}
                for item in completed:
                    daily[item["completed_on"]] += 1
                quality = ([{"code": "UNPLACED_COMPLETIONS", "message": "存在日期、层级或归属未知的历史完成；完成数只包含可靠事实"}]
                           if unplaced else [])
            return {"from_day": first, "to_day": last, "time_zone": "Asia/Shanghai", "generated_at": utc_now(),
                    "tasks": tasks, "progress": [t for t in tasks if t["kind"] == "task_progress"],
                    "checkins": checkins, "diary": diary, "completed_tasks": completed, "completed_steps": steps,
                    "summary": {"task_record_count": sum(t["kind"] == "task" for t in tasks),
                                "progress_count": sum(t["kind"] == "task_progress" for t in tasks),
                                "completed_task_count": None if completed is None else len(completed),
                                "completed_step_count": None if steps is None else len(steps),
                                "checkin_count": len(checkins), "partial_checkin_count": sum(bool(c.get("partial")) for c in checkins),
                                "diary_count": len(diary)},
                    "unplaced_diary_count": unknown_diary, "unplaced_scope": "all_user_history",
                    "unplaced_completions": unplaced, "daily_completed_task_counts": daily,
                    "quality": quality, "statistics_complete": not quality,
                    "count_basis": "当前有效记录；任务记录数不是完成数，不计算无计划基数的完成率"}

    @staticmethod
    def _visible(conn, user_id, event_id):
        try:
            source(conn, user_id, event_id, review=True)
            return True
        except ConflictError:
            return False

    @staticmethod
    def _completions(conn, user_id, first, last, snapshot):
        """③内部适配入口；只接受评审稿的显式 v2 完成事实，不升级旧数组的含义。"""
        if not isinstance(snapshot, dict) or snapshot.get("contract_version") != "2":
            raise ValueError("完成事实必须显式标明 contract_version=2")
        if (snapshot.get("from_day"), snapshot.get("to_day"), snapshot.get("time_zone")) != (first, last, "Asia/Shanghai"):
            raise ValueError("完成事实日期区间或时区不匹配")
        if snapshot.get("unplaced_scope") != "all_user_history":
            raise ValueError("未归档完成事实须声明全部历史范围")
        for field in ("completed_tasks", "completed_steps", "unplaced_completions"):
            if not isinstance(snapshot.get(field), list):
                raise ValueError(f"{field} 须为数组")
        completed, steps, seen_facts = {}, {}, {}
        for group, level, target in (("completed_tasks", "root", completed), ("completed_steps", "step", steps)):
            for item in snapshot[group]:
                if not isinstance(item, dict):
                    raise ValueError("完成事实须为对象")
                for field in ("completion_id", "record_id", "source_event_id", "completion_event_id"):
                    require_text(field, item.get(field))
                positive("completion_version", item.get("completion_version"))
                record = task(conn, user_id, item["record_id"])
                if record["kind"] != "task" or item["source_event_id"] != record["source_event_id"]:
                    raise ValueError("完成事实必须关联真实普通任务及其原始来源")
                if record["status"] in ("cancelled", "revoked"):
                    continue
                if item.get("task_level") != level or item.get("is_user_action") is not True:
                    raise ValueError("完成事实层级或用户归属不明确")
                if level == "root":
                    if item.get("parent_record_id") is not None or item.get("root_record_id") != item["record_id"]:
                        raise ValueError("顶层任务关系无效")
                else:
                    for field in ("parent_record_id", "root_record_id"):
                        relative = task(conn, user_id, item.get(field))
                        if relative["kind"] != "task" or relative["record_id"] == record["record_id"]:
                            raise ValueError("步骤层级无效")
                day_value(item.get("completed_on"))
                if not first <= item["completed_on"] <= last:
                    raise ValueError("完成事实不在查询区间内")
                require_text("recorded_at", item.get("recorded_at"))
                validate_task_timestamp("recorded_at", item["recorded_at"])
                recorded = datetime.fromisoformat(item["recorded_at"].replace("Z", "+00:00"))
                if item["completed_on"] > recorded.astimezone(BUSINESS_TIMEZONE).date().isoformat():
                    raise ValueError("实际完成日不能晚于记录日期")
                if item.get("completion_date_source") not in ("explicit_date", "explicit_time", "relative_date", "user_action"):
                    raise ValueError("完成日期缺少可靠依据")
                at = item.get("completed_at")
                if item["completion_date_source"] == "explicit_time" and at is None:
                    raise ValueError("explicit_time 须提供时刻")
                if at is not None:
                    validate_task_timestamp("completed_at", at)
                    instant = datetime.fromisoformat(at.replace("Z", "+00:00"))
                    if instant > recorded or instant.astimezone(BUSINESS_TIMEZONE).date().isoformat() != item["completed_on"]:
                        raise ValueError("完成时刻与日期不一致")
                evidence = item.get("evidence_sources")
                if not isinstance(evidence, list) or not evidence:
                    raise ValueError("完成事实缺少来源版本")
                evidence_ids, hidden = set(), False
                for entry in evidence:
                    if not isinstance(entry, dict):
                        raise ValueError("来源证据须为对象")
                    positive("source_version", entry.get("source_version"))
                    event = source(conn, user_id, entry.get("event_id"), allow_purged=True)
                    if event["excluded"] or event["purged_at"]:
                        hidden = True
                    elif event["version"] != entry["source_version"]:
                        raise ConflictError("完成事实来源版本已过期")
                    evidence_ids.add(event["event_id"])
                if not {item["source_event_id"], item["completion_event_id"]} <= evidence_ids:
                    raise ValueError("来源证据未覆盖创建与完成事件")
                if hidden:
                    continue
                event = source(conn, user_id, item["completion_event_id"])
                quote = item.get("completion_evidence")
                if item["completion_date_source"] != "user_action" or quote is not None:
                    require_text("completion_evidence", quote)
                    if quote not in event["content"]:
                        raise ValueError("完成依据不属于实际原话")
                previous = seen_facts.get(item["completion_id"])
                if previous is not None and previous != item:
                    raise ConflictError("同一完成事实出现冲突版本")
                seen_facts[item["completion_id"]] = item
                prior = target.get(item["record_id"])
                if prior is None or (item["completed_on"], item["completion_id"]) < (prior["completed_on"], prior["completion_id"]):
                    target[item["record_id"]] = item
        unplaced = []
        for item in snapshot["unplaced_completions"]:
            if not isinstance(item, dict):
                raise ValueError("未归档完成须为对象")
            record = task(conn, user_id, item.get("record_id"))
            if item.get("source_event_id") != record["source_event_id"]:
                raise ValueError("未归档完成来源不匹配")
            missing = item.get("missing_fields")
            if not isinstance(missing, list) or not missing or any(v not in ("completed_on", "task_level", "is_user_action") for v in missing):
                raise ValueError("未归档完成须明确缺失字段")
            if record["status"] not in ("revoked", "cancelled") and ReviewService._visible(conn, user_id, item["source_event_id"]):
                unplaced.append(item)
        return (sorted(completed.values(), key=lambda i: (i["completed_on"], i["record_id"])),
                sorted(steps.values(), key=lambda i: (i["completed_on"], i["record_id"])), unplaced)
