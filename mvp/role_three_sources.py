from __future__ import annotations

import json

from .channel import utc_now
from .role_three_common import Store, boolean, dumps, positive, source


class SourceService(Store):
    def read(self, *, user_id, event_id):
        with self.db.session() as conn:
            row = source(conn, user_id, event_id, allow_purged=True)
            return {"event_id": event_id, "source_version": row["version"], "source": row["source"],
                    "content": None if row["purged_at"] else row["content"], "created_at": row["created_at"],
                    "excluded_from_review": bool(row["excluded"]), "purged_from_role_three_at": row["purged_at"]}

    def set_excluded(self, *, user_id, request_id, source_event_id, expected_version, excluded):
        positive("expected_version", expected_version)
        boolean("excluded", excluded)

        def apply(conn):
            row = source(conn, user_id, source_event_id, expected=expected_version)
            version = row["version"] + (int(excluded) != row["excluded"])
            conn.execute("""INSERT INTO r3_sources(event_id,version,excluded) VALUES (?,?,?)
                ON CONFLICT(event_id) DO UPDATE SET version=excluded.version,excluded=excluded.excluded""",
                (source_event_id, version, int(excluded)))
            if excluded:
                conn.execute("""UPDATE r3_experiences SET state='cancelled',version=version+1,updated_at=?
                    WHERE user_id=? AND source_event_id=? AND state='candidate'""", (utc_now(), user_id, source_event_id))
            return {"source_event_id": source_event_id, "source_version": version, "excluded_from_review": excluded}

        return self.command(user_id=user_id, request_id=request_id, source_event_id=source_event_id,
                            operation="source.exclude_local", params=dict(expected_version=expected_version, excluded=excluded), apply=apply)

    def purge_local(self, *, user_id, request_id, source_event_id, expected_version):
        """公共来源删除流程调用的③清除步骤；不代表公共原话及①②副本已删除。"""
        positive("expected_version", expected_version)
        def apply(conn):
            row = source(conn, user_id, source_event_id, expected=expected_version)
            now, version = utc_now(), row["version"] + 1
            conn.execute("""INSERT INTO r3_sources VALUES (?,?,1,?) ON CONFLICT(event_id)
                DO UPDATE SET version=excluded.version,excluded=1,purged_at=excluded.purged_at""",
                (source_event_id, version, now))
            diary_count = conn.execute("""UPDATE r3_diary SET original='',state='deleted',version=version+1,updated_at=?
                WHERE user_id=? AND source_event_id=?""", (now, user_id, source_event_id)).rowcount
            experience_count = conn.execute("""UPDATE r3_experiences SET original='',text='',tags_json='[]',
                state='deleted',version=version+1,updated_at=? WHERE user_id=? AND source_event_id=?""",
                (now, user_id, source_event_id)).rowcount
            for table in ("r3_cases", "r3_case_history"):
                for case in conn.execute(f"SELECT rowid,data_json FROM {table} WHERE user_id=?", (user_id,)).fetchall():
                    data = json.loads(case["data_json"])
                    if data["event_id"] == source_event_id:
                        for key in ("expected", "actual", "conversation_id"):
                            data[key] = "[来源已从③模块清除]"
                        data["requirement_ids"] = []
                        conn.execute(f"UPDATE {table} SET data_json=? WHERE rowid=?", (dumps(data), case["rowid"]))
            for review in conn.execute("""SELECT r.sequence,r.data_json FROM r3_reviews r JOIN r3_cases c
                    ON r.user_id=c.user_id AND r.case_id=c.case_id WHERE c.user_id=? AND c.event_id=?""",
                    (user_id, source_event_id)).fetchall():
                data = json.loads(review["data_json"])
                data["comment"] = ""
                data["reviewer"] = "[来源已从③模块清除]"
                data["fix_version"] = ""
                conn.execute("UPDATE r3_reviews SET data_json=? WHERE sequence=?", (dumps(data), review["sequence"]))
            for trace in conn.execute("""SELECT t.trace_entry_id,t.data_json FROM trace_entries t
                    JOIN r3_trace_sources link ON link.trace_entry_id=t.trace_entry_id
                    WHERE link.source_event_id=?""", (source_event_id,)).fetchall():
                data = json.loads(trace["data_json"])
                data["saved"] = None
                data["redacted_by_role_three"] = True
                conn.execute("UPDATE trace_entries SET data_json=? WHERE trace_entry_id=?",
                             (dumps(data), trace["trace_entry_id"]))
            # 计划也可能引用该来源创建的任务。移除当前/历史版本中这些引用及备注。
            task_ids = {r[0] for r in conn.execute("SELECT record_id FROM tasks WHERE user_id=? AND source_event_id=?",
                                                 (user_id, source_event_id))}
            for table in ("r3_plans", "r3_plan_history"):
                rows = conn.execute(f"""SELECT rowid,* FROM {table} WHERE plan_id IN
                    (SELECT plan_id FROM r3_plans WHERE user_id=?)""", (user_id,)).fetchall()
                for plan in rows:
                    old_items = json.loads(plan["items_json"])
                    items = [] if plan["source_event_id"] == source_event_id else [i for i in old_items if i["task_id"] not in task_ids]
                    if items != old_items:
                        if table == "r3_plans":
                            new_version = plan["version"] + 1
                            conn.execute("UPDATE r3_plans SET items_json=?,version=?,updated_at=? WHERE rowid=?",
                                         (dumps(items), new_version, now, plan["rowid"]))
                            conn.execute("INSERT INTO r3_plan_history VALUES (?,?,?,?,?)",
                                         (plan["plan_id"], new_version, source_event_id, dumps(items), now))
                        else:
                            conn.execute("UPDATE r3_plan_history SET items_json=? WHERE rowid=?", (dumps(items), plan["rowid"]))
            return {"source_event_id": source_event_id, "source_version": version,
                    "diary_entries_cleared": diary_count, "experiences_cleared": experience_count,
                    "scope": "role_three_only", "global_deletion_complete": False}

        # 已清除来源的重试只返回同一清除请求的标识回执，不接受其他写操作。
        with self.db.session() as conn:
            row = source(conn, user_id, source_event_id, allow_purged=True)
            if row["purged_at"]:
                previous = conn.execute("SELECT result_json FROM r3_commands WHERE user_id=? AND request_id=?",
                                        (user_id, request_id)).fetchone()
                if previous:
                    data = json.loads(previous[0])
                    if data.get("source_event_id") == source_event_id and data.get("scope") == "role_three_only" and data["source_version"] == expected_version + 1:
                        return {**data, "duplicate": True}
        return self.command(user_id=user_id, request_id=request_id, source_event_id=source_event_id,
                            operation="source.purge_local", params=dict(expected_version=expected_version), apply=apply)
