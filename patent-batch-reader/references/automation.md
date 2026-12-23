# 工具用法与兼容性

Python 3.10+ 标准库；预检和渲染只探已装后端。

## 读写边界与命令

命令默认终端输出，不改清单或数据库。终端重定向须避开已有清单与关键产物。写入须指定技能目录外新路径；拒绝覆盖及经过符号链接、junction 或其他重解析点的目标。

| `reader_tools.py` 命令 | 读取与输出 |
| --- | --- |
| `inventory <目录>` | 清点可用格式，指纹去重，列跳过与错误。 |
| `scope-preview <路径...>` | 列候选原件及有界页数，不取全文。 |
| `init-manifest <路径...> --output <新清单>` | 写一份一行的 v2 清单，未知不填实。 |
| `check <清单>` / `next <清单>` | 查 v1/v2 一致性及状态；next 分列需修正、修订、续读、未开始、受阻、待确认。 |
| `calc-meta <文件> [--record <草稿.json>]` / `locate-quote <文本> --quote <引文>` | 输出字节指纹或唯一引文区间。 |
| `migrate <v1.jsonl> --output <新v2.jsonl>` | 写迁移候选，保留旧声明、原记录和未知，相对路径转绝对。 |
| `snapshot <v2.jsonl> [--topics <专题.jsonl>] --output <新快照>` | 写来源、上下文、证据、分析、复核、任务、专题指纹和依赖。 |
| `impact <旧快照> <新快照>` | 对比变化，列待重查对象及不完整依赖。 |
| `checkpoint <v2.jsonl> <task_id> <工作态.json> --directory <目录>` | 检查记录，新建以内容指纹命名的检查点。 |
| `resume <v2.jsonl> <task_id> <检查点.json>` / `dispatch-prompt <v2.jsonl> <task_id>` | 核本篇绑定并输出续读或派发包。 |
| `preflight <原件> --cache-dir <目录>` / `render-pages <PDF> --pages <页序> --cache-dir <目录>` | 只写指定派生缓存，分别抽取文本/定位/图片和按物理页渲染。 |

[发送端](../scripts/build_handoff.py)读清单、分析事实表、证据目录及原件，只新建指定交接件；[接收端](../scripts/evidence_handoff.py)只读两份交接件和当前原件，输出到终端。[交接参数](evidence-handoff.md)

退码 `0` 表示工具范围无阻塞，过期派发也可退 0 并给回查要求；`1` 是一致性问题、预检警示、变化影响或依赖不全；`2` 是非法参数或结构、不可读、超限、无后端或拒覆盖。`reader_tools.py` 硬错误在标准错误输出 JSON。程序通过不证明阅读或核图。

## 规模预览与建清单

只计授权原件，表格按文献行计。超过 10 份，或已知 PDF 物理页数合计超过 300 页，即触发；两项均未超过才不因规模停。11 份或 301 页即触发。超过 10 份不探页，探查失败记页数未知。仅明示“全量直接跑”“无需确认”“不必预览直接全读”或已有清单真实断点续读可免停；只给文件夹路径、泛称“总结核心方案”不豁免。`scope-preview` 返回 `requires_confirmation: true` 且不豁免时，必须立刻停止，不得调用 `preflight`、提取全文或派发初读；交目录及标题/申请线索预览，等待用户确认范围、深度与分批。全读不授予并行。

表格预览先提行数与身份；传统原件跳过输出、缓存、评测、辅件及锁文件。`scope-preview` 和 `init-manifest` 可显式纳入受支持的锁文件并提示。PDF 仅探 ≤16 MiB，失败记未知。完整 CN 申请号分组仅供同申请线索。

批读直接识别 XLSX、CSV、TSV。普通 BIFF8 XLS 需可选的只读 `xlrd`，也可另存为 XLSX。JSON、XML、HTML 只识别明确的专利记录或表格结构。结构、表头或文献身份识别不清时须列缺口，不能当作零篇。

`init-manifest` 可填 `--question`、`--scope`、`--instructions-version`。链接、重复、无件、读错及跨盘相对路径退 2。旧上下文未知为 `null`。

## 材料预检与缓存

`--backend auto|pypdf|pymupdf|pypdfium2`：auto 依序试，仅模块未装才回退。TXT/MD 去 BOM 保留换行。外转 DOC 保持源目录只读，转换到独立目录，逐件登记源/产物 SHA-256 与转换器版本。Office COM 保留受保护视图、禁宏与外链防护；遇阻记缺口，逐件独立实例，仅清理本次进程。

缓存核文字、定位、图片、清单及源指纹。转换或 OCR 须回原文。页眉页脚进 `notices`，实质遗漏进 `warnings` 并退 1。区分物理页和印刷页、XML 段和官方段；图片锚点供回查。坏缓存不覆盖。

硬上限：原件或展开 DOCX 128 MiB、PDF 1000 页、可检查单页流 16 MiB、文本 16 MiB、图片 512 张及 64 MiB，PDF 图像 1600 万像素且每边 ≤16384。DOCX 限成员、节点、深度、段落和引用，拒绝 DTD/实体。`--max-pages`、`--max-page-stream-bytes`、`--max-text-bytes`、`--max-images`、`--max-image-bytes` 可收紧。`--min-page-chars` 调整低文字量提示阈值。超限不发布缓存。

- pypdf 核编码及解码流，普通 Flate 限额预解压，多重滤镜及图像未必能预知展开量。
- PyMuPDF 核编码、解码页流及输出量。
- PDFium 拒无效交叉引用表或隐式修复，旧缓存须重建。限字符、文本、图像像素与原始流。原始流不算已核图；上述限额不等同于进程内存隔离。

## PDF 物理页渲染

轻量任务按需核 2–4 页关键图。母子分案或同族的说明书与图页先核对一致，再选代表件，不得重复逐页看相同附图。差异、扫描或必要图表影响判断时加看对应原页；2–4 页不是严格模式硬上限。

`render-pages <PDF> --pages 1,12-16 --cache-dir <目录> [--dpi 150] [--backend auto] [--max-pages 20]`。物理页从 1 起，排序去重；越界、超限、无后端或坏缓存退 2。DPI 1–1200，每边 ≤16384 像素，总计 ≤5000 万像素，PDF ≤128 MiB。auto 依次 `pypdfium2`、同版 `pdftoppm` 与 `pdfinfo`、`pymupdf`。原 PDF 字节、后端和版本、DPI、页码、引擎版本区分缓存。原子发布 PNG 与 `manifest.json`（物理页、相对路径、宽高、SHA-256）；复用核指纹，坏缓存改新目录。`rendered_only: true` 不等于核图。

## 单件派发包

`dispatch-prompt <manifest.jsonl> <task_id> [--mode initial|resume] [--checkpoint 文件] [--preflight-dir 目录] [--task-type general|drafting|design-invalidity]`。纳入的 v2 任务单行 ≤16 MiB。核来源、图件、缺口；变化、缺件、错任务或坏检查点退 2。类型取参数、记录或 general；外观走专项。由宿主[实际隔离](reading-method.md#专利初读的派发与交回)。

resume 须给本篇检查点；不读旧分析。过期要求回源。预检须绑定本篇。旧派发拒表格、结构化来源及多个独立正文来源。

## 批量技术阅读

在 Skill 根目录用 `python3 scripts/reader_tools.py`。先 `scope-preview patents.xlsx`，获批后 `batch-init patents.xlsx --output run --confirmed --question "比较阀片动作"`。默认 `slice`。未完成且清单仍可复核时以原参数加 `--resume-init`。

`slice` 支持 `batch-check|batch-next|batch-packet run --task ID [--draft JSON]`。复核选 `--review-mode economy|standard|strict`，默认标准，`--require-review ID 理由` 可重复。用 `batch-review-plan run` 预览加审，`batch-export run --output stage.json --stage` 导阶段稿。[宿主隔离与盲核](workflow-v2.md#批读宿主对接)是正式验收标准。

用户明示授权本机逐件精读且未要求隔离或盲核，才可在初始化加 `--draft-mode card`。仅收结构化批表，拒 `strict`。后续命令一律传 `--anchor-sha256`（运行外保存的 `init_anchor_sha256`）或按批准次序重复 `--source 路径`，并传须一致。无锚仅核当前来源；缺两者退 2。旧卡续批用 `--previous-source` 或 `--previous-anchor-sha256`。

- `batch-packet run --task ID` 或 `--tasks ID1,ID2` 取单件包；`batch-save run --task ID --input 卡片.json`（`-` 读标准输入），改稿加 `--expected-draft-sha256`。
- `batch-overview run` 可选 `--offset`、`--limit`、`--max-bytes`、`--format json|md`。`batch-pack run` 用 `--tasks`、`--tasks-file` 或 `--offset N --limit M` 分块，`--emit-appendix` 独立生成全批附录。
- `batch-verify-report run --report report.md` 可带 `--dispositions`、`--require-body-all-tech`、`--write-receipt`；`batch-verify-receipt run --receipt 回执.json --report report.md` 复验。五维通过可签本地回执（`formal_ready: false`），正文附注写实读、隔离和实核计数。要求隔离或盲核时不得降级。

除附录边界外，报告正文和附注禁 HTML 注释、标签、缩进代码块及下划线标题。

获批后用 `--previous <旧运行目录> --confirmed` 另建运行。同模式可结转有效未变稿，重新核验。旧 v2 `slice` 同模式用 `--previous-registrations <JSON>` 导入核对后的宿主登记链，或用 `--previous-no-additions` 确认无追加。旧 `card` 核来源和卡片，重算风险，回执重签。换模式须获准，草稿和宿主回执不结转。

## 指纹与引文定位

`calc-meta` 返回实际字节 `sha256`（含 BOM 与换行）；`--record` 读单个 JSON 对象，校验 `context` 三键及字符串或空值、提示并保留扩展键，计算 `context_sha256`；有身份字段才返回 `identity_sha256`。[绑定规则](workflow-v2.md#依赖快照)

`locate-quote` 接受 `--quote` 或保留原换行的 `--quote-file`，唯一匹配才返回 `start/end`。按去 BOM 后 0 起、左闭右开的 Unicode 码点切片，保留 CRLF/LF，不用 UTF-16 下标；无匹配或多处（含重叠）报错。`check`、`next`、`locate-quote` 文本默认限 16 MiB，可用 `--max-text-bytes` 调整，超限不截断。`locator.map` 核路径、指纹及 `entry_id` 或连续物理页 `entry_ids`；权项、官方段落和图号需人工确认。[证据定位](workflow-v2.md#证据定位)

同次检查按解析路径复用指纹，最多缓存 4 份解码文本；跨次重核。输入须静止，不提供跨文件事务或并发编辑保障；新输出完整发布，拒覆盖。

## 记录与验证入口

v1 检查不等于迁移。样例：[六列事实](../examples/air-fryer/analysis.md)、[续读](../examples/session/manifest.jsonl)、[部分核图交接](../examples/eval-cases/README.md#程序回归可验项)。

`python -B -X utf8 -m unittest discover -s <skill>/tests -v` 运行程序验收。Markdown 链接回归使用已装 Node.js 和 Marked GFM 解析器，见[维护记录](../MAINTENANCE.md)；[行为题](behavior-cases.md)另验模型和耗时。
