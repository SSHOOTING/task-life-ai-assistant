"""在全新目录创建合成数据并导出；不会调用模型或发送消息。"""
import argparse
import json
from pathlib import Path

from mvp.channel import append_event
from mvp.db import Database
from mvp.parser import MockParser
from mvp.role_three import RoleThreeService
from mvp.role_three_cli import atomic_write, main as cli
from mvp.role_two import RoleTwoService


def run(directory):
    directory = Path(directory)
    path = directory / "synthetic.sqlite3"
    if path.exists():
        raise ValueError("请指定全新目录，样例不会清空已有数据库")
    user = "synthetic-role-three"
    db = Database(path)
    two = RoleTwoService(db, parser=MockParser(expanded=True))
    three = RoleThreeService(db, role_two=two)
    task = two.task_data.ingest(user_id=user, source="h5", source_message_id="synthetic-task", content="待办：准备路演材料")
    with db.session() as conn:
        event, _ = append_event(conn, user_id=user, source="h5", source_message_id="synthetic-diary",
            event_type="utterance", content="2026-11-29 跟朋友聊完没那么焦虑了，先做一个小步骤。", parse_status="parsed")
    event_id = event["event_id"]
    base = {"user_id": user, "source_event_id": event_id}
    diary = three.diary.save(**base, request_id="demo-diary", source_version=1, fragment_id="synthetic-fragment",
                             content="跟朋友聊完没那么焦虑了", occurred_on="2026-11-29", source_type="evening_share")
    three.plans.save(**base, request_id="demo-plan", day="2026-11-30", confirmed=True,
                     items=[{"task_id": task["tasks"][0]["record_id"], "note": "先整理提纲"}])
    start = event["content"].index("先做")
    candidate = three.experiences.candidate(**base, request_id="demo-candidate", source_version=1,
                                           start=start, end=len(event["content"]) - 1, tags=["行动"])
    three.experiences.change(**base, request_id="demo-confirm", experience_id=candidate["experience_id"], expected_version=1, action="confirm")
    two.trace.record(user_id=user, event_id=event_id, stage="reply", key="synthetic-response",
                     data={"text": "已保存一条日记、一份安排和一条经验。", "synthetic": True})
    # 不写 delivery 证据：本样例没有执行实际发送。
    case = {"case_id": "SYN-R3-001", "conversation_id": "SYN-CONVERSATION-001", "event_id": event_id,
            "requirement_ids": ["R3-DIARY-01", "R3-EXPERIENCE-01"], "operation_keys": ["r3:demo-diary", "r3:demo-confirm"],
            "expected": "日记保留原话及发生日期；经验仅在确认后收录", "actual": "合成调用成功，待人工检查"}
    review = {"review_id": "SYN-REVIEW-001", "stage": "initial", "function_result": "uncertain",
              "expression_result": "uncertain", "error_tags": [], "severity": "none",
              "comment": "仅展示标注格式的合成判断，非正式验收", "reviewer": "synthetic-reviewer",
              "reviewed_at": "2026-12-01T08:00:00Z", "fix_version": "", "regression_result": "not_run", "supersedes": []}
    packet = {"case": case, "expected_version": 0, "review": review}
    three.annotations.import_records(user_id=user, records=[packet])
    atomic_write(directory / "annotation-import.jsonl", json.dumps(packet, ensure_ascii=False) + "\n")
    atomic_write(directory / "week.json", json.dumps(three.reviews.week(user_id=user, day="2026-11-29"), ensure_ascii=False, indent=2) + "\n")
    atomic_write(directory / "source-read.json", json.dumps({"event_id": event_id}, ensure_ascii=False) + "\n")
    code = cli(["--db", str(path), "--user", user, "export", "--directory", str(directory / "exports")])
    if code:
        raise RuntimeError("合成样例导出失败")
    return {"db": str(path), "user_id": user, "entry_id": diary["entry_id"], "event_id": event_id}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True)
    print(json.dumps(run(parser.parse_args().directory), ensure_ascii=False))
