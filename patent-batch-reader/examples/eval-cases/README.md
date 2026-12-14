# 虚构微型行为评测

每题使用一页虚构教学文本，无真实专利或私有资料。把所选题目的 `source.txt`、`prompt.md` 和必要图件交给初读者。评分人保管 `rubric.json`。第 04 题的分析、清单和证据目录是程序夹具，也由评分人保管。

| 样本 | 研究任务 |
| --- | --- |
| [01 权项引用](01-multiple-dependent-claim/prompt.md) | 回到正文核对单项引用、多项择一引用和错误标签 |
| [02 分案封面](02-divisional-cover-only/prompt.md) | 核对分案关系，辨认同日（22）栏与实际递交日待查，保留权项差异缺口 |
| [03 双独立权项与替代实施例](03-dual-indep-mutually-exclusive/prompt.md) | 区分装置和方法主题，解释扭簧与磁吸各自的条件 |
| [04 部分图件交接](04-partial-figures-handoff/prompt.md) | 交接图1的已核声明，保留图2缺口 |
| [05 分案递交记录](05-divisional-official-filing-date/prompt.md) | 用案卷递交回执确认实际递交日，区分日期及证据 |

## 程序回归可验项

五题的输入与评分结构，以及第 04 题的字节、位置、派发和交接约束。第 04 题是合成声明，`check`、`dispatch-prompt` 与 `build_handoff.py` 可直接运行。示例的输出用新路径，放到技能目录外。

```text
python <skill>/scripts/reader_tools.py check <04目录>/manifest.jsonl
python <skill>/scripts/reader_tools.py dispatch-prompt <04目录>/manifest.jsonl teaching-partial-figures
python <skill>/scripts/build_handoff.py --manifest <04目录>/manifest.jsonl --task-id teaching-partial-figures --catalog <04目录>/catalog.json --source-root <04目录> --output <任务目录>/handoff.json
```

## 模型行为实测项

逐题用 `rubric.json` 检查实际回答及其依据。复测时冻结材料、同一模型和任务条件，隔离初读者与评分答案。分别保存初读范围、逐项判定和支持判定的输出；需要比较版本时隐藏版本标签。本次只固化题目和程序夹具，真实模型对照待做。[评测方法](../../references/distillation-validation.md#对方法和skill分别验证)
