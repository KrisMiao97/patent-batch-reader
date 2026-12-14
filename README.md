# 专利批量阅读 Skill

[English](README.en.md) · [更新记录](CHANGELOG.md) · [网站介绍](https://krismiao.com/skills/patent-batch-reader/)

阅读一篇或一批专利 PDF、DOCX 和外观设计无效决定。可以围绕一个实际问题解释结构和工作过程、比较几份文献，或学习专利权利要求和说明书的写法。结论可回查到相应文献版本、原文位置、引文和图件。

## 阅读模式

| 模式 | 适用任务 | 交付 |
| --- | --- | --- |
| 标准阅读与对比 | 单篇解读、少量文献对比或专题问答 | 按约定范围读原文，按需查看代表附图，给出技术解释或对比。 |
| 严格审计与交接 | 批量留档、可追溯审计、跨轮续读或跨 Skill 交接 | 记录来源、事实、证据和核查状态，续读时用检查点保留进度。 |

当授权范围内的候选原件超过 **10 份**，或已知 PDF 物理页数合计超过 **300 页**，通常先给目录、标题和申请线索预览，等确认阅读范围、深度和分批方式。明确授权直接全读或按既有清单续读时可直接推进。无法确认的页数标为未知。

技术专利按需核对权利要求、说明书、附图、重要表格和公式。外观无效决定逐项记录双方主张、质证、证据组合、合议组理由和图件核查情况，以文末决定主文确认结果。读取选项和材料依赖见[技能入口](patent-batch-reader/SKILL.md)和[工具说明](patent-batch-reader/references/automation.md)。

## 安装

### GitHub 通用 Release ZIP

从 [GitHub Releases](https://github.com/KrisMiao97/patent-batch-reader/releases) 下载 `patent-batch-reader-v<版本>.zip`。如需核对 ZIP 完整性，可与同一发行中的 `SHA256SUMS.txt` 比对。解压后，把整个 `patent-batch-reader/` 复制到 Codex、Claude 或其他支持 Agent Skills 的宿主的技能目录，按宿主说明启用。确认 [SKILL.md](patent-batch-reader/SKILL.md) 位于该文件夹第一层。

安装后，提供有权处理的材料和要回答的问题。例如在 Codex 中输入：

```text
使用 $patent-batch-reader 阅读这两份 PDF。说明两个方案如何固定部件，
比较装拆步骤和限制条件，并给出支持结论的权项、段落或附图。
```

### WorkBuddy 平台版

通过 [WorkBuddy 分享页](https://www.workbuddy.cn/share/asset?shareCode=HWn4SGpH98LxKEFO18qLQ7&sig=Dq8fPeGmlaHbLFzR) 按平台提示添加技能。此入口提供 WorkBuddy 专用包。

## 教学示例与使用边界

[外观无效决定教学例](patent-batch-reader/references/design-invalidity-study.md)中的两份决定、编号、产品和证据均为虚构。阅读真实案件时，请回看该案的决定正文和图件。将既有外观续读检查点切换到公开版时，重新核对原文、图证和定位。

工具仅处理本次授权范围内的材料，脚本不会自动调用外部模型或发送文件。请把案件原件、研究记录和缓存保存在技能目录之外。阅读结果用于技术研究和整理，不构成法律意见。

本仓库采用 [MIT License](LICENSE)。
