# ③合成格式样例

这些文件由 `python3 -m ci.demo_role_three` 在隔离数据库生成，全部用户、原话、案例及判断都是合成数据，不代表真实试用或验收结论。数据库文件不入库。

- [trace.jsonl](trace.jsonl)：两条合成原话、实际本地操作和③保存快照；没有执行发送，`delivery` 明确缺失。
- [annotations.csv](annotations.csv)：示范性 `uncertain` 首标，可以查看中文、数组列和引用字段。
- [regression.jsonl](regression.jsonl)：含合成输入、预期、人工判断和关闭真实发送的标记。
- [annotation-import.jsonl](annotation-import.jsonl)：对应的初次导入包。

编号只对生成这批文件的样例库有效。运行 [演示脚本](../../../ci/demo_role_three.py) 会创建自己的一套编号和文件，再用它们导入、回填；不要把这里的事件编号导入生产数据库。

调用方法见 [③服务说明](../../role-three-services.md)，字段与人工填写方法见 [字段说明](../../role-three-fields.md)。
