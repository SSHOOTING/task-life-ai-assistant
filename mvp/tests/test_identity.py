from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mvp.db import Database
from mvp.identity import DeliveryAuditService, IdentityService


class MutableClock:
    def __init__(self) -> None:
        self.current = datetime(2026, 12, 11, 4, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs) -> None:
        self.current += timedelta(**kwargs)


class IdentityServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp_dir.name) / "identity.db")
        self.clock = MutableClock()
        self.identity = IdentityService(self.db, clock=self.clock)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_open_id_maps_to_stable_internal_user(self) -> None:
        first = self.identity.resolve_or_create(
            channel="wechat", external_id="openid-001"
        )
        second = self.identity.resolve_or_create(
            channel="wechat", external_id="openid-001"
        )
        self.assertEqual(first["user_id"], second["user_id"])
        self.assertTrue(first["user_id"].startswith("U-"))
        self.assertNotIn("openid-001", first["user_id"])
        self.assertEqual(
            self.identity.external_id_for(
                channel="wechat", user_id=first["user_id"]
            ),
            "openid-001",
        )

    def test_login_token_is_one_time_and_session_can_be_revoked(self) -> None:
        user = self.identity.resolve_or_create(
            channel="wechat", external_id="openid-002"
        )
        issued = self.identity.issue_login_token(
            user_id=user["user_id"], ttl_seconds=300
        )
        exchanged = self.identity.exchange_login_token(issued["token"])
        self.assertEqual(exchanged["user_id"], user["user_id"])
        principal = self.identity.authenticate(exchanged["session_token"])
        self.assertIsNotNone(principal)
        self.assertEqual(principal.user_id, user["user_id"])
        with self.assertRaisesRegex(ValueError, "已经使用"):
            self.identity.exchange_login_token(issued["token"])
        self.assertTrue(self.identity.revoke_session(exchanged["session_token"]))
        self.assertIsNone(self.identity.authenticate(exchanged["session_token"]))

    def test_expired_login_token_is_rejected(self) -> None:
        user = self.identity.resolve_or_create(
            channel="wechat", external_id="openid-003"
        )
        issued = self.identity.issue_login_token(
            user_id=user["user_id"], ttl_seconds=60
        )
        self.clock.advance(seconds=61)
        with self.assertRaisesRegex(ValueError, "过期"):
            self.identity.exchange_login_token(issued["token"])

    def test_delivery_attempts_are_auditable_by_user_and_delivery(self) -> None:
        user = self.identity.resolve_or_create(
            channel="wechat", external_id="openid-004"
        )
        audit = DeliveryAuditService(self.db)
        audit.record_attempt(
            user_id=user["user_id"],
            external_id="openid-004",
            delivery_id="delivery-1",
            chunk_index=0,
            text="提醒内容",
            status="sent",
            platform_code="0",
            platform_response={"errcode": 0, "errmsg": "ok"},
        )
        attempts = audit.list_attempts(
            user_id=user["user_id"], delivery_id="delivery-1"
        )
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["status"], "sent")
        self.assertEqual(attempts[0]["text"], "提醒内容")

    def test_reset_clears_migrated_tables(self) -> None:
        self.identity.resolve_or_create(
            channel="wechat", external_id="openid-005"
        )
        self.db.reset()
        with self.db.session() as conn:
            names = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(names, {"raw_events", "tasks"})
        self.assertEqual(version, 0)


if __name__ == "__main__":
    unittest.main()
