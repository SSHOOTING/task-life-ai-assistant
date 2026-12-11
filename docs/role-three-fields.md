# ③标注与导出字段说明

本文件解释 [内部服务](role-three-services.md) 的人工工作文件，不定义公开 HTTP 契约。所有样例均为合成数据。

## 案例与版本

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `case_id` | 非空字符串 | 同一用户下稳定案例编号；不可改绑来源 |
| `conversation_id` | 非空字符串 | 对话编号，可把多个处理事件归入一次对话 |
| `event_id` | 非空字符串 | 已存在且属于该用户的 `raw_events.event_id` |
| `requirement_ids` | 非空字符串数组 | 需求编号，不能重复 |
| `operation_keys` | 字符串数组 | 当前事件已有 `persist` 追踪的 `step_key`；无操作时填 `[]` |
| `expected` | 非空字符串 | 人工定义的预期结果 |
| `actual` | 非空字符串 | 人工观察的实际结果，可先写“待检查”；真正保存证据仍来自追踪 |
| `expected_version` | 非负整数 | JSONL 的外层字段，首次为 0，修改为当前版本；布尔值非法 |
| `case_version` | 正整数 | CSV 中对应预期版本；服务成功修改后加 1 |

新增案例时可以一起首标。已有案例新增复核必须提供当前案例版本。重复导入相同历史案例、相同复核可重放，但不能在旧案例版本下新增判断。修改案例后旧复核保留，新版本算待复核。

## 每一次人工判断

| 字段 | 类型／枚举 | 必填条件 |
| --- | --- | --- |
| `review_id` | 非空字符串 | 每次新判断用新编号；同号不同内容报冲突 |
| `stage` | `initial/second/disagreement/adjudication` | 始终必填 |
| `function_result` | `pass/fail/uncertain/not_applicable` | 始终必填 |
| `expression_result` | 同上 | 始终必填，独立于功能 |
| `error_tags` | 字符串数组 | 无错误填 `[]`；有 fail 时不可空 |
| `severity` | `none/minor/major/critical` | 无标签必须为 none；有标签不能为 none |
| `comment` | 字符串 | fail 时非空，其他情况可以空字符串 |
| `reviewer` | 非空字符串 | 复核人标识；复标必须与首标不同 |
| `reviewed_at` | 含时区 RFC3339 | 例如 `2026-12-01T08:00:00Z` |
| `fix_version` | 字符串 | 尚未回归可为 `""`；执行或阻塞回归时必填 |
| `regression_result` | `not_run/pass/fail/blocked` | 始终必填 |
| `supersedes` | 复核编号数组 | 首轮首标为 `[]`；复标引用首标；分歧引用首标与复标；裁定引用分歧；重新首标引用上轮最后一条 |
| `round` | 整数 | 导出字段，服务自动生成；导入不用此列决定状态 |

固定十种标签：分类、日期、任务关联、澄清、重复写入、保存回执不一致、上下文遗漏、无依据推断、表达风格、发送失败。

复标与首标的功能、表达、标签集合、严重度任一不同即处于待裁定。评语措辞不同不会单独构成分歧。先登记 `disagreement`，再追加 `adjudication`。再次检查也追加新行，不能覆盖原行。

## JSONL 导入

一行一个对象，严格 UTF-8 JSON；拒绝多余字段、重复 JSON 键、NaN、非法枚举、跨用户关联、错误类型及不存在的操作引用。

```json
{"case":{"case_id":"SYN-001","conversation_id":"SYN-CONV","event_id":"替换为实际合成事件编号","requirement_ids":["R3-DIARY-01"],"operation_keys":[],"expected":"保存一条日记","actual":"待检查"},"expected_version":0}
```

外层可以再加 `review` 对象，字段见上表。整批导入在一笔事务里处理，任一行失败整批回滚。需要修正评语或更正判断时使用新的 `review_id` 和阶段关联。

## CSV 填写与回填

`annotations.csv` 包含全部历史复核；当前版本未复核时额外有一行空判断。数组列仍填写 JSON，例如 `["日期","任务关联"]`；空数组填 `[]`。未复核行的所有判断字段可以留空；开始填写判断后 `review_id` 及其余必填字段须完整。

首标可填写空判断行。复标、裁定或重新检查时复制该案例行，生成新 `review_id`，填写阶段和 `supersedes`，保留旧行。不要通过编辑旧 `review_id` 覆盖判断。导出 `case_version` 作为本次导入的版本条件。

文本开头可能被表格软件执行为公式时，导出添加单引号；原本以单引号开头的文本再加一层。导入会恢复本格式的转义。逗号、双引号和多行评语用标准 CSV 引号处理。使用 UTF-8 保存文件，不要让表格软件重写编号或日期。

## 三种导出及分母

- `trace.jsonl`：每个原话事件一行，含原文、事件关联、已有解析快照、实际操作追踪、已有最终回复、逐次发送证据、全部人工判断及 `missing_stages`。③的 `persist.saved` 来自成功事务的实际写入内容；失败事务不产生该证据。其他模块没有写出的阶段保持缺失，不推测发送成功。
- `annotations.csv`：每个历史复核一行，并包含当前未复核案例。历史行使用它当时的案例预期与实际结果，不套用新版案例文本。
- `regression.jsonl`：每例当前版本一行，含输入、预期、实际、需求与操作关联、最新有效判断、修复版本及回归结论。`real_delivery_enabled=false`；这是人工维护的回归案例资料，不自动把自由文本预期变成断言。

`summary()` 中：`total_cases` 为当前用户未被③清除的案例数；`reviewed_cases` 为当前版本有有效判断的案例数；`pending_cases` 为其余案例（包括未裁定分歧）；`review_history_count` 是全部历史判断数。`function/expression/severity/regression` 的分母为已复核案例数，错误标签也按已复核案例计数但可多选，不能相加当作总案例数。`uncertain` 表示人工完成检查后仍无法判定，和没有复核记录不同。

排除回顾只影响面向用户的回顾取数，人工溯源导出仍可检查被排除来源。执行③的 `purge_local` 后，相应案例不再导出；日记、经验、计划引用、标注自由文本及③保存快照同步清除。公共原话、①②缓存与外部已下载文件不在此局部操作范围内。
