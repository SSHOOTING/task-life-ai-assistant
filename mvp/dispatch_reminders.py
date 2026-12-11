from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .db import Database
from .identity import DeliveryAuditService, IdentityService
from .role_two import RoleTwoService
from .wechat_sender import WeChatApiClient, WeChatSender


ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "data" / "demo.db"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="扫描到期的提醒，并通过队员①的微信发送适配器投递。"
    )
    parser.add_argument(
        "--db", default=os.environ.get("SQLITE_PATH", str(DEFAULT_DB))
    )
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()

    app_id = os.environ.get("WECHAT_APP_ID", "")
    app_secret = os.environ.get("WECHAT_APP_SECRET", "")
    if not app_id or not app_secret:
        raise SystemExit(
            "缺少 WECHAT_APP_ID 或 WECHAT_APP_SECRET；"
            "真实发送必须先由部署环境注入。"
        )

    db = Database(args.db)
    identities = IdentityService(db)
    service = RoleTwoService(db)
    client = WeChatApiClient(app_id=app_id, app_secret=app_secret)
    sender = WeChatSender(
        client=client,
        identities=identities,
        audit=DeliveryAuditService(db),
    )
    results = service.reminders.dispatch(sender, limit=args.limit)
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
