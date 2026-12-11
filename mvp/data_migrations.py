from pathlib import Path
import sqlite3

from .db import Database


MIGRATIONS = Path(__file__).with_name("migrations")


def migrate(db: Database) -> None:
    """在现有两表基础上按版本执行附加迁移。"""
    files = sorted(MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql"))
    versions = [int(path.name[:3]) for path in files]
    if not versions or versions != list(range(1, len(versions) + 1)):
        raise RuntimeError("数据库迁移版本缺失或重复")
    db.init()
    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        if current > versions[-1]:
            raise RuntimeError("数据库版本高于当前代码支持的版本")
        for version, path in zip(versions, files):
            if version <= current:
                continue
            # 不使用 executescript，DDL 和版本号在同一事务中提交。
            statement = ""
            for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    conn.execute(statement)
                    statement = ""
            if statement.strip():
                raise RuntimeError(f"迁移文件包含不完整的 SQL：{path.name}")
            conn.execute(f"PRAGMA user_version = {version}")
