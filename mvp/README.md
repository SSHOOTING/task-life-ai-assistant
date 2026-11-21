# MVP per MVP_SPEC_v1.0

This implementation follows the two-table baseline in `../docs/MVP_SPEC_v1.0.docx`:

- `raw_events`: append-only user content, event type, parse status, parse result, and cached response;
- `tasks`: current task state for `task`, `task_progress`, and `daily_task`;
- life reflection stays in the raw utterance and does not create a task row;
- corrections are appended as `raw_events(event_type='correction')`, not a third table.

## Run

```powershell
python -m mvp.app --demo
python -m unittest discover -s mvp/tests -v
python -m mvp.app --port 18765
```

Open <http://127.0.0.1:18765>. `--demo` resets the local database so stale
schema and old records cannot affect a demo run. The HTTP server keeps its
database by default; pass `--reset-db` only when an explicit reset is intended.

To exercise task management in mock mode, submit `待办：准备开题材料` or
`补记昨天的进展：开题材料已完成初稿` through the current input page.
`POST /api/v1/corrections` updates the existing record using its `record_id`
as `target_record_id`, for example `changes: {"status": "done"}` for a task or
`changes: {"due_at": null}` to clear an unconfirmed deadline. Reuse the same
`source_message_id` when retrying the same correction. The correction's event
stores the changed fields before and after the update and points to the source
utterance. Dates are grouped by Asia/Shanghai; event timestamps use UTC.

Use the [task-management integration examples](../contracts/task-management.md)
for project trees, dependencies, handoff, rework, and history. The demo page still
uses the basic daily list. Project details and the correction history are available
from the existing task API using the optional `project_id` or `record_id` selector.

## Local WeChat mock

Set a local-only random verification token before starting the service:

```powershell
$env:WECHAT_TOKEN = "<local random value>"
python -m mvp.app --port 18765
```

The mock adapter exposes `GET/POST /wechat/callback`, parses plaintext text,
voice `Recognition`, and the `TODAY` menu event, then maps `FromUserName` and
`MsgId` to the existing `user_id` and `source_message_id`. It reuses the
existing pipeline and idempotency behavior. See
[`../docs/wechat-integration.md`](../docs/wechat-integration.md) for local requests, real
account prerequisites, secret handling, and platform risks.

## LLM configuration

The key is read only from `OPENCODE_API_KEY`. It is never stored in this repo,
written to logs, or returned in API errors.

```powershell
$env:LLM_MODE = "opencode"
$env:OPENCODE_GO_MODEL = "hy4-flash-free"
$env:OPENCODE_GO_FALLBACK_MODEL = "longcat-2.5-free"
python -m mvp.app --demo
```

The C parser prompt explicitly describes its own module boundary and the
boundaries of A (channel/UI), B (orchestration/coach), and C (parsing/data).
It returns exactly:

```json
{"records": [], "clarification": null}
```

The B coach prompt is separate. It can only produce advice text; it cannot write
tasks. If the coach fails, the fixed receipt and task write remain valid.

