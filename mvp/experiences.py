from __future__ import annotations

import json

from .channel import utc_now
from .diary import DiaryService
from .role_three_common import (ConflictError, Store, dumps, positive, source, version_matches)
from .task_fields import require_text


def normalize_tags(tags):
    if not isinstance(tags, list) or any(not isinstance(t, str) or not t.strip() for t in tags):
        raise ValueError("tags 须为非空字符串数组")
    if len(tags) > 20 or any(len(t) > 80 for t in tags):
        raise ValueError("最多 20 个标签，每个不超过 80 字")
    return list(dict.fromkeys(t.strip() for t in tags))


class ExperienceService(Store):
    def candidate(self, *, user_id, request_id, source_event_id, source_version, start, end,
                  text=None, tags=None, entry_id=None):
        positive("source_version", source_version)
        if entry_id is not None:
            require_text("entry_id", entry_id)
        positive("start", start, zero=True)
        positive("end", end)
        if end <= start:
            raise ValueError("请选择非空连续区间")
        if text is not None:
            require_text("text", text)
        tags = normalize_tags([] if tags is None else tags)

        def apply(conn):
            event = source(conn, user_id, source_event_id, expected=source_version, review=True)
            if end > len(event["content"]):
                raise ValueError("选段超出原话范围")
            selected = event["content"][start:end]
            require_text("selected", selected)
            if entry_id:
                entry = DiaryService._entry(conn, user_id, entry_id)
                if entry["source_event_id"] != source_event_id or selected not in entry["original"]:
                    raise ValueError("选段不属于指定日记")
                if entry["state"] != "active" or entry["excluded"]:
                    raise ConflictError("日记不可用于整理经验")
            identifier, now = self.identifier(), utc_now()
            conn.execute("""INSERT INTO r3_experiences (experience_id,user_id,source_event_id,source_version,
                entry_id,selection_start,selection_end,original,text,tags_json,state,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,'candidate',?,?)""",
                (identifier, user_id, source_event_id, source_version, entry_id, start, end,
                 selected, selected if text is None else text, dumps(tags), now, now))
            return {"experience_id": identifier, "version": 1, "state": "candidate", "created": True,
                    "_evidence": {"source_event_id": source_event_id, "source_version": source_version,
                                  "selection_start": start, "selection_end": end, "original": selected,
                                  "text": selected if text is None else text, "tags": tags, "entry_id": entry_id}}

        return self.command(user_id=user_id, request_id=request_id, source_event_id=source_event_id,
                            operation="experience.candidate", params=dict(source_version=source_version,
                                start=start, end=end, text=text, tags=tags, entry_id=entry_id), apply=apply)

    @staticmethod
    def _get(conn, user_id, experience_id):
        row = conn.execute("SELECT * FROM r3_experiences WHERE user_id=? AND experience_id=?",
                           (user_id, experience_id)).fetchone()
        if row is None:
            raise LookupError("找不到经验")
        return dict(row)

    def change(self, *, user_id, request_id, source_event_id, experience_id, expected_version,
               action, text=None, tags=None):
        if action not in ("edit", "confirm", "cancel", "withdraw"):
            raise ValueError("经验操作无效")
        if text is not None:
            require_text("text", text)
        if tags is not None:
            tags = normalize_tags(tags)
        if action != "edit" and (text is not None or tags is not None):
            raise ValueError("文字与标签修改须使用 edit")

        def apply(conn):
            row = self._get(conn, user_id, experience_id)
            event = source(conn, user_id, row["source_event_id"])
            if action in ("edit", "confirm"):
                if row["state"] == "candidate":
                    version_matches(event, row["source_version"])
                    if event["excluded"]:
                        raise ConflictError("来源已排除回顾")
                    if row["entry_id"]:
                        entry = DiaryService._entry(conn, user_id, row["entry_id"])
                        if entry["excluded"] or entry["state"] != "active":
                            raise ConflictError("日记已排除或撤出")
            # 第二次确认即使换消息号也不能再次收录；仅接受首次确认前版本或当前版本。
            positive("expected_version", expected_version)
            if action == "confirm" and row["state"] == "confirmed" and expected_version in (row["version"], row["version"] - 1):
                return {"experience_id": experience_id, "version": row["version"], "state": "confirmed", "created": False,
                        "_source_event_ids": [row["source_event_id"]]}
            version_matches(row, expected_version)
            allowed = {"edit": ("candidate", "confirmed"), "confirm": ("candidate",),
                       "cancel": ("candidate",), "withdraw": ("confirmed",)}
            if row["state"] not in allowed[action]:
                raise ConflictError("当前经验状态不支持此操作")
            state = {"confirm": "confirmed", "cancel": "cancelled", "withdraw": "withdrawn"}.get(action, row["state"])
            version = row["version"] + 1
            conn.execute("""UPDATE r3_experiences SET text=?,tags_json=?,state=?,version=?,updated_at=?
                            WHERE experience_id=?""",
                         (row["text"] if text is None else text, row["tags_json"] if tags is None else dumps(tags),
                          state, version, utc_now(), experience_id))
            return {"experience_id": experience_id, "version": version, "state": state, "created": action == "confirm",
                    "_source_event_ids": [row["source_event_id"]],
                    "_evidence": {"before_state": row["state"], "state": state,
                                  "text": row["text"] if text is None else text,
                                  "tags": json.loads(row["tags_json"]) if tags is None else tags}}

        return self.command(user_id=user_id, request_id=request_id, source_event_id=source_event_id,
                            operation=f"experience.{action}", params=dict(experience_id=experience_id,
                                expected_version=expected_version, text=text, tags=tags), apply=apply)

    def get(self, *, user_id, experience_id):
        with self.db.session() as conn:
            conn.execute("BEGIN")
            row = self._get(conn, user_id, experience_id)
            event = source(conn, user_id, row["source_event_id"], allow_purged=True)
            row["tags"] = json.loads(row.pop("tags_json"))
            row["source"] = {k: event[k] for k in ("event_id", "version", "source", "content", "excluded", "purged_at")}
            if event["purged_at"]:
                row["source"]["content"] = None
            row["source_changed"] = event["version"] != row["source_version"]
            return row

    def search(self, *, user_id, query="", tags=None, for_review=False):
        from .role_three_common import boolean
        require_text("user_id", user_id)
        boolean("for_review", for_review)
        if not isinstance(query, str):
            raise ValueError("query 须为字符串")
        tags = normalize_tags([] if tags is None else tags)
        with self.db.session() as conn:
            rows = conn.execute("""SELECT x.*,coalesce(s.excluded,0) AS source_excluded,
                coalesce(d.excluded,0) AS diary_excluded,d.state AS diary_state FROM r3_experiences x
                LEFT JOIN r3_sources s ON s.event_id=x.source_event_id
                LEFT JOIN r3_diary d ON d.entry_id=x.entry_id
                WHERE x.user_id=? AND x.state='confirmed' AND s.purged_at IS NULL
                ORDER BY x.updated_at DESC,x.experience_id""", (user_id,))
            result = []
            for row in rows:
                item = dict(row)
                item["tags"] = json.loads(item.pop("tags_json"))
                if for_review and (item["source_excluded"] or item["diary_excluded"] or
                                   item["diary_state"] not in (None, "active")):
                    continue
                if query.casefold() in (item["text"] + " " + " ".join(item["tags"])).casefold() and set(tags) <= set(item["tags"]):
                    result.append(item)
            return result
