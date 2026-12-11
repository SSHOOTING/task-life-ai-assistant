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


class SessionApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        db_path = Path(self.temp_dir.name) / "session.db"
        self.pipeline = Pipeline(Database(db_path), MockParser())
        self.identity = IdentityService(Database(db_path))
        self.audit = DeliveryAuditService(Database(db_path))

        class TestHandler(Handler):
            pipeline = self.pipeline
            identity = self.identity
            delivery_audit = self.audit
            wechat = None
            auth_required = False
            internal_api_token = "test-internal"

            def log_message(self, fmt: str, *args) -> None:
                return

        self.handler_class = TestHandler
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()

    def tearDown(self) -> None:
        self.handler_class.auth_required = False
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp_dir.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ):
        request_headers = headers or {}
        payload = (
            json.dumps(body, ensure_ascii=False).encode("utf-8")
            if body is not None
            else None
        )
        if payload is not None:
            request_headers.setdefault(
                "Content-Type", "application/json; charset=utf-8"
            )
        connection = HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=5
        )
        try:
            connection.request(
                method, path, body=payload, headers=request_headers
            )
            response = connection.getresponse()
            raw = response.read()
            return (
                response.status,
                dict(response.getheaders()),
                raw,
            )
        finally:
            connection.close()

    def _login(self) -> tuple[str, str]:
        user = self.identity.resolve_or_create(
            channel="wechat", external_id="openid-session"
        )
        issued = self.identity.issue_login_token(
            user_id=user["user_id"], ttl_seconds=300
        )
        status, headers, payload = self._request(
            "POST",
            "/api/v1/session/exchange",
            body={"token": issued["token"]},
        )
        self.assertEqual(status, 200)
        response = json.loads(payload.decode("utf-8"))
        cookie = next(
            value
            for key, value in headers.items()
            if key.lower() == "set-cookie"
        )
        return cookie.split(";", 1)[0], response["data"]["user_id"]

    def test_login_exchange_and_session_scoped_task_query(self) -> None:
        cookie, user_id = self._login()
        self.pipeline.run_turn(
            user_id=user_id,
            source="h5",
            source_message_id="session-seed-1",
            content="今天背完单词了，论文开头也改了。",
        )
        status, _, payload = self._request(
            "GET",
            "/api/v1/tasks?date=2026-12-11",
            headers={"Cookie": cookie},
        )
        self.assertEqual(status, 200)
        tasks = json.loads(payload.decode("utf-8"))["data"]["tasks"]
        self.assertEqual(len(tasks), 2)
        self.assertTrue(all(task["user_id"] == user_id for task in tasks))

    def test_auth_required_rejects_anonymous_access(self) -> None:
        self.handler_class.auth_required = True
        status, _, payload = self._request("GET", "/api/v1/tasks")
        self.assertEqual(status, 401)
        self.assertEqual(
            json.loads(payload.decode("utf-8"))["code"], "UNAUTHORIZED"
        )

    def test_internal_identity_endpoint_requires_token(self) -> None:
        body = {"channel": "wechat", "external_id": "openid-internal"}
        status, _, _ = self._request(
            "POST", "/internal/v1/identities/resolve", body=body
        )
        self.assertEqual(status, 401)
        status, _, payload = self._request(
            "POST",
            "/internal/v1/identities/resolve",
            body=body,
            headers={"X-Internal-Token": "test-internal"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(
            json.loads(payload.decode("utf-8"))["data"]["user_id"].startswith("U-")
        )

    def test_login_page_is_served(self) -> None:
        status, headers, payload = self._request(
            "GET", "/login?token=example"
        )
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("一次性登录令牌", payload.decode("utf-8"))

    def test_product_page_and_backend_bridge_are_served(self) -> None:
        status, _, payload = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("小日子 · 任务与生活", payload.decode("utf-8"))
        self.assertIn("/assets/backend-bridge.js", payload.decode("utf-8"))

        status, headers, payload = self._request(
            "GET", "/assets/backend-bridge.js"
        )
        self.assertEqual(status, 200)
        self.assertIn("application/javascript", headers["Content-Type"])
        self.assertIn("loadBackendTasks", payload.decode("utf-8"))

        status, _, payload = self._request("GET", "/connected")
        self.assertEqual(status, 200)
        self.assertIn("任务生活助手", payload.decode("utf-8"))

    def test_delivery_attempt_evidence_is_session_scoped(self) -> None:
        cookie, user_id = self._login()
        self.audit.record_attempt(
            user_id=user_id,
            external_id="openid-session",
            delivery_id="delivery-api-1",
            chunk_index=0,
            text="提醒内容",
            status="sent",
            platform_code="0",
            platform_response={"errcode": 0},
        )
        status, _, payload = self._request(
            "GET",
            "/api/v1/deliveries?delivery_id=delivery-api-1",
            headers={"Cookie": cookie},
        )
        self.assertEqual(status, 200)
        attempts = json.loads(payload.decode("utf-8"))["data"]["attempts"]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["text"], "提醒内容")


if __name__ == "__main__":
    unittest.main()
