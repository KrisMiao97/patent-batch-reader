# Patent Batch Reader

[简体中文](README.md) · [Changelog](CHANGELOG.md) · [Project website](https://krismiao.com/skills/patent-batch-reader/)

Read individual documents or batches of patent PDFs, DOCX files, and design patent invalidity decisions. Use the skill to explain how a mechanism works, compare technical approaches, or study how claims and descriptions are drafted. Findings can be checked against the relevant document version, passage, quotation, or figure.

## Reading modes

| Mode | Typical use | Output |
| --- | --- | --- |
| Standard reading and comparison | Single documents, small batches, and focused questions | Read the agreed material, inspect representative figures as needed, and explain the technology or compare approaches. |
| Strict audit and handoff | Batch audit, traceable records, resuming work, or handing findings to another skill | Preserve sources, findings, evidence, and review status. Use checkpoints when work spans sessions. |

When the authorized set exceeds **10 candidate source documents** or **300 known physical PDF pages**, the skill normally previews the file list, titles, and application clues and waits for confirmation of scope, depth, and batching. It can proceed with explicit approval to read the entire set or when resuming from an agreed inventory. Unknown page counts are recorded as unknown.

For technical patents, inspect claims, descriptions, figures, tables, and formulas as needed. For design patent invalidity decisions, record the parties' arguments, challenges to evidence, combinations of designs, the panel's reasoning, and which figures were checked. Use the operative part at the end to confirm the outcome. See the [skill entry point](patent-batch-reader/SKILL.md) and [tool guide](patent-batch-reader/references/automation.md) for reading options and document dependencies.

## Installation

### GitHub Release ZIP

Download `patent-batch-reader-v<version>.zip` from [GitHub Releases](https://github.com/KrisMiao97/patent-batch-reader/releases). You can compare its checksum against `SHA256SUMS.txt` from the same release. Extract it and copy the entire `patent-batch-reader/` folder into the skills directory for Codex, Claude, or another host that supports Agent Skills. Follow the host's activation instructions and keep [SKILL.md](patent-batch-reader/SKILL.md) at the top level of the copied folder.

In Codex, for example, ask:

```text
Use $patent-batch-reader to read these two PDFs. Explain how each design
secures the part, compare assembly and removal, and cite the claims,
passages, or figures that support the comparison.
```

### WorkBuddy edition

Open the [WorkBuddy share page](https://www.workbuddy.cn/share/asset?shareCode=HWn4SGpH98LxKEFO18qLQ7&sig=Dq8fPeGmlaHbLFzR) and follow the platform's instructions to add the WorkBuddy edition.

## Examples and scope

The two decisions, identifiers, products, and evidence in the [design invalidity exercise](patent-batch-reader/references/design-invalidity-study.md) are fictional. Use the actual decision and figures when studying a real case. When migrating an existing design case checkpoint to the public edition, recheck the source text, figures, and locations.

The scripts process authorized material and do not call external models or transmit files automatically. Keep source documents, research records, and caches outside the skill directory. The output supports technical research and documentation and does not constitute legal advice.

The repository uses the [MIT License](LICENSE).
