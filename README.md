# 专利批量阅读 · Patent Batch Reader

<p align="center"><img src="./assets/readme/hero.svg" width="100%" alt="专利批量阅读 Skill v2026.12.13。阅读专利 PDF、DOCX 和外观设计无效决定，按版本、位置或图件回查。右侧虚构纯文字样例展示第二实施例的出口端和卡扣、权 1 未写出口端，以及减少油烟仅属申请人声称。"></p>

[English](README.en.md) · [网站介绍](https://krismiao.com/skills/patent-batch-reader/) · [更新记录](CHANGELOG.md)

给定一篇或一批专利 PDF、DOCX 或外观设计无效决定，围绕你的问题解释结构和工作过程、比较技术方案，或学习权利要求和说明书的写法。需要核对结论时，可以沿文献版本找回支持它的段落、权项或图件。

## 示例｜空气炸锅的过滤组件装在哪里？

<p align="center"><img src="./assets/readme/proof-evidence.svg" width="100%" alt="虚构纯文字空气炸锅样例。权 1 的 E05 对应 F06，写过滤组件在出风通道内，未限定出口端或卡扣。权 2 的 E06 对应 F07，引用权 1 并增加卡扣固定，仍未写出口端。第二实施例 [0021] 的 E02 支持 F02 出口端与 F03 卡扣固定。第三实施例 [0024] 的 E07 支持 F08 改用螺钉连接。[0023] 的 E04 对应 F05，减少油烟是申请人声称，全文无测试数据。"></p>

样例来自虚构教学文本中文第 1 版，全篇为文字。阅读记录用 `E` 编号定位原文证据，用 `F` 编号记录证据支持的事实或声称。

- **看权利要求。** 权 1（`E05 → F06`）只写过滤组件在出风通道内，未限定出口端或卡扣。权 2（`E06 → F07`）引用权 1，并增加卡扣固定，两项权利要求都未写出口端。
- **看实施例。** 第二实施例 [0021]（`E02`）分别写了出口端位置（`F02`）和卡扣固定（`F03`）。第三实施例 [0024]（`E07 → F08`）仅交代改用螺钉连接。
- **看效果依据。** [0023]（`E04 → F05`）中，申请人声称第二实施例可减少随排气排出的油烟。样例全文没有测试数据。

[查看完整阅读记录](patent-batch-reader/examples/air-fryer/analysis.md) · [对照样例原文](patent-batch-reader/examples/air-fryer/source.txt)

## 怎么读｜先选模式，再确认规模

<p align="center"><img src="./assets/readme/workflow-modes.svg" width="100%" alt="先选默认的标准阅读与对比，或按需留档、续读和交接的严格审计与交接。两种模式共用规模门禁，授权候选原件超过 10 份或已知 PDF 物理页合计超过 300 页时先交预览，等确认范围、深度与分批。页数未知如实记录。仅在明示“全量直接跑”、“无需确认”、“不必预览直接全读”，或确实沿已有清单续读时免停。确认范围后逐篇初读，按需回查原文和代表附图，隔离依宿主能力与授权。外观无效决定核争点、证据与图件，以文末决定主文确认结果。"></p>

1. **选模式。** 一两份材料的解读、少量对比或专题问答，默认用**标准阅读与对比**，十份以内无须强制建台账。批量审计、留档、跨轮续读或跨 Skill 交接用**严格审计与交接**，按任务使用技术六列事实表、续读检查点或 Schema 1 证据交接格式。外观无效决定按案件记录。
2. **确认规模。** 两种模式都只统计授权候选原件。**超过 10 份**，或已知 PDF 物理页数合计**超过 300 页**，即先交目录、标题与申请线索预览，等确认范围、深度与分批。页数无法确认时记为“未知”，不计为 0。仅在明示“全量直接跑”、“无需确认”、“不必预览直接全读”，或确实沿已有清单续读时免停。
3. **逐篇读并回查。** 两种模式都逐篇初读，按需回查本版原文和代表附图。技术结论涉及表格或公式时，也回看相关原页。会话隔离按宿主能力与授权执行。读外观设计无效决定时，逐项记录争点、双方主张与质证、证据组合、合议组理由和图件核查情况，以文末的**决定主文**确认结果。

[技能入口](patent-batch-reader/SKILL.md) · [工具说明](patent-batch-reader/references/automation.md)

## 安装与第一次阅读

### WorkBuddy 平台版

打开 [WorkBuddy 分享页](https://www.workbuddy.cn/share/asset?shareCode=HWn4SGpH98LxKEFO18qLQ7&sig=Dq8fPeGmlaHbLFzR)，按平台提示添加专用包。

WorkBuddy 分享页是独立更新渠道，许可按该渠道发布时随附的条款执行。

### GitHub 通用 Release ZIP

1. 从同一个 [GitHub 发行页面](https://github.com/KrisMiao97/patent-batch-reader/releases) 下载文件名以 `patent-batch-reader-v` 开头的 ZIP 和 `SHA256SUMS.txt`。
2. 计算 ZIP 的 SHA-256，与 `SHA256SUMS.txt` 中同名条目的值比对。解压后确认 `SKILL.md` 位于 `patent-batch-reader/` 的第一层。
3. 将整个 `patent-batch-reader/` 文件夹复制到 Codex、Claude 或其他支持 Agent Skills 的宿主的技能目录，按宿主说明启用。

下载前请核对所选版本的许可。本次切换提交及以后沿用该协议的版本适用[新版许可协议](LICENSE)。切换前最后一个 MIT 提交 `499ab44a930d4776167a26d5c34748f893a0815c`、已发布的 [v2026.12.23-r1](https://github.com/KrisMiao97/patent-batch-reader/releases/tag/v2026.12.23-r1) 及更早的 MIT 发行包，仍按当时随附的 [MIT 许可](https://github.com/KrisMiao97/patent-batch-reader/blob/499ab44a930d4776167a26d5c34748f893a0815c/LICENSE) 执行。遵守原 MIT 条件即可继续依法使用、分发或转售这些历史副本。

添加有权处理的材料，再发出第一条提示词。以下写法以 Codex 为例，可直接复制。

```text
使用 $patent-batch-reader
阅读这两份 PDF。
说明两个方案各用什么部件固定、
如何装拆，以及在什么条件下适用。
给出支持结论的权项、段落或附图。
```

## 继续探索

- [外观无效决定教学例](patent-batch-reader/references/design-invalidity-study.md)中，两份决定及其编号、产品和证据均为虚构。阅读真实案件时，以该案的决定正文和图件为依据。将既有外观续读检查点切换到公开版时，重新核对原文、图证和定位。
- [评测样例](patent-batch-reader/examples/eval-cases/README.md)提供可读的材料、问题和评分依据。

脚本只处理本次授权范围内的材料，不自动调用外部模型或外发文件。将原件、研究记录和缓存保存在技能目录之外。阅读结果用于技术研究和整理，不构成法律意见。

<p align="center">
  <a href="https://github.com/oil-oil/beautify-github-readme"><img src="./assets/readme/made-with-beautify.svg" width="300" alt="README made with beautify-github-readme"></a>
</p>

## 许可协议与商业授权

本项目采用[《KrisMiao 自用免费与受限分发许可协议 v1.0》](LICENSE)。版权所有 Copyright (c) 2026 KrisMiao。中英文文本如有理解差异，以中文文本为准。

- **免费自用。** 个人、公司、高校、科研院所、律所和专利代理机构可在自控设备或私有环境中免费自用。合规专业交付也适用。专业人员须逐案实质核验、独立判断并承担交付责任，客户仅获得最终成果及查看或展示所必需的嵌入资源和查看权，相关声明须保留。
- **原样分享。** 可以免费镜像完整、未修改的官方副本，须保留完整许可、版权及第三方声明，并醒目标明官方仓库链接和对应版本。分享者不得从中获得直接或间接商业利益，包括广告分成和获客引流。
- **须另获书面授权。** 出售或转卖、向第三方提供托管服务（含 SaaS、API、智能体或代跑服务）、打包进收费课程或付费社群、对外商业集成或贴牌，以及公开分发修改版或衍生版，均须事先取得书面授权。代码托管平台上的正常原样 Fork 及向上游提 PR 的协作按协议允许的范围进行。

申请商业授权请通过 [KrisMiao 官网](https://krismiao.com) 联系。询价或洽谈本身不构成授权，以正式签署的书面协议为准。

本协议自本次切换提交起向前生效，适用于此后继续采用本协议的版本。切换前最后一个 MIT 提交 `499ab44a930d4776167a26d5c34748f893a0815c`、已发布的 [v2026.12.23-r1](https://github.com/KrisMiao97/patent-batch-reader/releases/tag/v2026.12.23-r1) 及更早的 MIT 发行包，仍受当时随附的 [MIT 许可](https://github.com/KrisMiao97/patent-batch-reader/blob/499ab44a930d4776167a26d5c34748f893a0815c/LICENSE) 约束。历史授权继续有效，遵守原 MIT 条件即可依法使用、分发或转售既有历史副本。WorkBuddy 分享页是独立更新渠道，按其发布时随附的条款执行。

### 社区贡献

自愿提交 PR、补丁或明确供合并入库的代码时，贡献者保留版权，并授予 KrisMiao 永久双许可权，允许其在本协议和独立商业授权下使用该贡献。普通 Issue 提问、缺陷反馈及未明确供合并入库的附件不自动纳入。
