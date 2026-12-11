from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mvp.db import Database
from mvp.identity import DeliveryAuditService, IdentityService
from mvp.wechat_sender import (
    WeChatPlatformError,
    WeChatSender,
    split_text_by_utf8,
)


class FakeWeChatClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.failure: WeChatPlatformError | None = None

    def send_text(self, *, open_id: str, text: str) -> dict:
        self.calls.append((open_id, text))
        if self.failure is not None:
            raise self.failure
        return {"errcode": 0, "errmsg": "ok"}


class WeChatSenderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp_dir.name) / "sender.db")
        self.identity = IdentityService(self.db)
        self.user = self.identity.resolve_or_create(
            channel="wechat", external_id="openid-sender"
        )
        self.client = FakeWeChatClient()
        self.audit = DeliveryAuditService(self.db)
        self.sender = WeChatSender(
            client=self.client,
            identities=self.identity,
            audit=self.audit,
            max_text_bytes=64,
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_long_text_is_split_and_sent_to_mapped_open_id(self) -> None:
        result = self.sender.send_text(
            user_id=self.user["user_id"],
            text="今天先把论文的引言写完，然后休息一下。" * 8,
            delivery_id="delivery-1",
        )
        self.assertEqual(result.status, "sent")
        self.assertGreater(len(self.client.calls), 1)
        self.assertTrue(all(call[0] == "openid-sender" for call in self.client.calls))
        attempts = self.audit.list_attempts(
            user_id=self.user["user_id"], delivery_id="delivery-1"
        )
        self.assertEqual(len(attempts), len(self.client.calls))
        self.assertTrue(all(item["status"] == "sent" for item in attempts))

    def test_permanent_platform_error_is_recorded_as_failed(self) -> None:
        self.client.failure = WeChatPlatformError(
            "not in 48h window", code=45015
        )
        result = self.sender.send_text(
            user_id=self.user["user_id"], text="提醒内容"
        )
        self.assertEqual(result.status, "failed")
        attempts = self.audit.list_attempts(user_id=self.user["user_id"])
        self.assertEqual(attempts[-1]["status"], "failed")
        self.assertEqual(attempts[-1]["platform_code"], "45015")

    def test_unknown_identity_does_not_attempt_send(self) -> None:
        result = self.sender.send_text(user_id="U-unknown", text="提醒内容")
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.code, "IDENTITY_NOT_FOUND")
        self.assertEqual(self.client.calls, [])

    def test_split_text_keeps_each_chunk_under_byte_limit(self) -> None:
        chunks = split_text_by_utf8("中文内容很长" * 20, max_bytes=64)
        self.assertTrue(chunks)
        self.assertTrue(all(len(chunk.encode("utf-8")) <= 64 for chunk in chunks))


if __name__ == "__main__":
    unittest.main()
