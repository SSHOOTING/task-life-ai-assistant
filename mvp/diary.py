from __future__ import annotations

import json

from .channel import utc_now
from .role_three_common import (ConflictError, Store, boolean, day_value, dumps, positive,
                                source, task, version_matches)
from .task_fields import require_text


class DiaryService(Store):
    def save(self, *, user_id, request_id, source_event_id, source_version, fragment_id,
             content, occurred_on=None, source_type="unknown", linked_task_id=None):
        require_text("fragment_id", fragment_id)
        require_text("content", content)
        positive("source_version", source_version)
        day_value(occurred_on, nullable=True)
        if source_type not in ("quick_note", "evening_share", "unknown"):
            raise ValueError("日记来源类型无效")
        params = dict(source_version=source_version, fragment_id=fragment_id, content=content,
                      occurred_on=occurred_on, source_type=source_type, linked_task_id=linked_task_id)

        def apply(conn):
            event = source(conn, user_id, source_event_id, expected=source_version)
            if content not in event["content"]:
                raise ValueError("日记必须保留连续原话")
            if linked_task_id is not None:
                linked = task(conn, user_id, linked_task_id)
                source(conn, user_id, linked["source_event_id"])
            old = conn.execute("SELECT * FROM r3_diary WHERE user_id=? AND fragment_id=?",
                               (user_id, fragment_id)).fetchone()
            if old:
                if (old["source_event_id"], old["source_version"], old["original"], old["occurred_on"],
                    old["source_type"], old["linked_task_id"]) != (
                        source_event_id, source_version, content, occurred_on, source_type, linked_task_id):
                    raise ConflictError("fragment_id 已有不同内容，请显式修订日记")
                if old["state"] != "active":
                    raise ConflictError("日记已撤出或删除")
                return {"entry_id": old["entry_id"], "version": old["version"], "created": False}
            entry_id, now = self.identifier(), utc_now()
            conn.execute(
                """INSERT INTO r3_diary (entry_id,user_id,fragment_id,source_event_id,source_version,
                   source_type,original,occurred_on,linked_task_id,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (entry_id, user_id, fragment_id, source_event_id, source_version, source_type,
                 content, occurred_on, linked_task_id, now, now))
            return {"entry_id": entry_id, "version": 1, "created": True,
                    "_evidence": {"entry_id": entry_id, "fragment_id": fragment_id, "source_event_id": source_event_id,
                                  "source_version": source_version, "source_type": source_type, "original": content,
                                  "occurred_on": occurred_on, "linked_task_id": linked_task_id, "created_at": now}}

        return self.command(user_id=user_id, request_id=request_id, source_event_id=source_event_id,
                            operation="diary.save", params=params, apply=apply)

    def save_parsed(self, *, user_id, event_id, source_version=1, source_type="unknown"):
        """消费②已保存的解析快照；每片幂等，部分失败时可安全重试。"""
        with self.db.session() as conn:
            event = source(conn, user_id, event_id, expected=source_version)
            if event["parse_status"] != "parsed":
                raise ValueError("原话尚未成功解析")
            pieces = json.loads(event["parse_result_json"] or "{}").get("diary_fragments", [])
        return [self.save(user_id=user_id, request_id=f"diary:{piece['fragment_id']}:{source_version}",
                          source_event_id=event_id, source_version=source_version, source_type=source_type,
                          fragment_id=piece["fragment_id"], content=piece["content"],
                          occurred_on=piece.get("occurred_on")) for piece in pieces]

    def update(self, *, user_id, request_id, source_event_id, entry_id, expected_version,
               occurred_on, excluded, withdrawn=False):
        day_value(occurred_on, nullable=True)
        boolean("excluded", excluded)
        boolean("withdrawn", withdrawn)

        def apply(conn):
            row = self._entry(conn, user_id, entry_id)
            source(conn, user_id, row["source_event_id"])
            version_matches(row, expected_version)
            if row["state"] == "deleted":
                raise ConflictError("日记已删除")
            version = row["version"] + 1
            conn.execute("UPDATE r3_diary SET occurred_on=?,excluded=?,state=?,version=?,updated_at=? WHERE entry_id=?",
                         (occurred_on, int(excluded), "withdrawn" if withdrawn else "active",
                          version, utc_now(), entry_id))
            if excluded or withdrawn:
                conn.execute("""UPDATE r3_experiences SET state='cancelled',version=version+1,updated_at=?
                                WHERE entry_id=? AND state='candidate'""", (utc_now(), entry_id))
            return {"entry_id": entry_id, "version": version, "excluded": excluded, "withdrawn": withdrawn,
                    "_source_event_ids": [row["source_event_id"]],
                    "_evidence": {"before": {key: row[key] for key in ("occurred_on", "excluded", "state", "version")},
                                  "after": {"occurred_on": occurred_on, "excluded": excluded,
                                            "state": "withdrawn" if withdrawn else "active", "version": version}}}

        return self.command(user_id=user_id, request_id=request_id, source_event_id=source_event_id,
                            operation="diary.update", params=dict(entry_id=entry_id, expected_version=expected_version,
                                occurred_on=occurred_on, excluded=excluded, withdrawn=withdrawn), apply=apply)

    @staticmethod
    def _entry(conn, user_id, entry_id):
        row = conn.execute("SELECT * FROM r3_diary WHERE user_id=? AND entry_id=?", (user_id, entry_id)).fetchone()
        if row is None:
            raise LookupError("找不到日记")
        return dict(row)

    def read_day(self, *, user_id, day, include_excluded=False):
        day_value(day, nullable=True)
        boolean("include_excluded", include_excluded)
        require_text("user_id", user_id)
        with self.db.session() as conn:
            return self.rows(conn, user_id, day, day, include_excluded=include_excluded)

    @staticmethod
    def rows(conn, user_id, first, last, *, include_excluded=False):
        rows = conn.execute(
            """SELECT d.*,coalesce(s.excluded,0) AS source_excluded FROM r3_diary d
               LEFT JOIN r3_sources s ON s.event_id=d.source_event_id
               WHERE d.user_id=? AND d.state='active' AND s.purged_at IS NULL
               AND ((? IS NULL AND d.occurred_on IS NULL) OR d.occurred_on BETWEEN ? AND ?)
               ORDER BY d.occurred_on,d.created_at,d.entry_id""", (user_id, first, first, last))
        return [dict(row) for row in rows if include_excluded or not (row["excluded"] or row["source_excluded"])]


class PlanService(Store):
    def save(self, *, user_id, request_id, source_event_id, day, items, confirmed, expected_version=0):
        day_value(day)
        boolean("confirmed", confirmed)
        if not confirmed:
            raise ValueError("计划须经用户确认后保存")
        positive("expected_version", expected_version, zero=True)
        if not isinstance(items, list):
            raise ValueError("items 须为数组")
        seen = set()
        for item in items:
            if not isinstance(item, dict) or set(item) != {"task_id", "note"}:
                raise ValueError("计划项须包含 task_id、note")
            require_text("task_id", item["task_id"])
            if not isinstance(item["note"], str) or item["task_id"] in seen:
                raise ValueError("计划备注须为字符串，任务不能重复")
            seen.add(item["task_id"])

        def apply(conn):
            source_ids = []
            for item in items:
                row = task(conn, user_id, item["task_id"])
                source(conn, user_id, row["source_event_id"])
                source_ids.append(row["source_event_id"])
                if row["kind"] != "task" or row["status"] in ("done", "cancelled", "revoked"):
                    raise ValueError("只能安排尚未关闭的普通任务")
            old = conn.execute("SELECT * FROM r3_plans WHERE user_id=? AND day=?", (user_id, day)).fetchone()
            if (old["version"] if old else 0) != expected_version:
                raise ConflictError("计划版本冲突")
            plan_id, version, now = old["plan_id"] if old else self.identifier(), expected_version + 1, utc_now()
            conn.execute("""INSERT INTO r3_plans VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(user_id,day) DO UPDATE SET version=excluded.version,source_event_id=excluded.source_event_id,
                items_json=excluded.items_json,updated_at=excluded.updated_at""",
                (plan_id, user_id, day, version, source_event_id, dumps(items), now, now))
            conn.execute("INSERT INTO r3_plan_history VALUES (?,?,?,?,?)",
                         (plan_id, version, source_event_id, dumps(items), now))
            return {"plan_id": plan_id, "version": version, "item_count": len(items),
                    "_source_event_ids": source_ids, "_evidence": {"day": day, "items": items, "version": version}}

        return self.command(user_id=user_id, request_id=request_id, source_event_id=source_event_id,
                            operation="plan.save", params=dict(day=day, items=items, confirmed=confirmed,
                                                               expected_version=expected_version), apply=apply)

    def read(self, *, user_id, day):
        day_value(day)
        require_text("user_id", user_id)
        with self.db.session() as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT * FROM r3_plans WHERE user_id=? AND day=?", (user_id, day)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["items"] = []
            for position, item in enumerate(json.loads(result.pop("items_json"))):
                current = task(conn, user_id, item["task_id"])
                result["items"].append({**item, "position": position, "current_status": current["status"],
                                        "current_title": current["title"]})
            return result
