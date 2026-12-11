from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree

from mvp.db import Database
from mvp.identity import IdentityService
from mvp.parser import MockParser
from mvp.pipeline import Pipeline
from mvp.wechat import WeChatAdapter


def text_xml(*, open_id: str, message_id: str, content: str) -> bytes:
    return f"""<xml>
<ToUserName><![CDATA[gh_mock_account]]></ToUserName>
<FromUserName><![CDATA[{open_id}]]></FromUserName>
<CreateTime>1763308800</CreateTime>
<MsgType><![CDATA[text]]></MsgType>
<Content><![CDATA[{content}]]></Content>
<MsgId>{message_id}</MsgId>
</xml>""".encode("utf-8")


class WeChatIdentityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        db_path = Path(self.temp_dir.name) / "wechat-identity.db"
        self.pipeline = Pipeline(Database(db_path), MockParser())
        self.identity = IdentityService(Database(db_path))
        self.adapter = WeChatAdapter(
            self.pipeline,
            token="test-token",
            identity=self.identity,
            public_base_url="https://example.test",
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_callback_uses_internal_user_and_issues_one_time_link(self) -> None:
        reply = ElementTree.fromstring(
            self.adapter.handle_post(
                text_xml(
                    open_id="openid-wechat-identity",
                    message_id="wx-identity-1",
                    content="今天背完单词了",
                )
            )
        )
        reply_text = reply.findtext("Content") or ""
        self.assertIn("https://example.test/login?token=", reply_text)
        with self.pipeline.db.session() as conn:
            event = conn.execute("SELECT * FROM raw_events").fetchone()
        self.assertNotEqual(event["user_id"], "openid-wechat-identity")
        self.assertTrue(event["user_id"].startswith("U-"))
        self.assertEqual(
            self.identity.external_id_for(
                channel="wechat", user_id=event["user_id"]
            ),
            "openid-wechat-identity",
        )

        token = reply_text.split("token=", 1)[1].splitlines()[0]
        exchanged = self.identity.exchange_login_token(token)
        self.assertEqual(exchanged["user_id"], event["user_id"])

    def test_async_callback_acknowledges_then_sends_final_reply(self) -> None:
        class FakeSender:
            def __init__(self) -> None:
                self.calls: list[dict] = []

            def send_text(self, *, user_id: str, text: str, delivery_id=None):
                self.calls.append(
                    {"user_id": user_id, "text": text, "delivery_id": delivery_id}
                )

        sender = FakeSender()
        adapter = WeChatAdapter(
            self.pipeline,
            token="test-token",
            identity=self.identity,
            public_base_url="https://example.test",
            async_turns=True,
            sender=sender,
        )
        try:
            reply = ElementTree.fromstring(
                adapter.handle_post(
                    text_xml(
                        open_id="openid-wechat-async",
                        message_id="wx-async-1",
                        content="今天背完单词了",
                    )
                )
            )
            self.assertIn("已收到，正在整理", reply.findtext("Content") or "")
        finally:
            adapter.close(wait_for_tasks=True)
        self.assertEqual(len(sender.calls), 1)
        self.assertIn("已记下", sender.calls[0]["text"])
        with self.pipeline.db.session() as conn:
            event = conn.execute("SELECT * FROM raw_events").fetchone()
        self.assertEqual(event["parse_status"], "parsed")
        self.assertEqual(
            len(
                self.pipeline.tasks(
                    user_id=event["user_id"], date="2026-12-11"
                )
            ),
            1,
        )


if __name__ == "__main__":
    unittest.main()
