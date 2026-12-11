from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path


SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def session(self):
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init(self) -> None:
        with self.session() as conn:
            conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))

    def reset(self) -> None:
        """Clear the demo and recreate the base schema.

        Optional migrations add auxiliary tables, so reset must discover every
        application table instead of keeping a hard-coded list that drifts.
        """
        with self.session() as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            rows = conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                """
            ).fetchall()
            for row in rows:
                name = row["name"].replace('"', '""')
                conn.execute(f'DROP TABLE IF EXISTS "{name}"')
            conn.execute("PRAGMA user_version = 0")
            conn.execute("PRAGMA foreign_keys = ON")
        self.init()

