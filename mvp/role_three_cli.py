"""内部数据命令，不提供身份验证，不得直接暴露到公网。"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

from .db import Database
from .annotations import records_from_csv
from .role_three import RoleThreeService
from .role_three_common import dumps, strict_loads as loads


CALLS = {
    "diary.save", "diary.save_parsed", "diary.update", "diary.read_day",
    "plans.save", "plans.read", "experiences.candidate", "experiences.change",
    "experiences.get", "experiences.search", "sources.read", "sources.set_excluded",
    "sources.purge_local", "reviews.day", "reviews.week", "annotations.summary",
}


def atomic_write(path, content):
    fd, temporary = tempfile.mkstemp(prefix=".r3-export-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as output:
            output.write(content)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="SQLite 文件，首次使用会执行项目迁移")
    parser.add_argument("--user", required=True, help="可信内部用户编号")
    commands = parser.add_subparsers(dest="command", required=True)
    call = commands.add_parser("call")
    call.add_argument("method", choices=sorted(CALLS))
    call.add_argument("--input", required=True, help="参数 JSON 文件，- 表示标准输入")
    importing = commands.add_parser("import-annotations")
    importing.add_argument("--input", required=True, help="JSONL 文件，- 表示标准输入")
    importing.add_argument("--format", choices=("jsonl", "csv"), default="jsonl")
    exporting = commands.add_parser("export")
    exporting.add_argument("--directory", required=True)
    args = parser.parse_args(argv)
    try:
        service = RoleThreeService(Database(args.db))
        if args.command == "export":
            annotations = service.annotations
            # SQLite 短暂排除并发写入；三个导出读取同一稳定状态，文件写入在锁释放之后。
            with annotations.db.session() as snapshot:
                snapshot.execute("BEGIN IMMEDIATE")
                exports = {"trace.jsonl": annotations.trace_jsonl(user_id=args.user),
                           "annotations.csv": annotations.annotations_csv(user_id=args.user),
                           "regression.jsonl": annotations.regression_jsonl(user_id=args.user)}
            directory = Path(args.directory)
            directory.mkdir(parents=True, exist_ok=True)
            for name, content in exports.items():
                atomic_write(directory / name, content)
            result = {"files": [str(directory / name) for name in exports]}
        else:
            raw = sys.stdin.read() if args.input == "-" else Path(args.input).read_text(encoding="utf-8-sig")
            if args.command == "import-annotations":
                records = records_from_csv(raw) if args.format == "csv" else [loads(line) for line in raw.splitlines() if line.strip()]
                result = service.annotations.import_records(user_id=args.user, records=records)
            else:
                params = loads(raw)
                if not isinstance(params, dict) or "user_id" in params:
                    raise ValueError("参数须为对象，user_id 由 --user 提供")
                module, method = args.method.split(".")
                result = getattr(getattr(service, module), method)(user_id=args.user, **params)
        print(dumps(result))
        return 0
    except (ValueError, TypeError, LookupError, OSError, sqlite3.Error) as exc:
        print(dumps({"error": type(exc).__name__, "message": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
