from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone


BUSINESS_TIMEZONE = timezone(timedelta(hours=8))
ALLOWED_STATUSES = {
    "task": {"pending", "in_progress", "done", "cancelled", "revoked"},
    "daily_task": {"pending", "done", "cancelled", "revoked"},
    "task_progress": {"active", "revoked"},
}


def require_text(field: str, value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 须为非空字符串")


def business_today() -> date:
    return datetime.now(BUSINESS_TIMEZONE).date()


def validate_task_state(kind: object, status: object) -> None:
    if not isinstance(kind, str) or kind not in ALLOWED_STATUSES:
        raise ValueError("事项类型无效")
    if not isinstance(status, str) or status not in ALLOWED_STATUSES[kind]:
        raise ValueError("当前事项类型不支持此状态")


def validate_task_date(value: object) -> None:
    if value is None:
        return
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            date.fromisoformat(value)
            return
        except ValueError:
            pass
    raise ValueError("发生日期须为有效的 YYYY-MM-DD")


def validate_task_timestamp(field: str, value: object) -> None:
    if value is None:
        return
    if isinstance(value, str):
        match = re.fullmatch(
            r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:[0-5]\d)",
            value.upper(),
        )
        try:
            if match:
                # 只校验日历、时刻和偏移，保留调用方提供的小数秒精度。
                datetime.fromisoformat(match[1] + match[2].replace("Z", "+00:00"))
                return
        except ValueError:
            pass
    raise ValueError(f"{field} 须为含时区的有效 RFC3339 时间")
