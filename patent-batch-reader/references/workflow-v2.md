# v2 记录、定位、依赖与恢复

沿用权威清单。[工具入口](automation.md) · [共用底线](../SKILL.md#所有任务共同遵守)

## 任务与多维状态

JSONL 一行一任务，必需 `schema_version: 2`、非空 `task_id`、`inclusion`（included/excluded/unknown）、`context`、`progress`、布尔 `dependencies_complete`。快照用的任务、来源、证据、专题 ID 不得含 `/`。`context` 含 `question`、`scope`、`instructions_version`（字符串或 null）；全对象含历史扩展键参与指纹，变化须核旧分析是否适用。

| `progress` 维度 | 允许值 |
| --- | --- |
| `text` | unknown / pending / partial / complete |
| `figures` | unknown / pending / partial / complete / not_required |
| `analysis` | unknown / pending / draft / complete / needs_revision |
| `self_review` | unknown / pending / complete / needs_revision |
| `independent_review` | unknown / pending / complete / needs_revision |

总状态依次看排除或纳入待确认、`blockers` 数组、待修订、文字/必要图/分析及复核；各维保留，矛盾或过期另给 `effective_status: needs_attention`。排除要顶层 `exclusion_reason`，给出排除状态即跳过 `status` 冲突和后续阅读检查。

`sources` 项含 `source_id/path/sha256`，路径相对清单。派生来源以 `derived_from` 指本任务上游；缺键或 null 为原始来源，空串、未知、自引和循环报错。`conversion` 记转换器、版本、归一化和设置。`required_materials` 项含 `id/source_id/checked`；`figures` 为 complete 不得有未核项，为 not_required 须有 `figures_not_required_reason` 且无必要图件。

`analysis` 含 `path/sha256/context_sha256/source_sha256`，末项为本件全部来源 ID 到所依指纹的映射。保存复核须顶层实际 `author`。`reviews` 的 self/independent 项各含 `kind/reviewer/scope/path/sha256/analysis_sha256/context_sha256/source_sha256`。历史复核留原快照，不换指纹冒充重审；程序可提示同名。

v1 迁移保留 `legacy_status`、`legacy_review`、`migration.original_record`；新维度 unknown、上下文 null，加入待确认；旧 read 不证明图已核。只建新候选、回核后再认定权威清单；v2 再迁移不重置。

## 证据定位

`evidence` 每条含 `evidence_id/source_id/source_sha256`。文本留连续 `quote` 和 `start/end`，按去 BOM 后的 Unicode 码点切片，保留 CRLF/LF。历史图源由已登记图像类别或图片扩展名识别，可无文本引文但必须实际观察才能交接。

可选 `locator` 含 `map:{path,sha256}`，及互斥的 `entry_id` 或 `entry_ids`。地图同时绑定原文件 `source_sha256` 与阅读 `text_sha256`。原生 TXT/MD 可绑其预检地图：原件指纹含 BOM，阅读文本指纹不含 BOM。派生文字地图原件指纹核上游文件、文本指纹核自身字节，两者均须正确。

`entry_id` 引文全部落在该项；`entry_ids` 项唯一、同一图谱内依连续物理页排序，即使单元素也必须指有正整数物理页号的页条目，段落或正文走单数。首尾须命中，页间无空隙或仅约定换页符，引文须为连续切片，不能跳页拼接。声明的页、段、项、图号与区域逐项核对。自动物理页序或 DOCX `mapping: xml-order` 可用，非印刷页或官方段号；权项、官方段号、图号须有 `confirmed_by` 和 `confirmation_source`，不以候选当正式定位。

## 依赖快照

节点 ID：`context/<任务>`、`source/<任务>/<来源>`、`evidence/<任务>/<证据>`、`analysis/<任务>`、`review/<任务>/<索引>`、`task/<任务>`。实际重算来源、证据定位映射、分析和复核文件指纹。派生来源依赖原件、证据依赖来源、分析赖本件全部来源/证据/上下文，复核和任务据分析。

有公开号、文献或申请 ID、版别、语言或非空 `decision_id` 时生成 `identity/<任务>` 关联原件及分析。`decision_id` 缺失、空白或 null 不参与指纹，兼容旧记录；标签单改也传播，续读同样比较。新分析和复核可填 `identity_sha256`，以 `workflow_v2.fingerprint(workflow_v2.document_identity(row))` 算，已绑定后 `check` 报标签变化；不反填未重核历史。首次新旧快照对比可能因新增身份绑定要回查。交接另按[契约](evidence-handoff.md)核真实身份。

专题行含 `topic_id/depends_on/dependencies_complete`（`depends_on` 为节点 ID 数组），可附答案及条件，可依赖 `topic/<专题>`。依赖未确认保持 false。节点不存在、循环、重复、不可建图的嵌套坏结构和反向或无效偏移退 2，不产快照。合法偏移但超文本边界的证据是不完整节点；可建图的过期记录保留问题节点并出快照退 1，均向直接、间接依赖传递待核。

前后保存不可覆盖快照。`impact` 用新旧依赖并集查来源删除、依赖移除及间接影响，不完整单列 `uncertain`。按 `recheck_locator` 回查位置，按 `review_content` 回查内容，保留无关进度。

## 检查点与恢复

工作态必需 `position/next_entry` 两对象（各有已登记 `source_id` 和真实 `locator`），及 `read_ranges/terms/claim_example_links/conditions/conflicts/open_questions` 数组（可空）。`checkpoint` 检查任务后保存任务 ID、时间、当前上下文/来源/分析指纹及工作态，不可覆盖；`provisional: true` 为暂存理解。`task_type` 取清单或由 `--task-type` 覆盖，专项绑定类型和指南文件指纹，旧普通检查点不加专项。`resume` 比对绑定，变动报 `stale`，先回查而非沿用旧定位或载入他篇全文；同一篇连续读，重要冲突回原件后形成连贯分析，不把检查点当完成。

教学：[清单](../examples/session/manifest.jsonl)、[工作态](../examples/session/checkpoint-state.json)。文字 partial、复核 pending。

## 批读宿主对接

用虚构邻篇和历史标记实测禁读，核目录、工具、无历史及 `worker-show --dispatch ID --json` 的 `.result.settings.runtime`。单篇包只含本件和续读位置，子会话仅交本篇草稿。从属项起句填 `parents`，其他明示跨项引用填 `references`，均列完整整数编号。

经济必审原件警示、实质缺口或无法还原引用。标准另从正常件按 `(fingerprint([seed, task_id]), task_id)` 升序抽前 `(n+9)//10` 件。严格全审。抽样后并入登记；可还原引用或缺稿不加审。清单及完成标记锁定版本、策略、种子和预登记。

[宿主接口](../scripts/dispatch_prompt.py) · [虚构正例](../tests/test_dispatch_prompt.py)。`verified_batch(run_id)` 从目录外批准记录与宿主事件重建 `protocol_version, published: false, scope, readers, reviews, controller`。JSON 指纹用 `fingerprint`，序点为同一事件序列正整数。范围锁定问题、纳入件、外观排除件及理由、角色档位与比较对。子回执绑定任务/运行/代次、源/篇/稿、主控、会话、运行、派单及 admitted runtime；隔离留探针指纹，初读绑本件包，复核绑盲读包、盲读及通过结果。主控绑范围、逐件回查及比较两侧有内容的原文码点引文。

新版仅用协议 2 和原件目录。`scope.tasks` 另绑 `draft_sha256`（无稿用 `fingerprint(None)`）；`scope.review` 锁定 `policy, registrations, selected_task_ids`（排序）。登记链含 `run_id, manifest_sha256, revision, additions`；追加行含任务、理由、连续修订、`ordered_at` 及 `previous_sha256`（首项为清单指纹）。`propose_review_registration` 返回建议、旧修订及影响；宿主在旧修订仍最新时原子追加并保留全链。

协议 2 初读按清单串行，初读与复核给 `started`，隔离给 `no_tools: true`。各事件序点唯一。追加晚于本件初读完成，复核晚于登记并绑定 `registration_sha256`；盲读先于打开稿件。每件主控回查绑定初读和稿，入选件另绑通过的复核。未选件仅含任务号、初读与稿指纹、检查序点、结论和原文引文。比较绑定两侧最新回查指纹且在其后。部分回执可显示进度，正式验收覆盖全部应核件。

协议 1 历史全审用 `publish_once(..., write)`。协议 2 用 `publish_review_once(..., write)`，锁内传最新快照给 `write(snapshot)`。`export_batch(运行目录, 输出路径, host=宿主)` 写前重建并核清单、原件、登记、主控、目标。持久记录发布意图和结果，重启按报告字节判定，已写成不重放。

`card` 仅用于获准本机逐件读且无隔离或盲核要求时。五维终验可签 `local_verified_report`，附注须列隔离、实核计数及 `formal_ready: false`。要求隔离或盲核时走宿主正式验收。分核内容、运行记录和落盘指纹，先定源风险和抽样，再并稿件风险。

修订用 `retired_fact_ids` 保存退役编号原位置，禁止复用。实测、仿真、残缺权项与抽审入选须凭主控回查或独立复核处置单销项。静态终验供协作防漏和防失实，语义由人工裁决。
