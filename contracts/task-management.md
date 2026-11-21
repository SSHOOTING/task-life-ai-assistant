# 事项管理联调约定

沿用 `TurnRequest`、`ParserResult.records[].payload`、`POST /api/v1/corrections` 和 `GET /api/v1/tasks`。现有任务行和 SQLite 表结构可直接沿用，旧记录缺少以下字段时按空值处理。渠道可以继续读取原有字段。编排层继续调用原有 Pipeline，不需直接访问 SQLite。

## 事项扩展字段

| 字段 | 写入规则 |
|---|---|
| `parent_record_id` | 同一用户的一条普通任务。子事项和进展可以挂在它下面。 |
| `depends_on_record_ids` | 同一用户的普通任务编号数组。去重，禁止自指和循环。 |
| `assignee`、`follow_up_by`、`source_person` | 三个独立名称。本人执行用 `assignee: null` 或省略。外部执行的事项保留在项目详情，日常待办不计入。 |
| `trigger_condition`、`condition_met` | 条件原文和用户已确认满足的布尔值。改写条件时清除旧确认。 |
| `due_on`、`deadline_pending` | 仅知日期时用 `due_on`（`YYYY-MM-DD`），具体时刻沿用 `due_at`（RFC3339）。期限待定会清除两种有效期限，旧值保留在修改历史。 |
| `next_action_at`、`planned_start_at`、`planned_end_at` | RFC3339。用于下次处理和计划执行时段，分别存储。结束时间晚于开始时间。 |
| `paused` | 暂缓标志，基础状态仍沿用原枚举。 |
| `quadrant`、`category` | 用户明确选择的四象限（整数 1–4）和分类（`work`、`life`）。 |
| `closed_at` | 系统输出。普通任务进入完成或取消时保存，恢复时清除。 |

除 `parent_record_id` 外，上述字段仅用于 `kind=task`。使用 `changes.payload` 做部分更新。`null` 清除单个可选字段，依赖用空数组清空。`confidence`、`evidence` 等既有数据保留。切换事项类型时，普通任务专用字段清除并纳入历史。

解析器在同一次提交内可用 `item_ref` 给新事项起临时编号，用 `parent_ref` 和 `depends_on_refs` 建立关系（允许前向引用）。服务端解析为稳定 ID，临时编号不会写入任务元数据。引用已有事项使用 `parent_record_id` 或 `depends_on_record_ids`。无法唯一确定的关系由调用方澄清。模型不生成已有事项的编号，不通过此次录入改动旧事项的状态。

## 查询和纠正

- `GET /api/v1/tasks?user_id=…&project_id=…` 返回项目根和所有后代，包含外部执行的事项。可加 `date` 筛选同日记录。
- `GET /api/v1/tasks?user_id=…&record_id=…` 返回单条事项，以及 `data.history` 中按写入顺序排列的纠正快照。历史包含已运行旧版时保存的纠正事件。当时没有快照的旧事件以 `changes: null` 表示。
- 两种详情查询均返回原有任务字段，并附 `payload`（扩展信息）、`blocked_by`（尚未完成的前置编号）、`waiting_for_condition`。它们用于呈现状态，不会触发推送或改写任务状态。不存在或不属于当前用户的编号返回 404。
- 上级、依赖和进展都通过稳定编号关联。交接更新 `assignee`，返工可同时更新 `status: in_progress`、`content` 和期限。复用同一 `source_message_id` 重试不会重复写入。完成子事项或追加进展不会修改上级任务状态。

以下请求示例将既有步骤退回补充材料，并更新执行人和截止时刻。`target_record_id` 使用前次录入或项目查询返回的真实编号。

```json
{
  "user_id": "demo-user",
  "source": "h5",
  "source_message_id": "meeting-rework-01",
  "target_record_id": "已有步骤编号",
  "content": "名单少两位，小王明早十点前补齐再交",
  "changes": {
    "status": "in_progress",
    "content": "补齐缺少的两位后重交初版",
    "due_at": "2026-11-26T10:00:00+08:00",
    "payload": {"assignee": "小王"}
  }
}
```
