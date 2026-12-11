# 队员③本地服务交付

基线：`main` 的 `bc64cfc`（已合入 PR #4 和②的实现）。本分支提供可独立调用的进程内服务和 CLI，尚未接入组长页面或①的身份、发送接口。

本文件先定义③模块内部调用规则，不更改现行 `contracts/openapi.yaml`。跨组的完成事实 v2、公共来源版本和删除入口仍按 [接口评审稿](role-two-three-interface-proposal.md) 待共同确认；不能把本地实现当作已经获批的共享接口。按 CONTRIBUTING，共享契约修改前需通知负责人，本分支不代发通知。

## 内部调用规则

- `RoleThreeService(Database(path))` 复用②的迁移执行器、原话和追踪表。所有接口显式传入可信 `user_id`；不提供公开 HTTP 入口。
- 写入必须带 `request_id` 和已有 `source_event_id`，在一次事务内执行、保存幂等结果、记录实际操作。同一请求号换参数报 `ConflictError`，重试返回首次结果。缓存只保存标识、版本等回执，不缓存业务正文。
- 日期为上海日历的 `YYYY-MM-DD`，时间为 UTC RFC3339。日记 `occurred_on` 可以未知，不以创建日期替代。版本从 1 开始，更新必须传 `expected_version`；`bool` 不算整数版本。
- 日记保留连续原文、②的稳定 `fragment_id`、来源版本、场合 `quick_note/evening_share/unknown` 和可选同用户任务引用。原文不可直接改写，发生日期、排除标记可修订；原话纠错须新事件或来源协议。
- 明日安排按指定日期保存有序任务引用和备注；确认前不写入；整份计划按版本替换，历史版本保留。
- 经验必须显式选择原话的字符区间（Python Unicode 码点，左闭右开）。候选可编辑，确认后才进入经验本；取消不收录；模型失败时传 `text=None` 可保留选中原话。标签去重，搜索按字面匹配。撤出保留状态，不再出现在默认列表。
- 日/周回顾重新读取当前有效数据，不保存模型生成统计。当前②的完成列表缺少可靠日期和完成时层级，返回 `completed_task_count=null` 和缺口说明；不得用 0 表示未知。习惯打卡按习惯与日期去重，无习惯按记录去重；局部打卡单列。历史周按周一到周日取数。
- 已实现③内部 `completion_reader(conn=…, user_id=…, from_day=…, to_day=…)` 适配插口，注入到 `RoleThreeService(..., completion_reader=...)`。它须在传入连接的读取快照内返回评审稿 v2 的完成数组、日期区间、时区和未归档范围，不得写库或调用网络。③校验来源归属/版本/原文依据、日期与层级后按任务去重，子步骤单列，周日柱之和等于周总数。默认没有注入，因为②生产实现尚未提供该契约。测试中的固定事实替身不代表②已接通。
- 来源排除影响③的日记、回顾和派生候选；已确认经验可私下查看，但不能用于回顾。公共删除涉及②、①缓存及发送记录，③仅提供模块内清除入口，完整删除由公共来源层协调，不能宣称全链路删除已完成。

## 标注规则

案例字段：`case_id, conversation_id, event_id, requirement_ids, operation_keys, expected, actual`。

判断字段：`review_id, stage, function_result, expression_result, error_tags, severity, comment, reviewer, reviewed_at, fix_version, regression_result, supersedes`。

- 阶段：`initial/second/disagreement/adjudication`，均追加保存，禁止覆盖旧判断。首标后才可复标；不同功能、表达、标签或严重度构成分歧，保留分歧后才能裁定；裁定后可重新首标一轮。
- 功能/表达：`pass/fail/uncertain/not_applicable`。严重度：`none/minor/major/critical`。回归：`not_run/pass/fail/blocked`。
- 错误标签固定为：分类、日期、任务关联、澄清、重复写入、保存回执不一致、上下文遗漏、无依据推断、表达风格、发送失败，可多选。失败必须有标签、非 none 严重度和评语；无错误标签必须为 none 严重度；实际执行回归需填写修复版本。
- 所有字段类型和枚举严格校验，不接受未知字段。导入支持 JSONL（一行一个 `{case, expected_version, review?}`）和导出格式的 CSV；整批原子提交。同一案例编号重复相同内容不新增，变更内容须版本匹配。同一复核编号重复相同内容不新增，变更报错。详见 [字段说明](role-three-fields.md)。
- 溯源 JSONL 按事件导出实际 input/parse/persist/reply/delivery/review 证据，缺失阶段明确列出；③不补造其他模块日志。标注 CSV 每次复核一行，未复核案例也导出；回归 JSONL 使用案例预期、当前判断、修复版本和源事件，不用模型操作建议代替实际保存结果。
- 汇总以案例数为分母；每例取最新完成轮次的有效判断，未裁定分歧算待复核；另报历史复核总数。错误标签为多选，比例之和可以超过 100%。

## 迁移与对接

③表使用 `r3_` 前缀。迁移文件先使用本地 `002_role_three.sql`，合入前由②核定编号；若并行迁移占用 002，先重排并在全新/版本 1 数据库验证，已部署数据库不能直接改历史迁移编号。运行旧代码不能直接读取升级库，应恢复升级前备份配套旧代码；不提供破坏性降级。

旧单进程 `mvp.app --demo` 的重置只认识旧表，不用于升级后的库。本分支演示脚本总是创建独立的新库，已有数据库不会被清空。

本轮原目标为 12 月 10 日可试用、12 月 20 日路演；当前已超过前者。这里记录功能和验证状态，不自行改写小组的交付日期。

## 本地调用与演示

在仓库根目录执行。演示命令仅使用固定解析替身与合成输入；路径必须没有已有的样例库。

```bash
LLM_MODE=mock PYTHONDONTWRITEBYTECODE=1 python3 -m ci.demo_role_three --directory .local/role-three-demo
python3 -m mvp.role_three_cli --db .local/role-three-demo/synthetic.sqlite3 --user synthetic-role-three call sources.read --input .local/role-three-demo/source-read.json
python3 -m mvp.role_three_cli --db .local/role-three-demo/synthetic.sqlite3 --user synthetic-role-three import-annotations --input .local/role-three-demo/annotation-import.jsonl
python3 -m mvp.role_three_cli --db .local/role-three-demo/synthetic.sqlite3 --user synthetic-role-three import-annotations --format csv --input .local/role-three-demo/exports/annotations.csv
python3 -m mvp.role_three_cli --db .local/role-three-demo/synthetic.sqlite3 --user synthetic-role-three export --directory .local/role-three-demo/exports
```

完整 Python 调用示例见 [演示脚本](../ci/demo_role_three.py)。命令的 `call --input` 接收对应 Python 方法的参数对象，`user_id` 始终来自 `--user`。错误向 stderr 输出 `{error,message}` 并退出 2，成功退出 0。CLI 是可信内部工具，没有登录能力，不应直接转成公网任意调用接口。

用于接线的最小流程：

```python
from mvp.db import Database
from mvp.role_three import RoleThreeService

service = RoleThreeService(Database(".local/team.sqlite3"))
# event_id 来自②已经成功保存的 ingest 结果，user_id 来自①的可信登录态。
saved = service.diary.save_parsed(user_id=user_id, event_id=event_id)
today = service.reviews.day(user_id=user_id, day="2026-12-11")
week = service.reviews.week(user_id=user_id, day="2026-11-29")
```

`save_parsed` 每片独立幂等提交；中途失败可以重试，会保留已成功片段且不会重复新增。要获取实际回执，使用每片返回的 `created/duplicate/entry_id/version`，不要把解析候选当作已保存。

静态格式样例位于 [examples/role-three](examples/role-three/README.md)；其中事件编号只属于那次合成数据。实际调用请使用演示脚本在自己样例库中生成的编号。

## 验证与交接状态

```bash
LLM_MODE=mock PYTHONDONTWRITEBYTECODE=1 python3 -m unittest mvp.tests.test_role_three -v
LLM_MODE=mock PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s mvp/tests -q
LLM_MODE=mock PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests/acceptance -q
```

测试全部使用临时 SQLite，不访问真实模型、不调度真实发送。覆盖跨用户拒绝、并发重试、事务回滚、取消及陈旧候选、版本冲突、历史周、父子去重、部分打卡、标注分歧、CSV 回填、溯源缺失、来源局部清除，以及新库/旧两表库/版本 1 升级和迁移失败回滚。

本分支验证结果：50 项单元测试通过（含③新增 32 项）；验收 41 项中 28 项通过、13 项为旧 TC-002～TC-014 占位跳过；`compileall` 通过。这 13 个编号仍直接调用 `skipTest`，部分跳过说明已落后于新增服务层测试；它们既不能计为通过，也不能简单等同 13 个功能都未实现，尚需逐项对照实际覆盖更新。隔离合成演示成功生成三种导出，CSV 再导入返回案例与复核均 `duplicate=true`。静态样例 JSONL/CSV、文档链接及空白检查通过。没有用真实模型效果或真实投递冒充本地测试结果。

本次完整的已完成／未完成清单见 [交付清单](role-three-handoff.md)。

需要与②交接：完成事实 v2 的真实生产与历史完成规则、公共来源版本/全链路删除、迁移编号。需要与组长/①交接：已确认内容如何调用服务、页面回执、可信用户身份及真实回复/发送记录。五栏页面、登录和公众号发送没有在本分支接线。
