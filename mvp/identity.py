from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable
from uuid import uuid4

from .data_migrations import migrate
from .db import Database


LOGIN_TOKEN_BYTES = 32
SESSION_TOKEN_BYTES = 32


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(value: datetime) -> str:
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _external_user_id(channel: str, external_id: str) -> str:
    digest = hashlib.sha256(f"{channel}\n{external_id}".encode("utf-8")).hexdigest()
    return f"U-{digest[:20]}"


def _require_text(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 不能为空")
    return value.strip()


@dataclass(frozen=True)
class SessionPrincipal:
    user_id: str
    channel: str
    expires_at: str


class IdentityService:
    """C-owned persistence for channel identities, login tokens and sessions.

    A may call this service, but A must not access its SQLite tables directly.
    """

    def __init__(
        self,
        db: Database,
        *,
        clock: Callable[[], datetime] = _now,
    ):
        self.db = db
        self.clock = clock
        migrate(db)

    def resolve_or_create(self, *, channel: str, external_id: str) -> dict:
        channel = _require_text("channel", channel)
        external_id = _require_text("external_id", external_id)
        if channel not in {"h5", "wechat"}:
            raise ValueError("channel 只支持 h5 或 wechat")
        now = _stamp(self.clock())
        user_id = _external_user_id(channel, external_id)
        with self.db.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                """
                SELECT user_id, created_at, updated_at
                FROM channel_identities
                WHERE channel = ? AND external_id = ?
                """,
                (channel, external_id),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO channel_identities
                        (channel, external_id, user_id, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(channel, external_id) DO NOTHING
                    """,
                    (channel, external_id, user_id, now, now),
                )
                existing = conn.execute(
                    """
                    SELECT user_id, created_at, updated_at
                    FROM channel_identities
                    WHERE channel = ? AND external_id = ?
                    """,
                    (channel, external_id),
                ).fetchone()
            return {
                "channel": channel,
                "external_id": external_id,
                "user_id": existing["user_id"],
                "created_at": existing["created_at"],
                "updated_at": existing["updated_at"],
            }

    def external_id_for(self, *, channel: str, user_id: str) -> str | None:
        channel = _require_text("channel", channel)
        user_id = _require_text("user_id", user_id)
        with self.db.session() as conn:
            row = conn.execute(
                """
                SELECT external_id FROM channel_identities
                WHERE channel = ? AND user_id = ?
                """,
                (channel, user_id),
            ).fetchone()
        return row["external_id"] if row else None

    def issue_login_token(
        self,
        *,
        user_id: str,
        channel: str = "wechat",
        ttl_seconds: int = 300,
    ) -> dict:
        user_id = _require_text("user_id", user_id)
        channel = _require_text("channel", channel)
        if type(ttl_seconds) is not int or not 30 <= ttl_seconds <= 3600:
            raise ValueError("登录令牌有效期须在 30 秒至 1 小时之间")
        raw_token = secrets.token_urlsafe(LOGIN_TOKEN_BYTES)
        now = self.clock()
        expires_at = _stamp(now + timedelta(seconds=ttl_seconds))
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO login_tokens
                    (token_hash, user_id, channel, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (_token_hash(raw_token), user_id, channel, expires_at, _stamp(now)),
            )
        return {
            "token": raw_token,
            "user_id": user_id,
            "channel": channel,
            "expires_at": expires_at,
        }

    def exchange_login_token(
        self,
        token: str,
        *,
        session_ttl_seconds: int = 86400,
    ) -> dict:
        token = _require_text("token", token)
        if type(session_ttl_seconds) is not int or not 300 <= session_ttl_seconds <= 604800:
            raise ValueError("会话有效期须在 5 分钟至 7 天之间")
        now = self.clock()
        stamp = _stamp(now)
        token_hash = _token_hash(token)
        session_token = secrets.token_urlsafe(SESSION_TOKEN_BYTES)
        expires_at = _stamp(now + timedelta(seconds=session_ttl_seconds))
        with self.db.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT token_hash, user_id, channel, expires_at, used_at
                FROM login_tokens WHERE token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if row is None:
                raise ValueError("登录令牌无效")
            if row["used_at"] is not None:
                raise ValueError("登录令牌已经使用")
            if row["expires_at"] <= stamp:
                raise ValueError("登录令牌已经过期")
            updated = conn.execute(
                """
                UPDATE login_tokens SET used_at = ?
                WHERE token_hash = ? AND used_at IS NULL
                """,
                (stamp, token_hash),
            )
            if updated.rowcount != 1:
                raise ValueError("登录令牌已经使用")
            conn.execute(
                """
                INSERT INTO auth_sessions
                    (session_hash, user_id, channel, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (_token_hash(session_token), row["user_id"], row["channel"], expires_at, stamp),
            )
        return {
            "session_token": session_token,
            "user_id": row["user_id"],
            "channel": row["channel"],
            "expires_at": expires_at,
        }

    def authenticate(self, session_token: str | None) -> SessionPrincipal | None:
        if not session_token:
            return None
        stamp = _stamp(self.clock())
        with self.db.session() as conn:
            row = conn.execute(
                """
                SELECT user_id, channel, expires_at, revoked_at
                FROM auth_sessions WHERE session_hash = ?
                """,
                (_token_hash(session_token),),
            ).fetchone()
        if row is None or row["revoked_at"] is not None or row["expires_at"] <= stamp:
            return None
        return SessionPrincipal(
            user_id=row["user_id"],
            channel=row["channel"],
            expires_at=row["expires_at"],
        )

    def revoke_session(self, session_token: str | None) -> bool:
        if not session_token:
            return False
        with self.db.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                """
                UPDATE auth_sessions
                SET revoked_at = ?
                WHERE session_hash = ? AND revoked_at IS NULL
                """,
                (_stamp(self.clock()), _token_hash(session_token)),
            )
        return updated.rowcount == 1


class DeliveryAuditService:
    """C-owned detailed delivery evidence used by the A-layer sender."""

    def __init__(self, db: Database):
        self.db = db
        migrate(db)

    def record_attempt(
        self,
        *,
        user_id: str,
        external_id: str,
        delivery_id: str | None,
        chunk_index: int,
        text: str,
        status: str,
        platform_code: str | None = None,
        platform_response: dict | None = None,
        error_text: str | None = None,
    ) -> dict:
        user_id = _require_text("user_id", user_id)
        external_id = _require_text("external_id", external_id)
        text = _require_text("text", text)
        if type(chunk_index) is not int or chunk_index < 0:
            raise ValueError("chunk_index 须为非负整数")
        if status not in {"sent", "retryable", "failed", "unknown"}:
            raise ValueError("发送状态无效")
        attempt_id = str(uuid4())
        created_at = _stamp(_now())
        response_json = (
            json.dumps(platform_response, ensure_ascii=False, allow_nan=False)
            if platform_response is not None
            else None
        )
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO channel_delivery_attempts
                    (attempt_id, user_id, channel, external_id, delivery_id,
                     chunk_index, text, status, platform_code,
                     platform_response_json, error_text, created_at)
                VALUES (?, ?, 'wechat', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    user_id,
                    external_id,
                    delivery_id,
                    chunk_index,
                    text,
                    status,
                    platform_code,
                    response_json,
                    error_text,
                    created_at,
                ),
            )
            row = conn.execute(
                """
                SELECT attempt_id, user_id, channel, external_id, delivery_id,
                       chunk_index, text, status, platform_code,
                       platform_response_json, error_text, created_at
                FROM channel_delivery_attempts WHERE attempt_id = ?
                """,
                (attempt_id,),
            ).fetchone()
        return dict(row)

    def list_attempts(
        self,
        *,
        user_id: str,
        delivery_id: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        user_id = _require_text("user_id", user_id)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit 须在 1 至 1000 之间")
        sql = """
            SELECT attempt_id, user_id, channel, external_id, delivery_id,
                   chunk_index, text, status, platform_code,
                   platform_response_json, error_text, created_at
            FROM channel_delivery_attempts
            WHERE user_id = ?
        """
        args: list[object] = [user_id]
        if delivery_id is not None:
            sql += " AND delivery_id = ?"
            args.append(delivery_id)
        sql += " ORDER BY created_at, rowid LIMIT ?"
        args.append(limit)
        with self.db.session() as conn:
            return [dict(row) for row in conn.execute(sql, args)]
