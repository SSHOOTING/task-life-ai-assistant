# 队员①：渠道、身份、真实发送与部署

本文对应新的队员①分工：页面联网、公众号入口、身份与会话、真实消息发送、发送证据和线上部署。

## 模块边界

```mermaid
flowchart LR
    U[用户] --> H5[五栏 H5 页面]
    U --> WX[微信公众号]
    H5 --> A[渠道适配层]
    WX --> A
    A --> B[中控 / 对话流程]
    B --> C[任务解析与任务数据库]
    C --> R[(提醒计划)]
    R --> D[队员①发送适配器]
    D --> WXAPI[微信客服消息接口]
    D --> E[(发送尝试证据)]
```

队员①不直接解析任务，也不直接写任务表。身份、会话和发送证据通过 C 层服务保存；渠道层只调用服务接口。

## 已实现能力

| 能力 | 入口 | 说明 |
|---|---|---|
| H5 会话读取 | `GET /api/v1/session` | 返回当前内部用户或本地演示身份 |
| 一次性令牌兑换 | `POST /api/v1/session/exchange` | 兑换成功后只通过 HttpOnly Cookie 返回会话 |
| 退出登录 | `POST /api/v1/session/logout` | 撤销当前会话 |
| 公众号身份映射 | 公众号回调内部调用 | OpenID 转稳定内部 `user_id`，不把 OpenID 当业务用户 |
| 公众号登录链接 | 公众号文字/语音回执 | 配置 `PUBLIC_BASE_URL` 后附带一次性网页登录链接 |
| 5 秒快速确认 | 公众号文字/语音回调 | 先保存原话并立即回执；解析、教练和最终回复在进程内后台完成 |
| 内部身份接口 | `POST /internal/v1/identities/resolve` | 需要 `X-Internal-Token` |
| 微信发送适配器 | `mvp.wechat_sender` | 获取 access token、分段、客服消息发送、错误归一 |
| 发送证据 | `GET /api/v1/deliveries` | 查询实际发送文本、平台返回、错误和每次尝试 |
| 提醒投递入口 | `python -m mvp.dispatch_reminders` | 从队员②提醒队列领取到期投递并调用真实发送 |

## 本地运行

```powershell
$env:LLM_MODE = "mock"
$env:WECHAT_TOKEN = "local-random-token"
$env:PUBLIC_BASE_URL = "http://127.0.0.1:18765"
$env:INTERNAL_API_TOKEN = "local-internal-token"
$env:WECHAT_ASYNC_TURNS = "1"
python -m mvp.app --port 18765
```

打开 `http://127.0.0.1:18765`。本地默认不强制登录；要在部署环境验证真实身份，设置：

```powershell
$env:AUTH_REQUIRED = "1"
$env:SESSION_COOKIE_SECURE = "1"
```

使用 `SESSION_COOKIE_SECURE=1` 时页面必须通过 HTTPS 打开。

## 一次性登录流程

```mermaid
sequenceDiagram
    participant U as 用户
    participant WX as 公众号
    participant A as 渠道适配层
    participant C as 身份与会话存储
    participant H5 as 网页

    U->>WX: 发文字或语音
    WX->>A: 回调 XML，含 OpenID
    A->>C: OpenID 映射为内部 user_id
    A->>C: 签发一次性登录令牌
    A-->>WX: 回执 + /login?token=...
    U->>H5: 打开一次性链接
    H5->>A: POST /api/v1/session/exchange
    A->>C: 校验并消费令牌，创建会话
    A-->>H5: HttpOnly 会话 Cookie
```

令牌过期、已使用和无效都会返回 400；不会创建会话。

## 真实发送配置

真实发送由部署环境提供：

```powershell
$env:WECHAT_APP_ID = "<测试号或正式服务号 AppID>"
$env:WECHAT_APP_SECRET = "<只在部署环境注入>"
$env:SQLITE_PATH = "C:\GoalOfOurs\data\mvp.db"
python -m mvp.dispatch_reminders --limit 20
```

建议由计划任务每 30～60 秒调用一次。队员②的提醒服务负责领取、重试、过期和任务状态联动；队员①只实现平台发送，并把每次尝试写进发送证据表。

微信错误处理口径：

- 平台明确返回不可发送原因：`failed`；
- 发送前临时网络或系统繁忙：`retryable`；
- 请求可能已到平台但未拿到响应：`failed`，错误码记录为未知，不能自动重复发送；
- 已经发出一部分分段后失败：整体失败，避免自动重发造成重复消息。

快速确认只在配置了真实发送能力时启用：`WECHAT_APP_ID`、`WECHAT_APP_SECRET` 和 `WECHAT_ASYNC_TURNS=1` 同时存在。后台任务仍运行在当前 Python 进程内；如果进程在“已确认、未发送”之间崩溃，需要下一阶段用持久任务队列补齐恢复。

## 真实公众号联调前置

| 项目 | 要求 | 当前状态 |
|---|---|---|
| 公众号测试号 | 可获得测试 OpenID，能配置回调 URL | 需要账号持有人完成 |
| 公网 HTTPS | 微信平台可访问 `/wechat/callback` | 需要部署环境提供 |
| 明文模式 | 当前代码支持明文 XML 与签名校验 | 优先用于测试号 |
| 安全模式 | AES 解密和加密回复尚未实现 | 若测试号强制安全模式，需要追加开发 |
| 服务器配置 | `WECHAT_TOKEN`、AppID、AppSecret 在部署环境注入 | 不提交仓库 |
| 客服消息 | 需要用户近期互动窗口和接口权限 | 真实发送时验证 |

## 页面边界

主页面已切换为组长制作的“小日子”五栏 H5：待办、习惯、聊天、日记、经验本。颜色、插画、字体、对话框和移动端布局沿用原型，不重新设计。

当前连接范围：

- “待办”页从本地后端读取真实 `tasks`；
- “聊天”输入通过 `/api/v1/turns` 真实保存，并把固定回执写回对话；
- 其他栏目暂时保留原型交互与示例数据；
- 侧栏明确显示“本地后端已连接；待办为真实事项，其他栏目仍为原型数据”；
- 简化版真实接口页面保留在 `/connected`，用于接口排障。

## 验收命令

```powershell
$env:LLM_MODE = "mock"
python -m compileall -q mvp ci
python -m unittest discover -s mvp/tests -v
python -m unittest discover -s tests/acceptance -v
```

队员①相关专项测试：

```powershell
python -m unittest mvp.tests.test_identity mvp.tests.test_session_api mvp.tests.test_wechat_identity mvp.tests.test_wechat_sender -v
```

## 2026-12-11 本地验收证据

- MVP 回归：34 项通过。
- P0 验收：41 项中 4 项通过、10 项 skip、0 项失败。
- 本地强制登录 E2E：一次性令牌兑换成功；`POST /api/v1/turns` 返回 `recorded`；查询得到 2 条任务；缺少 `source_message_id` 返回 400。
- 发布包构建：49 个文件，SHA-256 `31bb9da810259c597c0d4bce7d69788eb10ec5f8fbda89f8b4174b2906ebced3`。

以上只证明本地代码与接口链路，不代表真实公众号、公网 HTTPS 或微信客服消息已通过真机验收。
