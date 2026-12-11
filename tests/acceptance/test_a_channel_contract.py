from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from mvp.app import Handler
from mvp.db import Database
from mvp.identity import DeliveryAuditService, IdentityService
from mvp.parser import MockParser
from mvp.pipeline import Pipeline


class AChannelContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "acceptance-channel.db"
        self.pipeline = Pipeline(Database(self.db_path), MockParser())
        self.identity = IdentityService(Database(self.db_path))

        class TestHandler(Handler):
            pipeline = self.pipeline
            identity = self.identity
            delivery_audit = DeliveryAuditService(Database(self.db_path))
            auth_required = True
            internal_api_token = "acceptance-internal"
            wechat = None

            def log_message(self, fmt: str, *args) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp_dir.cleanup()

    def _request(self, method: str, path: str, *, body=None, cookie=None):
        headers = {}
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if cookie:
            headers["Cookie"] = cookie
        connection = HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=5
        )
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, dict(response.getheaders()), raw
        finally:
            connection.close()

    def _login(self, open_id: str) -> tuple[str, str]:
        user = self.identity.resolve_or_create(
            channel="wechat", external_id=open_id
        )
        token = self.identity.issue_login_token(user_id=user["user_id"])[
            "token"
        ]
        status, headers, payload = self._request(
            "POST",
            "/api/v1/session/exchange",
            body={"token": token},
        )
        self.assertEqual(status, 200)
        return (
            next(
                value
                for key, value in headers.items()
                if key.lower() == "set-cookie"
            ).split(";", 1)[0],
            user["user_id"],
        )

    def test_tc007_user_isolation_across_web_sessions(self) -> None:
        cookie_a, user_a = self._login("openid-accept-a")
        cookie_b, user_b = self._login("openid-accept-b")
        created = self.pipeline.run_turn(
            user_id=user_a,
            source="h5",
            source_message_id="accept-a-1",
            content="今天背完单词了，论文开头也改了。",
        )
        event_id = created["data"]["event_id"]

        status, _, payload = self._request(
            "GET", "/api/v1/tasks?date=2026-12-11", cookie=cookie_a
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(payload)["data"]["tasks"]), 2)

        status, _, payload = self._request(
            "GET", "/api/v1/tasks?date=2026-12-11", cookie=cookie_b
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["data"]["tasks"], [])

        status, _, _ = self._request(
            "GET", f"/api/v1/events/{event_id}", cookie=cookie_b
        )
        self.assertEqual(status, 404)
        self.assertNotEqual(user_a, user_b)

    def test_tc008_internal_identity_endpoint_rejects_missing_token(self) -> None:
        body = {"channel": "wechat", "external_id": "openid-accept-internal"}
        status, _, _ = self._request(
            "POST", "/internal/v1/identities/resolve", body=body
        )
        self.assertEqual(status, 401)
        with self.identity.db.session() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM channel_identities "
                "WHERE external_id = ?",
                ("openid-accept-internal",),
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_tc009_invalid_turn_has_no_side_effect(self) -> None:
        cookie, _ = self._login("openid-accept-invalid")
        status, _, payload = self._request(
            "POST",
            "/api/v1/turns",
            body={"content": "缺少消息编号"},
            cookie=cookie,
        )
        self.assertEqual(status, 400)
        self.assertEqual(
            json.loads(payload)["code"], "VALIDATION_ERROR"
        )
        with self.pipeline.db.session() as conn:
            count = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
