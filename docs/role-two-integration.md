# 队员②联调说明

本分支叠加在 PR #4 的 C 层事项解析与数据服务上。②负责事项、习惯、提醒计划与公共数据。组长的对话流程调用②，①提供实际发送回调，③接收日记原话片段和任务、打卡事实。下列内容是进程内调用样例，方便共同评审接口。

## 启动和迁移

```python
from mvp.data_trace import DataAction
from mvp.db import Database
from mvp.parser import MockParser
from mvp.role_two import RoleTwoService

services = RoleTwoService(Database("mvp/data/team-two-demo.db"), parser=MockParser(expanded=True))
```

`RoleTwoService` 初始化时执行 `mvp.data_migrations.migrate`。迁移沿用原话、事项的表结构并创建符合②需求的附加表，版本记录在 `PRAGMA user_version`。旧库升级后原事项编号、原话和回执继续可查。重复初始化只应用未执行的迁移。配套隔离用例使用自己的临时 SQLite。

## 事项、候选和日记片段

```python
root = services.task_data.ingest(user_id="demo", source="h5", source_message_id="m-1",
                                 content="待办：毕业论文")
turn = services.task_data.ingest(user_id="demo", source="h5", source_message_id="m-2",
                                 content="今天背完单词了，论文开头也改了，跟朋友聊完没那么焦虑了。")
```

- `tasks` 是 C 实际保存的事项，`parse_result.diary_fragments` 是交给③的候选原话。③可用稳定的 `fragment_id` 去重，使用 `source_event_id` 追源。日记的持久化、回顾和排除规则由③负责。
- 有多个同名进展目标时，`parse_result.pending_actions` 返回候选 ID，明确的其他条目照常保存。组长在用户选择后调用 `task_data.confirm_progress(action, event_id=…, candidate_index=…, target_record_id=…)`。候选序号从 0 开始，重复确认不再创建进展。任务进展仍关联原始输入。
- 交接、返工、改期和撤销继续使用 `task_data.correct`。调用需明确稳定 `target_record_id`。`task_details` 能读项目关系与纠正历史。任务结束时，同一事务取消关联提醒。
- `MockParser(expanded=True)` 适合固定样例和显式指令，如 `今天打卡【读书】：20 分钟`、`进展【毕业论文】：改了开头`、`随手记：喝茶很放松`。实际模型可由 `RoleTwoService` 默认解析器接入，效果需真实样例验收。

## 习惯和事实查询

```python
created = services.habits.define(DataAction("demo", "h5", "m-3", "添加每天读书的习惯"),
                                 name="读书", frequency="daily")
habit_id = created["habit"]["habit_id"]
services.habits.check_in(DataAction("demo", "h5", "m-4", "今天读了 20 分钟"),
                         habit_id=habit_id, occurred_on="2026-12-01", amount="20 分钟")
facts = services.facts_week(user_id="demo", day="2026-12-01")
```

习惯通过 `set_state` 暂停或恢复，同时最多三项进行中。显式关联的习惯一天复用一条 `daily_task`，单次口述打卡可独立留存。日与周查询分别使用 `facts_day` 和 `facts_week`，按上海日期分组，周范围为周一至周日。`tasks` 是期间事项，`checkins` 是打卡事实，`completed_tasks` 按实际完成日期检索，包含更早创建而在本周完成的事项。旧事项缺少完成时间时仍可在任务列表查看。

## 提醒调度和①的发送回调

```python
from mvp.reminders import SendResult

plan = services.reminders.confirm(
    DataAction("demo", "h5", "m-5", "确认周五 10 点提醒我推进毕业论文"),
    text="推进毕业论文", at="2026-12-04T10:00:00+08:00", confirmed=True,
    task_id=root["tasks"][0]["record_id"], repeat="once",
)
due = services.reminders.scan()

# 用于隔离联调的替身，模拟平台受理结果。
def test_sender(delivery):
    return SendResult("sent", "TEST_ACCEPTED")

outcomes = services.reminders.dispatch(test_sender)
```

- `confirmed=True` 由对话流程在用户确认后传入。支持单次和每日提醒。默认时间有效期为 30 分钟，可通过 `valid_for_seconds` 调整。改期时再次确认并传 `replace_reminder_id`，取消旧计划。任务暂停后等待恢复，任务完成、取消或撤销时取消未投递计划。
- ①可将服务的 `dispatch(sender)` 接入定时调用。`sender` 接收稳定的 `delivery_id`、`reminder_id`、`user_id`、`text`、`due_at`、`expires_at` 等。`sent` 表示平台已受理，`retryable` 只用于明确未发送且可重试，`failed` 表示无法继续。数值或字符串平台码可归一为简短 `code`。
- 同一时点并发扫描时只有一个调用能领取投递。默认最多三次尝试，重试间隔从 2 分钟起递增，过期后停止。超时或进程中断导致送达情况未知时，记录 `DELIVERY_UNKNOWN` 等待核查。已进入发送阶段的请求以①返回的实际结果入账。

## 追踪和回归

来源 `event_id` 是共同追踪键。②自动记录原话索引、解析快照、实际保存和调度结果。`trace.record(user_id=…, event_id=…, stage=…, key=…, data=…)` 接受 `reply`、`delivery`、`review` 三类伙伴证据，`trace.read` 按当前用户读取原话和时间顺序记录。对同一动作重复提交使用相同来源消息 ID。一个消息有多个明确确认动作时，为每个动作设置稳定的 `DataAction.action_key`。

```powershell
$env:LLM_MODE = 'mock'
python -m unittest tests.acceptance.test_role_two -v
```

回归使用合成输入、临时库和发送替身，覆盖混合输入、待确认目标、同日查重、跨周完成事实、提醒重试与过期、任务联动和并发领取。真实公众号发送、组长的对话调用和③的持久化接口仍需组内联调验收。
