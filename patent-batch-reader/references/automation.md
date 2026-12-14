# 工具用法与兼容性

核心使用 Python 3.10+ 标准库。预检和渲染各自探测已装后端，不自动安装、OCR 或调用模型。[共用底线](../SKILL.md#所有任务共同遵守)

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

只统计授权范围内的候选原件。超过 10 份，或已知 PDF 物理页数合计超过 300 页，即触发；两项均未超过才不因规模停。11 份或已知合计 301 页即触发；超过 10 份不探页，其余有界探查 PDF 物理页，不能确认的记“页数未知”，不得当 0 页或已完成。仅明示“全量直接跑”“无需确认”“不必预览直接全读”或确在已有清单上断点续读可免停；仅给文件夹路径、列文件、泛称“批量阅读”“总结核心方案”不豁免。`scope-preview` 返回 `requires_confirmation: true` 且不豁免时，必须立刻停止，不得调用 `preflight`、提取全文或派发初读；用已有结果交《目录与标题/申请线索聚类预览》，等待用户确认范围、深度与分批。全读不授予并行，并行另需授权、上限和宿主能力。

预览不哈希、不提正文。扫描 PDF、DOC、DOCX、TXT、MD，跳过输出/缓存/评测、工作目录与辅助笔记。三种目录扫描均跳过 `~$*`、`.~lock.*`。仅 `scope-preview` 和 `init-manifest` 可显式纳入受支持的锁文件并提示。`inventory` 只收目录，传文件退 2。仅探 ≤16 MiB 的 PDF，失败标未知。`possible_application_number_groups` 仅按完整显式 CN 申请号提示同一申请，有号种、国别或校验位歧义则排除；不合并原件或改分母。

`init-manifest` 可填 `--question`、`--scope`、`--instructions-version`。拒绝重解析点、重复输入、无件、读错或 Windows 跨盘相对路径，退 2 且不写部分清单。路径 ID 稳定并保留 Unicode 物理差异。初始待办，未知上下文为 `null`，依赖不全。

## 材料预检与缓存

`--backend auto|pypdf|pymupdf|pypdfium2`：auto 依序试，仅模块未装才回退。TXT/MD 去 BOM 保留换行。外转 DOC 保持源目录只读，转换到独立目录，逐件登记源/产物 SHA-256 与转换器版本。Office COM 保留受保护视图、禁宏与外链防护；遇阻记缺口，逐件独立实例，仅清理本次进程。

缓存含文字、定位、图片和清单，核文件集合与指纹，发布、命中及竞态复核原件。物理页非印刷页，XML 段非官方段。`notices` 含纯版式页眉页脚，不单独退 1。实质文字、编号、图、未知结构及脚注、尾注、批注进 `warnings` 退 1。新 DOCX 独立缓存，旧目录可校验，缺项留未知。坏缓存不覆盖。`locator.json` 的 `image_anchors` 只列媒体、出处及段位；邻文仅供回查。

硬上限：原件或展开 DOCX 128 MiB、PDF 1000 页、可检查单页流 16 MiB、文本 16 MiB、图片 512 张及 64 MiB，PDF 图像 1600 万像素且每边 ≤16384。DOCX 限成员、节点、深度、段落和引用，拒绝 DTD/实体。`--max-pages`、`--max-page-stream-bytes`、`--max-text-bytes`、`--max-images`、`--max-image-bytes` 可收紧。`--min-page-chars` 调整低文字量提示阈值。超限不发布缓存。

- pypdf 核编码及解码流，普通 Flate 限额预解压，多重滤镜及图像未必能预知展开量。
- PyMuPDF 核编码、解码页流及输出量。
- PDFium 拒无效交叉引用表或隐式修复，旧缓存须重建。限字符、文本、图像像素与原始流。原始流不算已核图；上述限额不等同于进程内存隔离。

## PDF 物理页渲染

标准模式按需渲染并核看 2–4 页关键附图。先将同族或分案的说明书与图页核对一致，再只看代表件；不得重复逐页打开相同附图。差异或扫描影响判断时加看对应原页，保留必要图表及实查范围。2–4 页不是严格模式硬上限。

`render-pages <PDF> --pages 1,12-16 --cache-dir <目录> [--dpi 150] [--backend auto] [--max-pages 20]`。物理页从 1 起，排序去重；越界、超限、无后端或坏缓存退 2。DPI 1–1200，每边 ≤16384 像素，总计 ≤5000 万像素，PDF ≤128 MiB。auto 依次 `pypdfium2`、同版 `pdftoppm` 与 `pdfinfo`、`pymupdf`。原 PDF 字节、后端和版本、DPI、页码、引擎版本区分缓存。原子发布 PNG 与 `manifest.json`（物理页、相对路径、宽高、SHA-256）；复用核指纹，坏缓存改新目录。`rendered_only: true` 不等于核图。

## 单件派发包

`dispatch-prompt <manifest.jsonl> <task_id> [--mode initial|resume] [--checkpoint <文件>] [--preflight-dir <目录>] [--task-type general|drafting|design-invalidity]`。只支持纳入的 v2 任务，以 JSONL 顶层 ID 定位，单行 ≤16 MiB。核本篇来源、图件入口和缺口；源变化、缺文件、目标不存在或排除、坏检查点等退 2。共用规范在允许输入内，按类型添专项，未指定取记录 `task_type`，否则 general；外观不套技术六类。由宿主[实际隔离](reading-method.md#专利初读的派发与交回)。

resume 模式必给同篇检查点。只核分析指纹声明，不开旧分析。过期仅列变化并要求回源，不发旧定位。`checkpoint` 和 `resume` 可加一致的 `--task-type`；类型或专项指南指纹改变则待核。只能用 `--preflight-dir` 指向已绑本篇的一份缓存，只准开包内列明文件。

## 指纹与引文定位

`calc-meta` 返回实际字节 `sha256`（含 BOM 与换行）；`--record` 读单个 JSON 对象，校验 `context` 三键及字符串或空值、提示并保留扩展键，计算 `context_sha256`；有身份字段才返回 `identity_sha256`。[绑定规则](workflow-v2.md#依赖快照)

`locate-quote` 接受 `--quote` 或保留原换行的 `--quote-file`，唯一匹配才返回 `start/end`。按去 BOM 后 0 起、左闭右开的 Unicode 码点切片，保留 CRLF/LF，不用 UTF-16 下标；无匹配或多处（含重叠）报错。`check`、`next`、`locate-quote` 文本默认限 16 MiB，可用 `--max-text-bytes` 调整，超限不截断。`locator.map` 核路径、指纹及 `entry_id` 或连续物理页 `entry_ids`；权项、官方段落和图号需人工确认。[证据定位](workflow-v2.md#证据定位)

同次检查按解析路径复用指纹，最多缓存 4 份解码文本；跨次重核。输入须静止，不提供跨文件事务或并发编辑保障；新输出完整发布，拒覆盖。

## 记录与验证入口

v1 可检查 `status/sources/analysis/evidence/review`，不等于 v2 迁移。示例：[空气炸锅分析](../examples/air-fryer/analysis.md)、[清单](../examples/air-fryer/manifest.jsonl)、[目录](../examples/air-fryer/catalog.json)（任务 `teaching-air-fryer`，样例目录作原件根）、[续读清单](../examples/session/manifest.jsonl)、[部分核图交接](../examples/eval-cases/README.md#程序回归可验项)。按[构建说明](evidence-handoff.md#发送前根据初读记录构建)写到技能目录外。

`python -B -X utf8 -m unittest discover -s <skill>/tests -v` 运行程序验收。Markdown 链接回归使用已装 Node.js 和 Marked GFM 解析器，见[维护记录](../MAINTENANCE.md)；[行为题](behavior-cases.md)另验模型和耗时。
