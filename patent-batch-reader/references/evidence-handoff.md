# 四项专利 Skill 的证据交接

批量阅读、专利棱镜、研发罗盘和专利审稿保留各自台账。实际读者填写小型交接 JSON，以稳定证据 ID 对应下游权项、卡片或意见。[共用底线](../SKILL.md#所有任务共同遵守)

Schema 1 示例（内容与指纹仅示格式）：

```json
{
  "schema_version": 1,
  "sources": [{
    "id": "orig-a",
    "publication": "CN123456789A",
    "version": "A 公开原中文",
    "path": "originals/CN123456789A.pdf",
    "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  }],
  "evidence": [{
    "id": "CN123456789A-claim2-e1",
    "source_id": "orig-a",
    "locations": ["PDF第2页 权2", "PDF第5页 [0024]"],
    "kind": "disclosure",
    "statement": "腔压超过阈值才打开阀",
    "conditions": {"state": "stated", "values": ["压差超过 10 kPa", "阀处于初始关闭状态"]}
  }]
}
```

- `publication` 为准确公开号含种类代码，未公开填 `null`，加 `publication_note`；`version` 记实际 A/B/U 或来稿版次。原件 ID 在交接链内稳定，独立版本各有 ID。
- `path` 相对 `--source-root`，`sha256` 核原件实际字节，不用派生文本或归一化替代。读取原件还须回封面或真实版次核身份。
- `locations` 记原件物理页、段号、权项、图号或区域，跨位置分条。`statement` 是概括或推断，与可逐字定位的连续 `source_quote` 分开；省略或拼接引文拆成连续原句。
- `kind` 区分明确披露 `disclosure`、声称效果 `claimed_effect`、推断 `inference`、测试 `test`、未知 `unknown`。`conditions.state` 为 `stated` 时列 `values`；`unknown` 可保留已知条件并用 `reason` 写缺口，`not_applicable` 也须填理由。

### 怎样交回权项纠错和分案关系

沿用事实表和证据 ID。`statement` 写实际归属、被引项，或明确的分案关系与母申请号；分别定位同版页码、项号或登记条目。各判断用相应连续原句，扫描页按图证记录所见文字。旧标签及其来源留在分析，不作公报原句。`reading_context.analysis_text` 保留取得与实读范围、未核项、歧义、缺页；封面关系已确认不等于母子差异已查。实际复核状态照录。

## 发送前根据初读记录构建

v2 任务用[正式六列事实表](records.md#初读的关键事实留档)。同一证据 ID 在 Schema 1 证据目录补齐原件身份、位置、性质和条件，可复用此前核实的目录；不从 v2 旧措辞猜造元数据。

```text
python scripts/build_handoff.py --manifest 任务清单.jsonl --task-id 任务ID --catalog 已核证据目录.json --source-root 原件目录 --output 新交接.json
```

默认选全部已登记事实引用的证据；可重复传 `--fact-id 事实ID` 选子集，并记录未选编号。支持多张正式六列表，事实 ID 跨表唯一。合理缩进、表头空白和对齐标记可接受；必须有合法 Markdown 分隔行，普通及嵌套列表/引用的围栏内示例不读。无表或空表须按实际阅读补记。单元格字面竖线用 `\|`；多证据 ID 用中英文逗号、顿号或中英文分号，可用反引号各包一项。登记的字面编号如 E01-E03 可直接用；未登记的疑似区间须逐项列出，整串和拆分均成立则报歧义。子集也须覆盖下游所需条件，不能靠关键词代选。

构建器核 v2 版本、引文、目录原件 ID 和指纹，写 v2 连续引文为 `source_quote`，不改 `statement`。目录已有不同引文、图证无 v2 引文却填非空 `source_quote`、缺证据或交接元数据、原件不可取或变化均拒绝。空图证引文不写出。Schema 1 的 `reading_context` 附所选事实、完整分析、实际阅读范围、状态、必要图件及阻塞说明；既有接收端按原字段读取。

PDF 派生文字和页图以 v2 的 `derived_from` 追溯原 PDF；目录和交接件登记原 PDF 来源 ID、公开号、版次、路径、字节指纹和位置。目录版次须符合 v2 明示版次；明确写出的物理页须在 v2 定位或渲染清单支持页内；未指物理页的段号、图号或印刷页仍可保留。逐条核载体、连续引文或实际观察、绑定链与原 PDF 字节。换 PDF 留旧 TXT/PNG 不能交接。

PDF 派生图在 v2 来源必须有 `render_manifest: {path, sha256}`，绑定 `render-pages` 生成的 `manifest.json`。核渲染清单字节、冻结的父 PDF 指纹及页图字节。多页有相同 PNG 可用 `render_page` 指明物理页。只刷新原件登记不使旧图有效；历史无可靠绑定应回源重渲染并核看。原生 TXT 和独立图片按直接来源核。

无连续引文的图片在目录用 `media_kind: "image"`，及 `visual_review` 中 `checked: true`、真实 `reviewer`、所见 `observation`；来源 ID 和字节须相符。`progress.figures` 为 `partial` 时，只交在 `required_materials` 中唯一对应一条 `checked: true` 的图片；同来源对应多件须按独立图片来源登记，不复用观察。`complete` 仍须全部必要图已核、本来源已核且有目录观察。缺可靠绑定或未核不得交该条。保留 `reading_context.progress.figures` 和缺口，接收方仍要据位置复核图像及语义。

## 接收、更新与回查

首次用待采纳件作两个输入，核当前原件字节；再看位置、条件和结论，另存已采纳快照和本地 ID 对应。后续用旧快照和新交接件对比：

```text
python scripts/evidence_handoff.py 先前已采纳.json 本次.json --source-root 原件所在目录
```

退码 `0` 为字段和当前指纹一致，`1` 为新增、丢失或变化，`2` 为格式无效、路径非法或输入不可读。按 `evidence_to_recheck` 及本地映射检查受影响权项、卡片、意见或专题。原件缺失、指纹变化、证据替换或条件缩减都需处理；旧快照和旧复核留历史，回查后才另存新采纳件。正文丢失必要条件，即使交接文件未改也须指出。
