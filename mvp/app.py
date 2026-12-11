from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import sys
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from .coach import CoachAgent
from .db import Database
from .identity import DeliveryAuditService, IdentityService
from .parser import build_parser
from .pipeline import Pipeline
from .wechat import WeChatAdapter
from .wechat_sender import WeChatApiClient, WeChatSender


ROOT = Path(__file__).resolve().parent
WEB_ROOT = ROOT / "web"
DEFAULT_DB = ROOT / "data" / "demo.db"


def make_pipeline(
    db_path: str | Path = DEFAULT_DB, *, reset_db: bool = False
) -> Pipeline:
    return Pipeline(
        Database(db_path),
        build_parser(),
        coach=CoachAgent(),
        reset_db=reset_db,
    )


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


class Handler(BaseHTTPRequestHandler):
    pipeline: Pipeline
    wechat: WeChatAdapter | None = None
    identity: IdentityService | None = None
    delivery_audit: DeliveryAuditService | None = None
    auth_required: bool = False
    session_cookie_name: str = "goal_session"
    session_cookie_secure: bool = False
    session_ttl_seconds: int = 86400
    internal_api_token: str = ""

    def log_message(self, fmt: str, *args) -> None:
        print(f"[http] {self.address_string()} {fmt % args}")

    def _json(
        self,
        status: int,
        payload: dict,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _text(
        self, status: int, body: str, content_type: str = "text/plain; charset=utf-8"
    ) -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _xml(self, status: int, body: str) -> None:
        self._text(status, body, "application/xml; charset=utf-8")

    def _raw_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _body(self) -> dict:
        raw = self._raw_body()
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _cookie_token(self) -> str | None:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return None
        cookies = SimpleCookie()
        try:
            cookies.load(raw)
        except Exception:
            return None
        morsel = cookies.get(self.session_cookie_name)
        return morsel.value if morsel else None

    def _session(self):
        identity = getattr(self, "identity", None)
        if identity is None:
            return None
        return identity.authenticate(self._cookie_token())

    def _actor_user_id(
        self,
        *,
        fallback: str = "demo-user",
    ) -> str:
        session = self._session()
        if session is not None:
            return session.user_id
        if self.auth_required:
            raise PermissionError("需要先登录")
        return fallback

    def _session_cookie(self, token: str) -> str:
        parts = [
            f"{self.session_cookie_name}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={self.session_ttl_seconds}",
        ]
        if self.session_cookie_secure:
            parts.append("Secure")
        return "; ".join(parts)

    def _clear_session_cookie(self) -> str:
        parts = [
            f"{self.session_cookie_name}=",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            "Max-Age=0",
        ]
        if self.session_cookie_secure:
            parts.append("Secure")
        return "; ".join(parts)

    def _internal_token_ok(self) -> bool:
        expected = getattr(self, "internal_api_token", "")
        if not expected:
            return False
        supplied = self.headers.get("X-Internal-Token", "")
        return hmac.compare_digest(expected, supplied)

    def _serve_web(
        self,
        name: str,
        *,
        content_type: str = "text/html; charset=utf-8",
    ) -> None:
        body = (WEB_ROOT / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _wechat_signature_ok(self, query: dict[str, list[str]]) -> bool:
        adapter = getattr(self, "wechat", None)
        if adapter is None or not adapter.configured:
            return False
        return adapter.verify_signature(
            signature=(query.get("signature") or [""])[0],
            timestamp=(query.get("timestamp") or [""])[0],
            nonce=(query.get("nonce") or [""])[0],
        )

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        fallback_user_id = (query.get("user_id") or ["demo-user"])[0]

        if parsed.path == "/":
            self._serve_web("index.html")
            return
        if parsed.path == "/connected":
            self._serve_web("connected.html")
            return
        if parsed.path == "/assets/backend-bridge.js":
            self._serve_web(
                "backend-bridge.js",
                content_type="application/javascript; charset=utf-8",
            )
            return
        if parsed.path == "/login":
            self._serve_web("login.html")
            return
        if parsed.path in {"/health", "/api/health"}:
            self._json(200, {"ok": True, "status": "healthy"})
            return
        if parsed.path == "/api/v1/session":
            session = self._session()
            if session is None and self.auth_required:
                self._json(401, {"code": "UNAUTHORIZED", "message": "需要先登录"})
                return
            self._json(
                200,
                {
                    "code": "OK",
                    "data": {
                        "authenticated": session is not None,
                        "user_id": (
                            session.user_id if session is not None else "demo-user"
                        ),
                        "channel": session.channel if session is not None else "h5",
                        "expires_at": (
                            session.expires_at if session is not None else None
                        ),
                    },
                },
            )
            return
        if parsed.path == "/wechat/callback":
            adapter = getattr(self, "wechat", None)
            if adapter is None or not adapter.configured:
                self._text(503, "wechat token is not configured")
                return
            if not self._wechat_signature_ok(query):
                self._text(403, "invalid signature")
                return
            self._text(200, (query.get("echostr") or [""])[0])
            return
        try:
            user_id = self._actor_user_id(fallback=fallback_user_id)
        except PermissionError as exc:
            self._json(401, {"code": "UNAUTHORIZED", "message": str(exc)})
            return
        if parsed.path in {"/api/v1/tasks", "/api/today"}:
            date = (query.get("date") or [None])[0]
            tasks = self.pipeline.tasks(user_id=user_id, date=date)
            self._json(
                200,
                {
                    "code": "OK",
                    "message": "",
                    "request_id": str(uuid4()),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "data": {"tasks": tasks},
                },
            )
            return
        if parsed.path == "/api/v1/deliveries":
            audit = getattr(self, "delivery_audit", None)
            if audit is None:
                self._json(503, {"code": "UNAVAILABLE", "message": "发送证据未配置"})
                return
            delivery_id = (query.get("delivery_id") or [None])[0]
            try:
                limit = int((query.get("limit") or ["100"])[0])
            except ValueError:
                self._json(
                    400,
                    {"code": "VALIDATION_ERROR", "message": "limit 须为整数"},
                )
                return
            attempts = audit.list_attempts(
                user_id=user_id,
                delivery_id=delivery_id,
                limit=limit,
            )
            self._json(200, {"code": "OK", "data": {"attempts": attempts}})
            return
        if parsed.path == "/api/v1/events":
            status = (query.get("parse_status") or [None])[0]
            if status == "failed":
                events = self.pipeline.failed_events(user_id=user_id)
            else:
                events = []
            self._json(
                200,
                {
                    "code": "OK",
                    "message": "",
                    "request_id": str(uuid4()),
                    "data": {"events": events},
                },
            )
            return
        match = re.fullmatch(r"/api/v1/events/([^/]+)", parsed.path)
        if not match:
            match = re.fullmatch(r"/api/utterances/([^/]+)", parsed.path)
        if match:
            event = self.pipeline.event(event_id=match.group(1), user_id=user_id)
            if not event:
                self._json(404, {"code": "NOT_FOUND", "message": "event not found"})
            else:
                self._json(200, {"code": "OK", "data": event})
            return
        self._json(404, {"code": "NOT_FOUND", "message": "not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/wechat/callback":
            query = parse_qs(parsed.query)
            adapter = getattr(self, "wechat", None)
            if adapter is None or not adapter.configured:
                self._text(503, "wechat token is not configured")
                return
            if not self._wechat_signature_ok(query):
                self._text(403, "invalid signature")
                return
            raw = self._raw_body()
            self._xml(200, adapter.handle_post(raw))
            return
        try:
            body = self._body()
            if parsed.path == "/api/v1/session/exchange":
                identity = getattr(self, "identity", None)
                if identity is None:
                    self._json(
                        503,
                        {"code": "UNAVAILABLE", "message": "身份服务未配置"},
                    )
                    return
                exchanged = identity.exchange_login_token(
                    str(body["token"]),
                    session_ttl_seconds=self.session_ttl_seconds,
                )
                self._json(
                    200,
                    {
                        "code": "OK",
                        "data": {
                            "user_id": exchanged["user_id"],
                            "channel": exchanged["channel"],
                            "expires_at": exchanged["expires_at"],
                        },
                    },
                    headers={
                        "Set-Cookie": self._session_cookie(
                            exchanged["session_token"]
                        )
                    },
                )
                return
            if parsed.path == "/api/v1/session/logout":
                identity = getattr(self, "identity", None)
                if identity is not None:
                    identity.revoke_session(self._cookie_token())
                self._json(
                    200,
                    {"code": "OK", "data": {"authenticated": False}},
                    headers={"Set-Cookie": self._clear_session_cookie()},
                )
                return
            if parsed.path == "/internal/v1/identities/resolve":
                if not self._internal_token_ok():
                    self._json(
                        401,
                        {"code": "UNAUTHORIZED", "message": "内部令牌无效"},
                    )
                    return
                identity = getattr(self, "identity", None)
                if identity is None:
                    self._json(
                        503,
                        {"code": "UNAVAILABLE", "message": "身份服务未配置"},
                    )
                    return
                resolved = identity.resolve_or_create(
                    channel=str(body["channel"]),
                    external_id=str(body["external_id"]),
                )
                self._json(200, {"code": "OK", "data": resolved})
                return
            if parsed.path in {"/api/v1/turns", "/api/utterances"}:
                user_id = self._actor_user_id(
                    fallback=str(body.get("user_id") or "demo-user")
                )
                source_message_id = body.get("source_message_id")
                if (
                    not isinstance(source_message_id, str)
                    or not source_message_id.strip()
                ):
                    raise ValueError("source_message_id 不能为空")
                payload = self.pipeline.run_turn(
                    user_id=user_id,
                    source=str(body.get("source") or "h5"),
                    source_message_id=source_message_id,
                    content=str(body["content"]),
                    request_id=body.get("request_id"),
                )
                self._json(200, payload)
                return
            if parsed.path == "/api/v1/corrections":
                user_id = self._actor_user_id(
                    fallback=str(body.get("user_id") or "demo-user")
                )
                source_message_id = body.get("source_message_id")
                if (
                    not isinstance(source_message_id, str)
                    or not source_message_id.strip()
                ):
                    raise ValueError("source_message_id 不能为空")
                payload = self.pipeline.correct(
                    user_id=user_id,
                    source=str(body.get("source") or "h5"),
                    source_message_id=source_message_id,
                    target_record_id=str(body["target_record_id"]),
                    content=str(body.get("content") or "用户纠正"),
                    changes=body.get("changes") or {},
                    request_id=body.get("request_id"),
                )
                self._json(200, payload)
                return
            self._json(404, {"code": "NOT_FOUND", "message": "not found"})
        except KeyError as exc:
            self._json(
                400,
                {"code": "VALIDATION_ERROR", "message": f"missing field: {exc}"},
            )
        except PermissionError as exc:
            self._json(401, {"code": "UNAUTHORIZED", "message": str(exc)})
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(400, {"code": "VALIDATION_ERROR", "message": str(exc)})
        except LookupError as exc:
            self._json(404, {"code": "NOT_FOUND", "message": str(exc)})
        except Exception as exc:
            self._json(500, {"code": "INTERNAL_ERROR", "message": str(exc)})

    def do_PATCH(self) -> None:
        """Compatibility alias for the previous H5 revoke endpoint."""
        match = re.fullmatch(r"/api/records/([^/]+)", urlparse(self.path).path)
        if not match:
            self._json(404, {"code": "NOT_FOUND", "message": "not found"})
            return
        try:
            body = self._body()
            user_id = self._actor_user_id(
                fallback=str(body.get("user_id") or "demo-user")
            )
            payload = self.pipeline.correct(
                user_id=user_id,
                source="h5",
                source_message_id=str(body.get("source_message_id") or uuid4()),
                target_record_id=match.group(1),
                content=str(body.get("content") or "用户撤销"),
                changes=body.get("changes") or {"status": "revoked"},
            )
            self._json(200, payload)
        except PermissionError as exc:
            self._json(401, {"code": "UNAUTHORIZED", "message": str(exc)})
        except Exception as exc:
            self._json(400, {"code": "VALIDATION_ERROR", "message": str(exc)})


def demo(db_path: str) -> None:
    pipeline = make_pipeline(db_path, reset_db=True)
    result = pipeline.run_turn(
        user_id="U-DEMO-001",
        source="h5",
        source_message_id=f"demo-{uuid4()}",
        content="今天背完单词了，论文开头也改了，跟朋友聊完没那么焦虑了。",
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("\nTASKS:")
    print(
        json.dumps(
            pipeline.tasks(user_id="U-DEMO-001"),
            ensure_ascii=False,
            indent=2,
        )
    )
    print("\nEVENT:")
    print(
        json.dumps(
            pipeline.event(
                event_id=result["data"]["event_id"], user_id="U-DEMO-001"
            ),
            ensure_ascii=False,
            indent=2,
        )
    )


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument(
        "--reset-db",
        action="store_true",
        help="Reset the SQLite database before starting the server.",
    )
    parser.add_argument(
        "--db", default=os.environ.get("SQLITE_PATH", str(DEFAULT_DB))
    )
    args = parser.parse_args()
    if args.demo:
        demo(args.db)
        return
    Handler.pipeline = make_pipeline(args.db, reset_db=args.reset_db)
    identity_db = Database(args.db)
    Handler.identity = IdentityService(identity_db)
    Handler.delivery_audit = DeliveryAuditService(identity_db)
    Handler.auth_required = _env_bool("AUTH_REQUIRED", False)
    Handler.session_cookie_name = os.environ.get(
        "SESSION_COOKIE_NAME", "goal_session"
    )
    Handler.session_cookie_secure = _env_bool("SESSION_COOKIE_SECURE", False)
    Handler.session_ttl_seconds = int(
        os.environ.get("SESSION_TTL_SECONDS", "86400")
    )
    Handler.internal_api_token = os.environ.get("INTERNAL_API_TOKEN", "")
    wechat_sender = None
    wechat_app_id = os.environ.get("WECHAT_APP_ID", "")
    wechat_app_secret = os.environ.get("WECHAT_APP_SECRET", "")
    if wechat_app_id and wechat_app_secret:
        wechat_sender = WeChatSender(
            client=WeChatApiClient(
                app_id=wechat_app_id,
                app_secret=wechat_app_secret,
                api_base=os.environ.get(
                    "WECHAT_API_BASE", "https://api.weixin.qq.com"
                ),
            ),
            identities=Handler.identity,
            audit=Handler.delivery_audit,
        )
    Handler.wechat = WeChatAdapter(
        Handler.pipeline,
        token=os.environ.get("WECHAT_TOKEN", ""),
        identity=Handler.identity,
        public_base_url=os.environ.get("PUBLIC_BASE_URL", ""),
        login_ttl_seconds=int(
            os.environ.get("LOGIN_TOKEN_TTL_SECONDS", "300")
        ),
        async_turns=(
            _env_bool("WECHAT_ASYNC_TURNS", False)
            and wechat_sender is not None
        ),
        sender=wechat_sender,
    )
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Serving MVP at http://{args.host}:{args.port}")
    server.serve_forever()


if __name__ == "__main__":
    main()

