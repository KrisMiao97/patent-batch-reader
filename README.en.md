# Patent Batch Reader

<p align="center"><img src="./assets/readme/hero-en.svg" width="100%" alt="Patent Batch Reader Agent Skill v2026.12.13. Read patent PDFs, DOCX files, and design patent invalidity decisions, then trace findings to a version, passage, or figure. A fictional text-only specimen shows the outlet and clip in embodiment 2, the absence of an outlet limitation in claim 1, and the applicant's claim about reducing oil fumes."></p>

[简体中文](README.md) · [Project website](https://krismiao.com/skills/patent-batch-reader/) · [Changelog](CHANGELOG.md)

Read one document or a batch of patent PDFs, DOCX files, and design patent invalidity decisions. Use the skill to explain a mechanism, compare technical approaches, or study how claims and descriptions are drafted. Trace findings back to the relevant document version, claim, passage, or figure.

## Example · Where does the air fryer filter sit?

<p align="center"><img src="./assets/readme/proof-evidence-en.svg" width="100%" alt="Fictional text-only air fryer example. Claim 1 (E05 to F06) places the filter assembly inside the exhaust duct without specifying the outlet or a clip. Claim 2 (E06 to F07) depends on claim 1 and adds clip fastening, with no outlet limitation. Embodiment 2 at [0021] (E02) supports the outlet location (F02) and clip fastening (F03). Embodiment 3 at [0024] (E07 to F08) only describes switching to screws. At [0023] (E04 to F05) the applicant claims reduced oil fumes. The full example gives no test data."></p>

The fictional teaching text is the first Chinese version and contains only text. The reading record uses `E` IDs to locate evidence in the source and `F` IDs to record the facts or assertions that evidence supports.

- **Claims.** Claim 1 (`E05 → F06`) specifies a filter assembly inside the exhaust duct without specifying the outlet end or a clip. Claim 2 (`E06 → F07`) depends on claim 1 and adds clip fastening. Neither claim specifies the outlet end.
- **Embodiments.** Embodiment 2 at [0021] (`E02`) discloses the outlet location (`F02`) and clip fastening (`F03`) as separate facts. Embodiment 3 at [0024] (`E07 → F08`) only describes switching to screws.
- **Effect.** At [0023] (`E04 → F05`), the applicant claims that embodiment 2 reduces oil fumes carried out with the exhaust. The full example gives no test data.

[Full reading record](patent-batch-reader/examples/air-fryer/analysis.md) · [Teaching text](patent-batch-reader/examples/air-fryer/source.txt)

## How it works · Choose a mode and confirm the scope

<p align="center"><img src="./assets/readme/workflow-modes-en.svg" width="100%" alt="Choose standard reading and comparison by default, or strict audit and handoff for records, checkpoints, and sharing evidence. Both modes pause for a scope preview above 10 authorized candidate source documents or 300 known physical PDF pages. Wait for scope, depth, and batching confirmation. Record unknown counts as unknown. Skip the pause only when the user explicitly asks to read the full set directly, skip confirmation, or read the full set without a preview, or when actually resuming from an existing inventory. Read each document and check the source and representative figures as needed. Isolation depends on host capabilities and authorization. In design invalidity decisions, review the issues, evidence, and figures, and confirm the outcome in the final operative part."></p>

1. **Choose a reading mode.** Use **standard reading and comparison** by default for one or two documents, small comparisons, or focused questions. Up to 10 documents can be read without a mandatory ledger. Use **strict audit and handoff** for batch audits, recordkeeping, resuming across sessions, or handing evidence to another skill. Use the six-column technical findings table, checkpoints, or Schema 1 evidence handoff format as needed. Design invalidity decisions use case records.
2. **Check the size of the authorized set.** In either mode, pause above **10 authorized candidate source documents** or **300 known physical PDF pages**. Present a preview of the file list, titles, and patent application clues. Wait for confirmation of scope, depth, and batching. Record unconfirmed page counts as unknown and exclude them from the known-page total. Skip the pause only when the user explicitly asks to read the full set directly, skip confirmation, or read the full set without a preview, or when actually resuming from an existing inventory.
3. **Read each document and verify findings.** In either mode, read each document and check its source version and representative figures as needed. Check original pages when a finding depends on tables or formulas. Session isolation depends on host capabilities and authorization. For design patent invalidity decisions, record the disputed issues, each party's arguments and challenges to evidence, evidence combinations, the panel's reasoning, and the figures checked. Confirm the outcome in the **operative part**, where the decision states its result.

[Skill entry point](patent-batch-reader/SKILL.md) · [Tool guide](patent-batch-reader/references/automation.md)

## Install and read your first documents

### WorkBuddy edition

Open the [WorkBuddy share page](https://www.workbuddy.cn/share/asset?shareCode=HWn4SGpH98LxKEFO18qLQ7&sig=Dq8fPeGmlaHbLFzR) and follow the platform's instructions to add the WorkBuddy package.

The WorkBuddy share page is an independent update channel. The terms supplied with its release apply.

### GitHub Release ZIP

1. Download the ZIP whose filename starts with `patent-batch-reader-v` and `SHA256SUMS.txt` from the same [GitHub release](https://github.com/KrisMiao97/patent-batch-reader/releases).
2. Compute the ZIP's SHA-256 and compare it with the entry for that file in `SHA256SUMS.txt`. Extract the ZIP and check that `SKILL.md` is at the top level of the `patent-batch-reader/` folder.
3. Copy the entire `patent-batch-reader/` folder to the skills directory for Codex, Claude, or another host that supports Agent Skills. Follow the host's activation instructions.

Check the license for the version you download. The [new license](LICENSE) applies starting with the commit that adopts it and to later versions that retain it. The last MIT commit, `499ab44a930d4776167a26d5c34748f893a0815c`, the published [v2026.12.23-r1 release](https://github.com/KrisMiao97/patent-batch-reader/releases/tag/v2026.12.23-r1), and earlier MIT release archives remain governed by the [MIT License](https://github.com/KrisMiao97/patent-batch-reader/blob/499ab44a930d4776167a26d5c34748f893a0815c/LICENSE) supplied at the time. You may continue to lawfully use, distribute, or resell those historical copies under the original MIT terms.

Attach documents you are authorized to process and submit your first prompt. In Codex, you can copy this example.

```text
Use $patent-batch-reader to read
these two PDFs. Explain how each
design secures the part and compare
assembly and removal. Cite claims,
passages, or figures as evidence.
```

## Further examples and scope

- The two decisions, identifiers, products, and evidence in the [design invalidity exercise](patent-batch-reader/references/design-invalidity-study.md) are fictional. Use the actual decision and figures when studying a real case. When resuming a design case from an existing checkpoint in the public edition, recheck the source text, figure evidence, and locations.
- The [evaluation cases](patent-batch-reader/examples/eval-cases/README.md) provide sample documents, prompts, and scoring criteria.

The scripts process only authorized material. They do not automatically call external models or transmit files. Keep source documents, research records, and caches outside the skill directory. The output supports technical research and documentation and does not constitute legal advice.

<p align="center">
  <a href="https://github.com/oil-oil/beautify-github-readme"><img src="./assets/readme/made-with-beautify.svg" width="300" alt="README made with beautify-github-readme"></a>
</p>

## License and commercial licensing

This project uses the [KrisMiao Free Internal Use & Restricted Redistribution License v1.0](LICENSE). Copyright (c) 2026 KrisMiao. The Chinese text prevails if interpretations of the Chinese and English texts differ.

- **Free internal use.** Individuals, companies, universities, research institutes, law firms, and patent agencies may use the work free of charge on equipment or in private environments they control. This includes permitted professional deliverables. A human professional must substantively review each matter, exercise independent judgment, and take responsibility for the result. Clients receive only the final deliverable and the embedded resources and view-only rights strictly necessary to view or present it, with applicable notices preserved.
- **Verbatim sharing.** You may mirror complete, unmodified official copies free of charge. Preserve the full license, copyright and third-party notices, and prominently identify the official repository link and exact version. Distributors may derive no direct or indirect commercial benefit, including ad revenue sharing or lead generation.
- **Prior written authorization required.** Selling or reselling the work, offering it to third parties as a hosted service (including SaaS, APIs, agents, or human-intermediated on-demand service), bundling it into paid courses or communities, commercial integration for third parties or white-labeling, and public redistribution of modified or derivative versions all require prior written authorization. Standard verbatim forks on code hosting platforms and upstream pull requests are permitted within the license terms.

For commercial licensing, contact KrisMiao through the [official website](https://krismiao.com). An inquiry or discussion does not grant authorization. Commercial rights take effect under a formally signed written agreement.

This license applies starting with the commit that adopts it and to later versions that retain it. The last MIT commit, `499ab44a930d4776167a26d5c34748f893a0815c`, the published [v2026.12.23-r1 release](https://github.com/KrisMiao97/patent-batch-reader/releases/tag/v2026.12.23-r1), and earlier MIT release archives remain governed by the [MIT License](https://github.com/KrisMiao97/patent-batch-reader/blob/499ab44a930d4776167a26d5c34748f893a0815c/LICENSE) supplied at the time. Those earlier grants remain valid, and you may continue to lawfully use, distribute, or resell existing historical copies under the original MIT terms. The WorkBuddy share page is an independent update channel governed by the terms supplied with its release.

### Community contributions

If you voluntarily submit a pull request, patch, or code expressly intended for inclusion, you retain copyright and give KrisMiao perpetual dual-licensing rights to use your contribution under both this license and separate commercial licenses. Ordinary issue questions, bug reports, and attachments without express intent for inclusion are outside this provision by default.
