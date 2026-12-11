"""人工判断追加存储；导出只连接已经存在的证据。"""
from __future__ import annotations

import csv
import io
import json
from collections import Counter

from .channel import utc_now
from .data_trace import write_trace
from .role_three_common import ConflictError, Store, dumps, positive, source, strict_loads
from .task_fields import require_text, validate_task_timestamp


ERROR_TAGS = ("分类", "日期", "任务关联", "澄清", "重复写入", "保存回执不一致", "上下文遗漏",
              "无依据推断", "表达风格", "发送失败")
VERDICTS = ("pass", "fail", "uncertain", "not_applicable")
SEVERITIES = ("none", "minor", "major", "critical")
STAGES = ("initial", "second", "disagreement", "adjudication")
REGRESSION = ("not_run", "pass", "fail", "blocked")
CASE_FIELDS = {"case_id", "conversation_id", "event_id", "requirement_ids", "operation_keys", "expected", "actual"}
REVIEW_FIELDS = {"review_id", "stage", "function_result", "expression_result", "error_tags", "severity",
                 "comment", "reviewer", "reviewed_at", "fix_version", "regression_result", "supersedes"}


def exact_object(value, fields, name):
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError(f"{name} 字段须为：{', '.join(sorted(fields))}")


def string_list(name, value, *, nonempty=False):
    if not isinstance(value, list) or (nonempty and not value):
        raise ValueError(f"{name} 须为{'非空' if nonempty else ''}数组")
    for item in value:
        require_text(name, item)
    if len(value) != len(set(value)):
        raise ValueError(f"{name} 不可重复")


def validate_case(value):
    exact_object(value, CASE_FIELDS, "case")
    for field in CASE_FIELDS - {"requirement_ids", "operation_keys"}:
        require_text(field, value[field])
    string_list("requirement_ids", value["requirement_ids"], nonempty=True)
    string_list("operation_keys", value["operation_keys"])


def validate_review(value):
    exact_object(value, REVIEW_FIELDS, "review")
    for field in ("review_id", "reviewer", "reviewed_at"):
        require_text(field, value[field])
    validate_task_timestamp("reviewed_at", value["reviewed_at"])
    for field, choices in (("stage", STAGES), ("function_result", VERDICTS), ("expression_result", VERDICTS),
                           ("severity", SEVERITIES), ("regression_result", REGRESSION)):
        if not isinstance(value[field], str) or value[field] not in choices:
            raise ValueError(f"{field} 枚举无效")
    string_list("error_tags", value["error_tags"])
    string_list("supersedes", value["supersedes"])
    if any(tag not in ERROR_TAGS for tag in value["error_tags"]):
        raise ValueError("错误标签无效")
    if not isinstance(value["comment"], str) or not isinstance(value["fix_version"], str):
        raise ValueError("comment、fix_version 须为字符串")
    failed = "fail" in (value["function_result"], value["expression_result"])
    if failed and (not value["error_tags"] or value["severity"] == "none" or not value["comment"].strip()):
        raise ValueError("失败须填写错误标签、严重度与评语")
    if bool(value["error_tags"]) != (value["severity"] != "none"):
        raise ValueError("错误标签与严重度不一致")
    if value["regression_result"] != "not_run" and not value["fix_version"].strip():
        raise ValueError("回归须填写修复版本")


def judgement(review):
    return (review["function_result"], review["expression_result"],
            sorted(review["error_tags"]), review["severity"])


def effective(rows):
    if not rows:
        return None
    current = [r for r in rows if r["round"] == rows[-1]["round"]]
    last = current[-1]["data"]
    if last["stage"] == "disagreement":
        return None
    if last["stage"] == "second" and judgement(last) != judgement(current[0]["data"]):
        return None
    return last


class AnnotationService(Store):
    @staticmethod
    def _reviews(conn, user_id, case_id, version=None):
        rows = conn.execute("SELECT * FROM r3_reviews WHERE user_id=? AND case_id=? ORDER BY sequence",
                            (user_id, case_id))
        return [{**dict(r), "data": json.loads(r["data_json"])} for r in rows
                if version is None or r["case_version"] == version]

    def import_records(self, *, user_id, records):
        require_text("user_id", user_id)
        if not isinstance(records, list):
            raise ValueError("导入记录须为数组")
        for item in records:
            if not isinstance(item, dict) or set(item) not in ({"case", "expected_version"}, {"case", "expected_version", "review"}):
                raise ValueError("每行须包含 case、expected_version 和可选 review")
            validate_case(item["case"])
            positive("expected_version", item["expected_version"], zero=True)
            if "review" in item:
                validate_review(item["review"])
        results = []
        with self.db.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for item in records:
                case = item["case"]
                source(conn, user_id, case["event_id"])
                for key in case["operation_keys"]:
                    row = conn.execute("SELECT stage FROM trace_entries WHERE event_id=? AND step_key=?",
                                       (case["event_id"], key)).fetchone()
                    if row is None or row["stage"] != "persist":
                        raise ValueError("operation_keys 必须引用本事件已有的实际保存证据")
                old = conn.execute("SELECT * FROM r3_cases WHERE user_id=? AND case_id=?",
                                   (user_id, case["case_id"])).fetchone()
                payload, now = dumps(case), utc_now()
                if old and old["version"] != item["expected_version"]:
                    historical_version = item["expected_version"] or 1
                    historical = conn.execute("SELECT data_json FROM r3_case_history WHERE user_id=? AND case_id=? AND version=?",
                                              (user_id, case["case_id"], historical_version)).fetchone()
                    if historical and historical[0] == payload and historical_version != old["version"]:
                        if "review" in item:
                            saved_review = conn.execute("SELECT * FROM r3_reviews WHERE user_id=? AND review_id=?",
                                                       (user_id, item["review"]["review_id"])).fetchone()
                            if not saved_review or (saved_review["case_id"], saved_review["case_version"], saved_review["data_json"]) != (case["case_id"], historical_version, dumps(item["review"])):
                                raise ConflictError("历史版本只能重放已存在的相同复核")
                        results.append({"case_id": case["case_id"], "version": historical_version, "duplicate": True,
                                        **({"review_duplicate": True} if "review" in item else {})})
                        continue
                duplicate = old is not None and old["data_json"] == payload
                if old and old["event_id"] != case["event_id"]:
                    raise ConflictError("案例不能改绑来源事件")
                if duplicate:
                    version = old["version"]
                else:
                    previous_version = old["version"] if old else 0
                    if previous_version != item["expected_version"]:
                        raise ConflictError("案例版本冲突")
                    version = previous_version + 1
                    conn.execute("""INSERT INTO r3_cases VALUES (?,?,?,?,?,?,?)
                        ON CONFLICT(user_id,case_id) DO UPDATE SET version=excluded.version,
                        data_json=excluded.data_json,updated_at=excluded.updated_at""",
                        (user_id, case["case_id"], case["event_id"], version, payload, now, now))
                    conn.execute("INSERT INTO r3_case_history VALUES (?,?,?,?,?)",
                                 (user_id, case["case_id"], version, payload, now))
                    write_trace(conn, case["event_id"], f"r3:case:{case['case_id']}:{version}", "review",
                                {"case_id": case["case_id"], "case_version": version, "operation": "case.save"})
                result = {"case_id": case["case_id"], "version": version, "duplicate": duplicate}
                if "review" in item:
                    if duplicate and item["expected_version"] != version:
                        prior_review = conn.execute("SELECT 1 FROM r3_reviews WHERE user_id=? AND review_id=?",
                                                    (user_id, item["review"]["review_id"])).fetchone()
                        if prior_review is None:
                            raise ConflictError("新增复核须基于当前案例版本")
                    result["review_duplicate"] = self._add_review(conn, user_id, case, version, item["review"])
                results.append(result)
        return results

    def _add_review(self, conn, user_id, case, version, review):
        existing = conn.execute("SELECT * FROM r3_reviews WHERE user_id=? AND review_id=?",
                                (user_id, review["review_id"])).fetchone()
        if existing:
            if (existing["case_id"], existing["case_version"], existing["data_json"]) != (case["case_id"], version, dumps(review)):
                raise ConflictError("复核编号已有不同判断")
            return True
        rows = self._reviews(conn, user_id, case["case_id"], version)
        current = [r for r in rows if r["round"] == rows[-1]["round"]] if rows else []
        stage = review["stage"]
        round_number = rows[-1]["round"] if rows else 0
        previous = current[-1]["data"] if current else None
        if stage == "initial":
            if current and effective(current) is None:
                raise ConflictError("本轮分歧须先裁定")
            expected_refs = [previous["review_id"]] if previous else []
            round_number += 1
        elif stage == "second":
            if not previous or previous["stage"] != "initial":
                raise ConflictError("复标须接在本轮首标之后")
            if previous["reviewer"] == review["reviewer"]:
                raise ValueError("复标须由另一位复核人完成")
            expected_refs = [previous["review_id"]]
        elif stage == "disagreement":
            if not previous or previous["stage"] != "second" or effective(current) is not None:
                raise ConflictError("仅不同的首标、复标判断可以登记分歧")
            expected_refs = [r["data"]["review_id"] for r in current]
        else:
            if not previous or previous["stage"] != "disagreement":
                raise ConflictError("裁定须关联已登记的分歧")
            expected_refs = [previous["review_id"]]
        if set(review["supersedes"]) != set(expected_refs):
            raise ValueError("supersedes 须明确关联本轮前置复核编号")
        conn.execute("""INSERT INTO r3_reviews (user_id,review_id,case_id,case_version,round,data_json,created_at)
                        VALUES (?,?,?,?,?,?,?)""",
                     (user_id, review["review_id"], case["case_id"], version, round_number, dumps(review), utc_now()))
        write_trace(conn, case["event_id"], f"r3:review:{review['review_id']}", "review",
                    {"case_id": case["case_id"], "case_version": version, "review_id": review["review_id"],
                     "stage": stage, "round": round_number})
        return False

    @staticmethod
    def _cases(conn, user_id):
        require_text("user_id", user_id)
        return conn.execute("""SELECT c.* FROM r3_cases c LEFT JOIN r3_sources s ON s.event_id=c.event_id
            WHERE c.user_id=? AND s.purged_at IS NULL ORDER BY c.case_id""", (user_id,)).fetchall()

    def summary(self, *, user_id):
        with self.db.session() as conn:
            conn.execute("BEGIN")
            cases = self._cases(conn, user_id)
            function, expression, tags, severity, regression = (Counter() for _ in range(5))
            reviewed = history_count = 0
            for case in cases:
                rows = self._reviews(conn, user_id, case["case_id"])
                history_count += len(rows)
                judge = effective([r for r in rows if r["case_version"] == case["version"]])
                if judge:
                    reviewed += 1
                    function[judge["function_result"]] += 1
                    expression[judge["expression_result"]] += 1
                    tags.update(judge["error_tags"])
                    severity[judge["severity"]] += 1
                    regression[judge["regression_result"]] += 1
            return {"total_cases": len(cases), "reviewed_cases": reviewed, "pending_cases": len(cases) - reviewed,
                    "review_history_count": history_count,
                    "denominators": {"review_status": len(cases), "judgements": reviewed, "error_tags": reviewed},
                    "function": {v: function[v] for v in VERDICTS}, "expression": {v: expression[v] for v in VERDICTS},
                    "error_tags": {v: tags[v] for v in ERROR_TAGS}, "severity": {v: severity[v] for v in SEVERITIES},
                    "regression": {v: regression[v] for v in REGRESSION}}

    def trace_jsonl(self, *, user_id):
        lines = []
        with self.db.session() as conn:
            conn.execute("BEGIN")
            require_text("user_id", user_id)
            events = conn.execute("""SELECT e.* FROM raw_events e LEFT JOIN r3_sources s ON s.event_id=e.event_id
                WHERE e.user_id=? AND s.purged_at IS NULL ORDER BY e.created_at,e.event_id""", (user_id,)).fetchall()
            for event in events:
                entries = [{"key": r["step_key"], "stage": r["stage"], "created_at": r["created_at"],
                            "data": json.loads(r["data_json"])} for r in conn.execute(
                                "SELECT * FROM trace_entries WHERE event_id=? ORDER BY trace_entry_id", (event["event_id"],))]
                cases = [dict(c) for c in self._cases(conn, user_id) if c["event_id"] == event["event_id"]]
                reviews = []
                for case in cases:
                    reviews.extend({"case_id": case["case_id"], "case_version": r["case_version"],
                                    "round": r["round"], **r["data"]}
                                   for r in self._reviews(conn, user_id, case["case_id"]))
                stages = {entry["stage"] for entry in entries}
                # 原话、既有解析快照、既有最终回复也是实际证据，但不填造 persist / delivery。
                if event["content"]:
                    stages.add("input")
                if event["parse_result_json"]:
                    stages.add("parse")
                if event["response_payload_json"]:
                    stages.add("reply")
                if reviews:
                    stages.add("review")
                else:
                    stages.discard("review")
                lines.append(dumps({"event_id": event["event_id"], "source": event["source"],
                    "related_event_id": event["related_event_id"], "target_record_id": event["target_record_id"],
                    "event_type": event["event_type"],
                    "source_message_id": event["source_message_id"], "content": event["content"],
                    "created_at": event["created_at"], "parse_status": event["parse_status"],
                    "parse_result": json.loads(event["parse_result_json"] or "null"),
                    "final_response": json.loads(event["response_payload_json"] or "null"),
                    "trace": entries, "cases": [json.loads(c["data_json"]) for c in cases], "reviews": reviews,
                    "missing_stages": [s for s in ("input", "parse", "persist", "reply", "delivery", "review") if s not in stages]}))
        return "".join(line + "\n" for line in lines)

    def annotations_csv(self, *, user_id):
        fields = ["case_id", "case_version", "conversation_id", "event_id", "requirement_ids", "operation_keys",
                  "expected", "actual", "round", *sorted(REVIEW_FIELDS)]
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        with self.db.session() as conn:
            conn.execute("BEGIN")
            for case in self._cases(conn, user_id):
                rows = self._reviews(conn, user_id, case["case_id"])
                if not rows or rows[-1]["case_version"] != case["version"]:
                    rows.append({"case_version": case["version"], "round": "", "data": {}})
                for row in rows:
                    historical = conn.execute("SELECT data_json FROM r3_case_history WHERE user_id=? AND case_id=? AND version=?",
                                              (user_id, case["case_id"], row["case_version"])).fetchone()
                    data = {**json.loads(historical[0]), "case_version": row["case_version"],
                            "round": row["round"], **row["data"]}
                    writer.writerow({k: csv_cell(v) for k, v in data.items()})
        return output.getvalue()

    def regression_jsonl(self, *, user_id):
        results = []
        with self.db.session() as conn:
            conn.execute("BEGIN")
            for case in self._cases(conn, user_id):
                event = source(conn, user_id, case["event_id"])
                judge = effective(self._reviews(conn, user_id, case["case_id"], case["version"]))
                results.append(dumps({**json.loads(case["data_json"]), "case_version": case["version"],
                    "input": event["content"], "latest_judgement": judge,
                    "review_state": "reviewed" if judge else "pending", "real_delivery_enabled": False}))
        return "".join(line + "\n" for line in results)


def csv_cell(value):
    if isinstance(value, (list, dict)):
        return dumps(value)
    text = str(value)
    # CSV 用于人工填写，不允许原话/评语被表格软件当作公式执行。
    return "'" + text if text.startswith(("'", "\t", "\r", "\n")) or text.lstrip().startswith(("=", "+", "-", "@")) else text


def records_from_csv(text):
    """读取本模块导出的 CSV。数组列仍填写 JSON 数组，复核编号留空表示未复核。"""
    reader = csv.DictReader(io.StringIO(text))
    fields = CASE_FIELDS | REVIEW_FIELDS | {"case_version", "round"}
    if reader.fieldnames is None or set(reader.fieldnames) != fields or len(reader.fieldnames) != len(fields):
        raise ValueError("CSV 表头与标注导出字段不一致")
    records = []
    for line, row in enumerate(reader, 2):
        if None in row or any(value is None for value in row.values()):
            raise ValueError(f"CSV 第 {line} 行列数不一致")
        values = {}
        for key, value in row.items():
            if value.startswith("'") and (value[1:].startswith(("'", "\t", "\r", "\n")) or value[1:].lstrip().startswith(("=", "+", "-", "@"))):
                value = value[1:]
            values[key] = value
        if not values["case_version"].isascii() or not values["case_version"].isdigit():
            raise ValueError(f"CSV 第 {line} 行 case_version 须为非负整数")
        case = {key: values[key] for key in CASE_FIELDS}
        for key in ("requirement_ids", "operation_keys"):
            case[key] = strict_loads(case[key])
        record = {"case": case, "expected_version": int(values["case_version"])}
        if values["review_id"]:
            review = {key: values[key] for key in REVIEW_FIELDS}
            for key in ("error_tags", "supersedes"):
                review[key] = strict_loads(review[key])
            record["review"] = review
        elif any(values[key] for key in REVIEW_FIELDS):
            raise ValueError(f"CSV 第 {line} 行填写判断时须同时填写 review_id")
        records.append(record)
    return records
