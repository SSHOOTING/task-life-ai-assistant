# C 层事项管理联调说明

依据 MVP SPEC v1.0 第 2.3、3.1、6.4 和 6.5 节，本 PR 负责 C 的事项解析与数据读写。`TaskDataService` 提供可独立验收的 Python 入口。当前单进程 MVP 仍按原方式运行，独立进程、内部 HTTP 与令牌由团队在对应接口联调时接入。新合入的日记、晚间收尾和提醒口径见 [产品确认](product-clarifications-and-cases.md)。

## C 内部的事项属性

下列属性存于已有的 `payload_json`。旧记录缺少属性时按空值处理，沿用 SQLite 两表。字段和查询结果用于 C 的调用与验收，开放给外部 HTTP 调用方前需与 A、B 对齐契约。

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

## Python 调用面

- `TaskDataService.ingest(user_id=…, source=…, source_message_id=…, content=…)` 先保存原话，再解析和写入事项。返回事件 ID、幂等标志、解析状态和任务。重复且首个请求还在处理时，解析状态为 `received`，任务尚为空。
- `store_response(user_id=…, event_id=…, response=…)` 保存首个已处理事件的回执快照。它由编排方提供完整响应，C 负责存取。
- `tasks(user_id=…, date=…)` 读取当日事项。`event(user_id=…, event_id=…)` 查询当前用户的来源记录和派生事项。
- `task_details(user_id=…, project_id=…)` 返回项目树，包含外部执行的事项，可用 `date` 筛选同日记录。`task_details(user_id=…, record_id=…)` 返回单条事项与按写入顺序排列的 `history`。旧版只存事件时，`changes` 为 `null`。`blocked_by` 和 `waiting_for_condition` 为读取时计算的状态。
- `correct(user_id=…, source=…, source_message_id=…, target_record_id=…, content=…, changes=…)` 在同一事务中追加纠正、修改事项和保存快照。同一消息重试返回首次的改动结果。请求非法时抛出 `ValueError`，事项不存在或属于另一用户时抛出 `LookupError`。

用组内的会议场景联调时，先读取 C 返回的稳定编号。B 可据此发起明确的交接或返工调用，A 可在其负责的页面呈现项目与历史。

```python
from mvp.c_task_service import TaskDataService
from mvp.db import Database
from mvp.parser import MockParser

service = TaskDataService(Database("mvp/data/c-local.db"), MockParser())
saved = service.ingest(user_id="demo", source="h5", source_message_id="msg-1", content="待办：准备材料")
record_id = saved["tasks"][0]["record_id"]
service.correct(user_id="demo", source="h5", source_message_id="edit-1",
                target_record_id=record_id, content="小王接手准备材料",
                changes={"payload": {"assignee": "小王"}})
history = service.task_details(user_id="demo", record_id=record_id)["history"]
```

## 独立验收

```powershell
$env:LLM_MODE = 'mock'
python -m unittest tests.acceptance.test_c_task_management -v
```

用例通过临时 SQLite 和模拟模型覆盖项目关系、交接返工、事项来源、失败回滚与并发幂等。现有 `/api/v1/*` 入口的回归由项目原测试套件执行。组内的真实渠道与各进程 HTTP 联调仍需另外验收。
