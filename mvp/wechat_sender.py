from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from .identity import DeliveryAuditService, IdentityService
from .reminders import SendResult


DEFAULT_API_BASE = "https://api.weixin.qq.com"
MAX_TEXT_BYTES = 1800
TOKEN_INVALID_CODES = {40001, 40014, 42001}
RETRYABLE_CODES = {-1, 40001, 40014, 42001, 45009}


class WeChatPlatformError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str | int | None = None,
        response: dict | None = None,
        may_have_sent: bool = False,
    ):
        super().__init__(message)
        self.code = code
        self.response = response
        self.may_have_sent = may_have_sent


class WeChatApiClient:
    """Minimal WeChat server API client used by member one's send adapter."""

    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        api_base: str = DEFAULT_API_BASE,
        opener: urllib.request.OpenerDirector | None = None,
        clock: Callable[[], float] = time.time,
    ):
        if not app_id or not app_secret:
            raise ValueError("公众号 AppID 和 AppSecret 必须配置")
        self.app_id = app_id
        self.app_secret = app_secret
        self.api_base = api_base.rstrip("/")
        self.opener = opener or urllib.request.build_opener()
        self.clock = clock
        self._access_token: str | None = None
        self._token_expires_at = 0.0

    def access_token(self, *, force_refresh: bool = False) -> str:
        now = self.clock()
        if (
            not force_refresh
            and self._access_token
            and now < self._token_expires_at
        ):
            return self._access_token
        query = urllib.parse.urlencode(
            {
                "grant_type": "client_credential",
                "appid": self.app_id,
                "secret": self.app_secret,
            }
        )
        response = self._request_json(
            "GET", f"{self.api_base}/cgi-bin/token?{query}"
        )
        token = response.get("access_token")
        expires_in = response.get("expires_in")
        if not isinstance(token, str) or not token:
            raise WeChatPlatformError(
                "获取公众号 access_token 失败",
                code=response.get("errcode"),
                response=response,
            )
        if type(expires_in) is not int or expires_in <= 0:
            expires_in = 7200
        self._access_token = token
        self._token_expires_at = now + max(60, expires_in - 60)
        return token

    def send_text(self, *, open_id: str, text: str) -> dict:
        if not open_id or not text:
            raise ValueError("open_id 和 text 不能为空")
        token = self.access_token()
        response = self._send_text_once(token=token, open_id=open_id, text=text)
        code = response.get("errcode")
        if code in TOKEN_INVALID_CODES:
            token = self.access_token(force_refresh=True)
            response = self._send_text_once(token=token, open_id=open_id, text=text)
            code = response.get("errcode")
        if code not in (None, 0):
            raise WeChatPlatformError(
                "公众号客服消息发送失败",
                code=code,
                response=response,
                may_have_sent=False,
            )
        return response

    def _send_text_once(self, *, token: str, open_id: str, text: str) -> dict:
        query = urllib.parse.urlencode({"access_token": token})
        payload = {
            "touser": open_id,
            "msgtype": "text",
            "text": {"content": text},
        }
        return self._request_json(
            "POST",
            f"{self.api_base}/cgi-bin/message/custom/send?{query}",
            payload,
        )

    def _request_json(
        self, method: str, url: str, payload: dict | None = None
    ) -> dict:
        body = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None
        )
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method=method,
        )
        try:
            with self.opener.open(request, timeout=20) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:1000]
            raise WeChatPlatformError(
                f"公众号接口 HTTP {exc.code}: {detail}",
                code=exc.code,
                may_have_sent=method == "POST",
            ) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise WeChatPlatformError(
                f"公众号接口网络失败: {exc}",
                may_have_sent=method == "POST",
            ) from exc
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise WeChatPlatformError(
                "公众号接口返回非 JSON",
                may_have_sent=method == "POST",
            ) from exc
        if not isinstance(parsed, dict):
            raise WeChatPlatformError(
                "公众号接口返回格式错误",
                may_have_sent=method == "POST",
            )
        return parsed


def split_text_by_utf8(text: str, *, max_bytes: int = MAX_TEXT_BYTES) -> list[str]:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("发送文本不能为空")
    if type(max_bytes) is not int or max_bytes < 64:
        raise ValueError("max_bytes 至少为 64")
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for char in text:
        encoded_size = len(char.encode("utf-8"))
        if current and size + encoded_size > max_bytes:
            chunks.append("".join(current))
            current = []
            size = 0
        current.append(char)
        size += encoded_size
    if current:
        chunks.append("".join(current))
    if len(chunks) == 1:
        return chunks
    formatted: list[str] = []
    for index, chunk in enumerate(chunks, start=1):
        prefix = f"({index}/{len(chunks)}) "
        while chunk and len((prefix + chunk).encode("utf-8")) > max_bytes:
            chunk = chunk[:-1]
        if not chunk:
            raise ValueError("单条文本无法装入微信消息")
        formatted.append(prefix + chunk)
    return formatted


class WeChatSender:
    """A-layer adapter satisfying ReminderService.dispatch(sender)."""

    def __init__(
        self,
        *,
        client: WeChatApiClient,
        identities: IdentityService,
        audit: DeliveryAuditService | None = None,
        max_text_bytes: int = MAX_TEXT_BYTES,
    ):
        self.client = client
        self.identities = identities
        self.audit = audit
        self.max_text_bytes = max_text_bytes

    def send_text(
        self,
        *,
        user_id: str,
        text: str,
        delivery_id: str | None = None,
    ) -> SendResult:
        open_id = self.identities.external_id_for(
            channel="wechat", user_id=user_id
        )
        if open_id is None:
            return SendResult("failed", "IDENTITY_NOT_FOUND")
        chunks = split_text_by_utf8(text, max_bytes=self.max_text_bytes)
        sent_count = 0
        for index, chunk in enumerate(chunks):
            try:
                response = self.client.send_text(open_id=open_id, text=chunk)
            except WeChatPlatformError as exc:
                status = self._status_for_error(exc, sent_count=sent_count)
                code = str(exc.code) if exc.code is not None else "WECHAT_ERROR"
                self._audit(
                    user_id=user_id,
                    external_id=open_id,
                    delivery_id=delivery_id,
                    chunk_index=index,
                    text=chunk,
                    status=status,
                    platform_code=code,
                    platform_response=exc.response,
                    error_text=str(exc),
                )
                return SendResult(status, code[:64])
            self._audit(
                user_id=user_id,
                external_id=open_id,
                delivery_id=delivery_id,
                chunk_index=index,
                text=chunk,
                status="sent",
                platform_code="0",
                platform_response=response,
            )
            sent_count += 1
        return SendResult("sent", "SENT")

    def __call__(self, delivery: dict) -> SendResult:
        return self.send_text(
            user_id=str(delivery["user_id"]),
            text=str(delivery["text"]),
            delivery_id=str(delivery["delivery_id"]),
        )

    def _status_for_error(
        self, error: WeChatPlatformError, *, sent_count: int
    ) -> str:
        if sent_count > 0:
            return "failed"
        if error.may_have_sent:
            return "failed"
        try:
            code = int(error.code)
        except (TypeError, ValueError):
            code = None
        if code in RETRYABLE_CODES:
            return "retryable"
        return "failed"

    def _audit(
        self,
        *,
        user_id: str,
        external_id: str,
        delivery_id: str | None,
        chunk_index: int,
        text: str,
        status: str,
        platform_code: str | None,
        platform_response: dict | None,
        error_text: str | None = None,
    ) -> None:
        if self.audit is None:
            return
        self.audit.record_attempt(
            user_id=user_id,
            external_id=external_id,
            delivery_id=delivery_id,
            chunk_index=chunk_index,
            text=text,
            status=status,
            platform_code=platform_code,
            platform_response=platform_response,
            error_text=error_text,
        )
