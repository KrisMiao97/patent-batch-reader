"""Operational regression cases. No claim of model comprehension evaluation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlsplit
import zipfile
import zlib
from types import SimpleNamespace
from threading import Barrier

SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import reader_tools as rt
import workflow_v2 as wf
import materials as mt
from build_handoff import fact_table


REMOVED_GUIDE = "focused-research.md"
RELEASE_PATHS = frozenset("""
SKILL.md
MAINTENANCE.md
agents/openai.yaml
examples/air-fryer/analysis.md
examples/air-fryer/catalog.json
examples/air-fryer/manifest.jsonl
examples/air-fryer/source.txt
examples/eval-cases/01-multiple-dependent-claim/prompt.md
examples/eval-cases/01-multiple-dependent-claim/rubric.json
examples/eval-cases/01-multiple-dependent-claim/source.txt
examples/eval-cases/02-divisional-cover-only/prompt.md
examples/eval-cases/02-divisional-cover-only/rubric.json
examples/eval-cases/02-divisional-cover-only/source.txt
examples/eval-cases/03-dual-indep-mutually-exclusive/prompt.md
examples/eval-cases/03-dual-indep-mutually-exclusive/rubric.json
examples/eval-cases/03-dual-indep-mutually-exclusive/source.txt
examples/eval-cases/04-partial-figures-handoff/analysis.md
examples/eval-cases/04-partial-figures-handoff/catalog.json
examples/eval-cases/04-partial-figures-handoff/figure-1.png
examples/eval-cases/04-partial-figures-handoff/manifest.jsonl
examples/eval-cases/04-partial-figures-handoff/prompt.md
examples/eval-cases/04-partial-figures-handoff/rubric.json
examples/eval-cases/04-partial-figures-handoff/source.txt
examples/eval-cases/05-divisional-official-filing-date/prompt.md
examples/eval-cases/05-divisional-official-filing-date/rubric.json
examples/eval-cases/05-divisional-official-filing-date/source.txt
examples/eval-cases/README.md
examples/session/analysis.md
examples/session/checkpoint-state.json
examples/session/manifest.jsonl
examples/session/source.txt
examples/session/topics.jsonl
references/automation.md
references/behavior-cases.md
references/design-invalidity-study.md
references/distillation-validation.md
references/drafting-study.md
references/evidence-handoff.md
references/reading-method.md
references/records.md
references/review-and-synthesis.md
references/workflow-v2.md
scripts/build_handoff.py
scripts/dispatch_prompt.py
scripts/evidence_handoff.py
scripts/materials.py
scripts/reader_tools.py
scripts/workflow_v2.py
tests/test_build_handoff.py
tests/test_dispatch_prompt.py
tests/test_reader_tools.py
tests/test_render_pages.py
tests/test_workflow_v2.py
""".strip().splitlines())
RELEASE_MARKDOWN = frozenset(path for path in RELEASE_PATHS if path.endswith(".md"))
SCALE_RULE = (
    "requires_confirmation: true", "必须立刻停止", "不得调用", "preflight", "等待用户确认",
    "文件夹路径", "总结核心方案", "全量直接跑", "断点续读",
    "10 份", "11 份", "300 页", "301 页", "页数未知", "或派发初读", "全读不授予并行",
)
SCALE_TRIGGER = (
    "超过 10 份，或已知 PDF 物理页数合计超过 300 页，即触发；两项均未超过才不因规模停。"
)
FIGURE_RULE = (
    "2–4 页", "代表件", "核对一致", "不得重复逐页", "必要图表", "差异", "扫描",
    "加看对应原页", "不是严格模式硬上限",
)


def required_paragraph(test, document, heading, phrases):
    """Require a whole instruction in the entry section, not scattered keywords."""
    section = re.split(rf"(?m)^## {re.escape(heading)}\s*$", document, maxsplit=1)
    test.assertEqual(len(section), 2, f"Missing document section: {heading}")
    section = re.split(r"(?m)^## ", section[1], maxsplit=1)[0]
    paragraphs = re.split(r"\n[ \t]*\n", section.strip())
    matches = [p for p in paragraphs if all(phrase in p for phrase in phrases)]
    test.assertTrue(matches, f"No complete instruction in {heading!r}: {phrases!r}")
    return matches[0]


def required_scale_paragraph(test, document, heading):
    paragraph = required_paragraph(test, document, heading, SCALE_RULE)
    # Start at a sentence boundary so a negation prefixed to the trigger
    # cannot still satisfy the substring check.
    test.assertRegex(paragraph, r"(?:^|。)" + re.escape(SCALE_TRIGGER))
    return paragraph


def release_files(root):
    ignored = {".git", "node_modules", "__pycache__"}
    paths = set()
    for directory, subdirs, files in os.walk(root):
        subdirs[:] = [name for name in subdirs if name.casefold() not in ignored]
        for name in files:
            path = Path(directory) / name
            if name.casefold() != ".git" and path.suffix.casefold() != ".pyc":
                paths.add(path.relative_to(root).as_posix())
    return paths


# Use a GFM lexer for Markdown syntax. Only validation of repository links and
# GitHub's heading IDs is custom. Production tools do not use Node or Marked.
MARKDOWN_TOKENS = r"""
const fs = require("node:fs");
const {pathToFileURL} = require("node:url");
(async () => {
  const options = {paths: [process.argv[2], process.cwd()]};
  let modulePath;
  try {
    modulePath = require.resolve(process.argv[1], options);
  } catch (error) {
    if (error.code !== "MODULE_NOT_FOUND" || !process.argv[3]) throw error;
    modulePath = require.resolve(process.argv[3], options);
  }
  const marked = await import(pathToFileURL(modulePath).href);
  const docs = JSON.parse(fs.readFileSync(0, "utf8"));
  const result = Object.fromEntries(Object.entries(docs).map(([file, source]) => {
    const headings = [], links = [], html = [];
    marked.walkTokens(marked.lexer(source, {gfm: true}), token => {
      if (token.type === "heading") headings.push(marked.Parser.parseInline(token.tokens));
      if (token.type === "link" || token.type === "image") links.push(token.href);
      if (token.type === "html") html.push(token.raw);
    });
    return [file, {headings, links, html}];
  }));
  process.stdout.write(JSON.stringify(result));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


def markdown_tokens(documents, skill_root=SKILL_ROOT):
    bundled = (Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node")
    bundled_node = bundled / "bin" / ("node.exe" if os.name == "nt" else "node")
    bundled_marked = bundled / "node_modules/marked"
    node = str(bundled_node) if bundled_node.is_file() else shutil.which("node")
    if node is None:
        raise AssertionError("Markdown link regression requires an installed Node.js and Marked (GFM).")
    override = os.environ.get("PATENT_READER_MARKED_MODULE")
    fallback = str(bundled_marked) if not override and bundled_marked.is_dir() else ""
    result = subprocess.run([node, "-e", MARKDOWN_TOKENS, override or "marked", str(skill_root), fallback],
                            input=json.dumps(documents),
                            encoding="utf-8", capture_output=True, timeout=30)
    if result.returncode:
        raise AssertionError("Markdown GFM parser failed. Set PATENT_READER_MARKED_MODULE to the "
                             f"installed Marked package or entry point.\n{result.stderr}")
    return json.loads(result.stdout)


class HeadingText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


class HtmlAnchorIds(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        self.ids.update(value for key, value in attrs
                        if value and (key == "id" or (tag == "a" and key == "name")))


def heading_ids(headings):
    used = set()
    next_suffix = {}
    for html in headings:
        rendered = HeadingText()
        rendered.feed(html)
        rendered.close()
        title = "".join(rendered.parts).lower()
        # Preserve letters (including Han), numbers, marks, hyphens and
        # underscores. A run of ASCII spaces makes a run of hyphens.
        slug = "".join(ch for ch in title if ch in " _-" or unicodedata.category(ch)[0] in "LMN")
        slug = slug.replace(" ", "-")
        candidate = slug
        while candidate in used:
            index = next_suffix.get(slug, 1)
            next_suffix[slug] = index + 1
            candidate = f"{slug}-{index}"
        used.add(candidate)
    return used


def exact_document_path(root, source, relative, *, from_root=False):
    current = root if from_root else source.parent if relative else source
    if from_root:
        relative = relative.removeprefix("/")
    if not relative:
        return current
    if "\\" in relative or relative.startswith("/"):
        raise ValueError("invalid relative path")
    for part in relative.split("/"):
        if part == "..":
            if current == root:
                raise ValueError("relative path leaves the scanned tree")
            current = current.parent
        elif part not in ("", "."):
            if not current.is_dir():
                raise ValueError(f"not a directory: {current.name}")
            names = {item.name for item in current.iterdir()}
            if part not in names:
                detail = "path component case mismatch" if any(
                    name.casefold() == part.casefold() for name in names
                ) else "missing path component"
                raise ValueError(f"{detail}: {part}")
            current /= part
    return current


def markdown_link_issues(root, parsed):
    ids = {}
    for name, tokens in parsed.items():
        custom = HtmlAnchorIds()
        custom.feed("\n".join(tokens["html"]))
        custom.close()
        ids[name] = heading_ids(tokens["headings"]) | custom.ids
    issues = []
    for source, tokens in parsed.items():
        for href in tokens["links"]:
            try:
                url = urlsplit(href)
                if url.scheme or url.netloc:
                    continue
                target = exact_document_path(root, root / source, unquote(url.path, errors="strict"),
                                             from_root=url.path.startswith("/"))
                fragment = unquote(url.fragment, errors="strict")
                if fragment and target.is_dir():
                    target = exact_document_path(root, target / "_", "README.md")
                if fragment and fragment not in ids.get(target.relative_to(root).as_posix(), set()):
                    raise ValueError(f"unknown fragment: {fragment}")
            except ValueError as exc:
                issues.append((source, href, str(exc)))
    return issues


def fixed_pdf(page_count=2, content=None, *, compress=False, image=False):
    """Stable PDF fixture with classic xref and no third-party writer."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               f"<< /Type /Pages /Count {page_count} /Kids [".encode()
               + b" ".join(f"{n} 0 R".encode() for n in range(3, 3 + page_count)) + b"] >>"]
    for _ in range(page_count):
        page = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200]"
        if content is not None:
            page += f" /Contents {3 + page_count} 0 R".encode()
            if image:
                page += f" /Resources << /XObject << /I {4 + page_count} 0 R >> >>".encode()
            else:
                page += f" /Resources << /Font << /F1 {4 + page_count} 0 R >> >>".encode()
        objects.append(page + b" >>")
    if content is not None:
        data = zlib.compress(content) if compress else content
        objects.append(f"<< /Length {len(data)}".encode() +
                       (b" /Filter /FlateDecode" if compress else b"") +
                       b" >>\nstream\n" + data + b"\nendstream")
        if image:
            objects.append(b"<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /BitsPerComponent 8 "
                           b"/ColorSpace /DeviceRGB /Length 12 >>\nstream\n"
                           + b"\xfa\x00\x00" * 4 + b"\nendstream")
        else:
            objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    pdf, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    start = len(pdf)
    pdf.extend(f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode())
    pdf.extend(b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets))
    pdf.extend(f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode())
    return bytes(pdf)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / "原文.txt"
        self.source.write_text("[0001] 阀片位于壶嘴内，倒水时打开。\r\n图1。", encoding="utf-8", newline="")
        self.analysis = self.root / "分析.md"
        self.analysis.write_text("教学分析，非专利事实", encoding="utf-8")
        self.manifest = self.root / "manifest.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def ref(self, path):
        return {"path": str(path), "sha256": wf.digest_bytes(path.read_bytes())}

    def row(self, tid="T1"):
        ctx = {"question": "说明阀片动作", "scope": "教学材料完整文本", "instructions_version": "test-1"}
        return {"schema_version": 2, "task_id": tid, "inclusion": "included", "context": ctx,
                "dependencies_complete": True, "progress": {"text": "complete", "figures": "not_required",
                "analysis": "complete", "self_review": "pending", "independent_review": "pending"},
                "figures_not_required_reason": "本测试只检查记录，无实际图像判断",
                "sources": [{"source_id": "raw", **self.ref(self.source)}], "author": "author",
                "analysis": {**self.ref(self.analysis), "context_sha256": wf.fingerprint(ctx),
                             "source_sha256": {"raw": self.ref(self.source)["sha256"]}},
                "evidence": [], "reviews": [], "required_materials": [], "blockers": []}

    def save(self, rows, path=None):
        path = path or self.manifest
        path.write_bytes(b"\n".join(wf.canonical(r) for r in rows) + b"\n")
        return path

    def codes(self, result):
        return {i["code"] for i in result["issues"]}

    def test_mixed_dimensions_and_derived_summary(self):
        row = self.row()
        row["progress"].update(figures="pending", analysis="needs_revision")
        self.save([row])
        check = rt.check(self.manifest)
        self.assertEqual(check["tasks"][0]["progress"]["text"], "complete")
        self.assertEqual(check["tasks"][0]["status"], "needs_revision")
        self.assertEqual(len(rt.plan(check)["queues"]["revise"]), 1)

    def test_context_change_invalidates_unchanged_analysis(self):
        row = self.row()
        self.save([row])
        self.assertEqual(rt.check(self.manifest)["issues"], [])
        row["context"]["question"] = "学习权项写法"
        self.save([row])
        self.assertIn("analysis_context_changed", self.codes(rt.check(self.manifest)))

    def test_source_change_even_after_source_record_refreshed(self):
        row = self.row()
        self.source.write_text("修改后的原文", encoding="utf-8")
        row["sources"][0].update(self.ref(self.source))
        self.save([row])
        self.assertIn("analysis_sources_changed", self.codes(rt.check(self.manifest)))

    def test_required_figures_and_summary_conflict(self):
        row = self.row()
        row["required_materials"] = [{"id": "图1", "source_id": "raw", "checked": False}]
        row["status"] = "independently_reviewed"
        self.save([row])
        self.assertTrue({"summary_conflict", "material_conflict"}.issubset(self.codes(rt.check(self.manifest))))
        row["progress"]["figures"] = "complete"
        self.save([row])
        self.assertIn("incomplete_material", self.codes(rt.check(self.manifest)))

    def test_migration_preserves_unknown_original_and_paths(self):
        old = {"schema_version": 1, "task_id": "T1", "status": "read", "sources": [{"source_id": "raw", "path": "原文.txt", "sha256": self.ref(self.source)["sha256"]}]}
        self.save([old])
        original = self.manifest.read_bytes()
        target = self.root / "migrated" / "manifest.jsonl"
        wf.migrate(self.manifest, target)
        row = wf.rows(target)[0]
        self.assertEqual(row["legacy_status"], "read")
        self.assertEqual(set(row["progress"].values()), {"unknown"})
        self.assertEqual(row["migration"]["original_record"], old)
        self.assertEqual(Path(row["sources"][0]["path"]), self.source)
        self.assertEqual(self.manifest.read_bytes(), original)
        with self.assertRaises(FileExistsError):
            wf.migrate(self.manifest, target)

    def test_migrate_v2_keeps_actual_dimensions(self):
        row = self.row()
        row["migration"] = {"original_record": {"path": "original-relative.txt"}}
        self.save([row])
        target = self.root / "new.jsonl"
        wf.migrate(self.manifest, target)
        self.assertEqual(wf.rows(target)[0]["progress"], row["progress"])
        self.assertEqual(wf.rows(target)[0]["migration"], row["migration"])

    def test_locator_page_and_version_binding(self):
        cache = mt.preflight(self.source, self.root / "cache")
        row = self.row()
        text_path = Path(cache["text_path"])
        row["sources"].append({"source_id": "text", **self.ref(text_path), "derived_from": "raw", "conversion": cache["converter"]})
        row["analysis"]["source_sha256"]["text"] = cache["text_sha256"]
        row["evidence"] = [{"evidence_id": "E1", "source_id": "text", "source_sha256": cache["text_sha256"],
                            "start": 0, "end": 6, "quote": "[0001]",
                            "locator": {"map": self.ref(Path(cache["locator_path"])), "entry_id": "document"}}]
        self.save([row])
        self.assertEqual(rt.check(self.manifest)["issues"], [])
        row["evidence"][0]["locator"]["page"] = 99
        self.save([row])
        self.assertIn("locator_mismatch", self.codes(rt.check(self.manifest)))
        row["evidence"][0]["source_sha256"] = "0" * 64
        self.save([row])
        self.assertIn("stale_evidence", self.codes(rt.check(self.manifest)))

    def test_dependency_impact_transitive_and_unrelated_preserved(self):
        a, b = self.row("A"), self.row("B")
        other = self.root / "other.md"
        other.write_text("other", encoding="utf-8")
        b["analysis"].update(self.ref(other))
        self.save([a, b])
        topics = self.save([{"topic_id": "one", "depends_on": ["analysis/A"], "dependencies_complete": True},
                            {"topic_id": "two", "depends_on": ["topic/one"], "dependencies_complete": True},
                            {"topic_id": "unrelated", "depends_on": ["analysis/B"], "dependencies_complete": True}], self.root / "topics.jsonl")
        old = wf.snapshot(self.manifest, topics)
        original_manifest = self.manifest.read_bytes()
        self.analysis.write_text("revised", encoding="utf-8")
        change = wf.impact(old, wf.snapshot(self.manifest, topics))
        affected = {v["node"] for v in change["affected"]}
        self.assertTrue({"analysis/A", "topic/one", "topic/two"}.issubset(affected))
        self.assertNotIn("analysis/B", affected)
        self.assertNotIn("topic/unrelated", affected)
        self.assertEqual(self.manifest.read_bytes(), original_manifest)

    def test_dependency_removed_and_incomplete_never_silent(self):
        self.save([self.row()])
        topics = self.save([{"topic_id": "one", "depends_on": ["analysis/T1"], "dependencies_complete": True}], self.root / "topics.jsonl")
        old = wf.snapshot(self.manifest, topics)
        self.save([{"topic_id": "one", "depends_on": [], "dependencies_complete": False}], topics)
        current = wf.snapshot(self.manifest, topics)
        delta = wf.impact(old, current)
        self.assertIn("topic/one", delta["changed"])
        self.assertIn("topic/one", delta["uncertain"])
        self.assertIn("topic/one", wf.impact(current, current)["uncertain"])

    def test_dependency_cycles_rejected(self):
        self.save([self.row()])
        topics = self.save([{"topic_id": "a", "depends_on": ["topic/b"], "dependencies_complete": True},
                            {"topic_id": "b", "depends_on": ["topic/a"], "dependencies_complete": True}], self.root / "topics.jsonl")
        with self.assertRaisesRegex(ValueError, "cycle"):
            wf.snapshot(self.manifest, topics)

    def test_first_snapshot_stale_records_and_downstream_uncertainty(self):
        row = self.row()
        row["analysis"]["context_sha256"] = "0" * 64
        self.save([row])
        topics = self.save([{"topic_id": "dependent", "depends_on": ["analysis/T1"], "dependencies_complete": True}], self.root / "topics.jsonl")
        snap = wf.snapshot(self.manifest, topics)
        self.assertTrue(snap["issues"])
        result = wf.impact(snap, snap)
        self.assertIn("analysis/T1", result["uncertain"])
        self.assertIn("topic/dependent", result["uncertain"])

    def test_actual_locator_map_change_enters_impact(self):
        self.test_locator_page_and_version_binding()
        row = wf.rows(self.manifest)[0]
        map_path = Path(row["evidence"][0]["locator"]["map"]["path"])
        old = wf.snapshot(self.manifest)
        data = wf.read_json(map_path)
        data["entries"][0]["page"] = 2
        map_path.write_bytes(wf.canonical(data))
        delta = wf.impact(old, wf.snapshot(self.manifest))
        self.assertIn("evidence/T1/E1", delta["changed"])

    def state(self):
        state = {"position": {"source_id": "raw", "locator": "[0001]末尾"},
                 "next_entry": {"source_id": "raw", "locator": "图1对应说明"},
                 "read_ranges": ["[0001]"], "terms": [{"term": "阀片", "meaning": "壶嘴内可动件"}],
                 "claim_example_links": [], "conditions": ["倒水"], "conflicts": [], "open_questions": ["需核图1"]}
        path = self.root / "state.json"
        path.write_bytes(wf.canonical(state))
        return path

    def test_checkpoint_restores_relationships_and_flags_context_change(self):
        row = self.row()
        self.save([row])
        original = self.manifest.read_bytes()
        saved = wf.checkpoint(self.manifest, "T1", self.state(), self.root / "checkpoints")
        restored = wf.resume(self.manifest, "T1", saved["path"])
        self.assertFalse(restored["stale"])
        self.assertEqual(restored["checkpoint"]["terms"][0]["term"], "阀片")
        self.assertEqual(self.manifest.read_bytes(), original)
        row["context"]["scope"] = "只研究权项"
        self.save([row])
        self.assertTrue(wf.resume(self.manifest, "T1", saved["path"])["stale"])

    def test_checkpoint_rejects_stale_record_and_tampering(self):
        self.save([self.row()])
        saved = wf.checkpoint(self.manifest, "T1", self.state(), self.root / "checkpoints")
        data = wf.read_json(saved["path"])
        data["state"]["conditions"] = []
        Path(saved["path"]).write_bytes(wf.canonical(data))
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            wf.resume(self.manifest, "T1", saved["path"])
        self.source.write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "resolve task"):
            wf.checkpoint(self.manifest, "T1", self.state(), self.root / "checkpoints")

    def test_resume_checks_current_record_even_when_bytes_unchanged(self):
        row = self.row()
        self.save([row])
        saved = wf.checkpoint(self.manifest, "T1", self.state(), self.root / "checkpoints")
        row["analysis"]["context_sha256"] = "0" * 64
        self.save([row])
        result = wf.resume(self.manifest, "T1", saved["path"])
        self.assertTrue(result["stale"])
        self.assertIn("analysis_context_changed", self.codes(result))

    def test_unconfirmed_claim_mapping_is_not_accepted(self):
        self.test_locator_page_and_version_binding()
        row = wf.rows(self.manifest)[0]
        e = row["evidence"][0]
        del e["locator"]["page"]
        e["source_sha256"] = row["sources"][1]["sha256"]
        map_path = Path(e["locator"]["map"]["path"])
        data = wf.read_json(map_path)
        data["entries"][0]["claim"] = "1"
        map_path.write_bytes(wf.canonical(data))
        e["locator"]["map"] = self.ref(map_path)
        self.save([row])
        self.assertIn("locator_unconfirmed", self.codes(rt.check(self.manifest)))

    def test_preflight_cache_keys_integrity_and_readonly(self):
        original = self.source.read_bytes()
        first = mt.preflight(self.source, self.root / "cache")
        with patch.object(mt, "extract", side_effect=AssertionError("must use cache")):
            second = mt.preflight(self.source, self.root / "cache")
        self.assertTrue(second["cache_hit"])
        changed_options = mt.preflight(self.source, self.root / "cache", min_page_chars=30)
        self.assertNotEqual(first["cache_directory"], changed_options["cache_directory"])
        with patch.object(mt, "ENGINE", "new-converter"):
            changed_converter = mt.preflight(self.source, self.root / "cache")
        self.assertNotEqual(first["cache_directory"], changed_converter["cache_directory"])
        self.assertEqual(original, self.source.read_bytes())
        Path(first["text_path"]).write_text("damaged", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "cache damaged"):
            mt.preflight(self.source, self.root / "cache")

    def test_docx_formula_table_image_and_no_fake_page(self):
        path = self.root / "sample.docx"
        xml = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"><w:body><w:p><w:r><w:t>图1测试</w:t></w:r></w:p><w:tbl><w:tr><w:tc><w:p><w:r><w:t>单元格</w:t></w:r></w:p></w:tc></w:tr></w:tbl><m:oMath/></w:body></w:document>'
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("word/document.xml", xml)
            archive.writestr("word/media/image1.png", b"synthetic-media-only")
        result = mt.preflight(path, self.root / "cache")
        codes = {w["code"] for w in result["warnings"]}
        self.assertIn("formula_or_object", codes)
        notices = {w["code"] for w in result["notices"]}
        migrated = {"tables_flattened", "figure_identity_unmapped", "docx_page_mapping_unavailable"}
        self.assertTrue(migrated.issubset(notices))
        self.assertTrue(migrated.isdisjoint(codes))
        self.assertEqual(len(result["images"]), 1)
        self.assertFalse(result["images"][0]["viewed"])
        mapping = wf.read_json(result["locator_path"])
        self.assertIsNone(mapping["entries"][0]["page"])

    def test_pdf_physical_pages_empty_warning_and_no_partial_cache(self):
        path = self.root / "blank.pdf"
        path.write_bytes(fixed_pdf())
        result = mt.preflight(path, self.root / "cache")
        self.assertEqual([w["page"] for w in result["warnings"] if w["code"] == "low_text_page"], [1, 2])
        with self.assertRaisesRegex(ValueError, "page limit"):
            mt.preflight(path, self.root / "limited-cache", max_pages=1)
        self.assertFalse((self.root / "limited-cache").exists())

    def test_preflight_pdf_backend_matrix(self):
        for index, selected in enumerate(mt.PREFLIGHT_BACKENDS):
            absent = [ModuleNotFoundError("not installed", name=name) for name in mt.PREFLIGHT_BACKENDS[:index]]
            with patch.object(mt, "probe_preflight_backend", side_effect=absent + [("1", selected)]) as probe:
                self.assertEqual(mt.select_preflight_backend("auto"), (selected, "1", selected))
                self.assertEqual([call.args[0] for call in probe.call_args_list], list(mt.PREFLIGHT_BACKENDS[:index+1]))
            with patch.object(mt, "probe_preflight_backend", return_value=("1", selected)) as probe:
                self.assertEqual(mt.select_preflight_backend(selected)[0], selected)
                probe.assert_called_once_with(selected)
        absent = ModuleNotFoundError("unavailable", name="pypdfium2")
        with patch.object(mt, "probe_preflight_backend", side_effect=absent) as probe:
            with self.assertRaises(mt.BackendUnavailable):
                mt.select_preflight_backend("pypdfium2")
            probe.assert_called_once_with("pypdfium2")
        with patch.object(mt, "probe_preflight_backend", side_effect=ModuleNotFoundError("dependency", name="foreign")) as probe:
            with self.assertRaisesRegex(ValueError, "dependency"):
                mt.select_preflight_backend("auto")
            probe.assert_called_once_with("pypdf")

    def test_no_backend_fallback_on_bad_encrypted_or_over_limit_pdf(self):
        path = self.root / "fixture.pdf"
        fake = SimpleNamespace(PdfReader=lambda *a, **k: SimpleNamespace(is_encrypted=True))
        for raw, adapter, text in [
            (b"not a pdf", fake, "header/trailer"),
            (fixed_pdf(), fake, "encrypted"),
            (fixed_pdf(), SimpleNamespace(PdfReader=lambda *a, **k: SimpleNamespace(is_encrypted=False, pages=[1, 2])), "page limit"),
        ]:
            with self.subTest(text=text):
                path.write_bytes(raw)
                with patch.object(mt, "probe_preflight_backend", return_value=("stub", adapter)) as probe:
                    with self.assertRaisesRegex(ValueError, text):
                        mt.preflight(path, self.root / "cache", max_pages=1)
                    probe.assert_called_once_with("pypdf")
                self.assertFalse((self.root / "cache").exists())

    def test_actual_available_preflight_adapters_and_resource_limits(self):
        path = self.root / "word.pdf"
        path.write_bytes(fixed_pdf(content=b"BT /F1 10 Tf 5 20 Td (A full text line exceeds threshold) Tj ET"))
        media = self.root / "image.pdf"
        media.write_bytes(fixed_pdf(content=b"q 20 0 0 20 1 1 cm /I Do Q", image=True))
        found = []
        for backend in mt.PREFLIGHT_BACKENDS:
            try:
                mt.select_preflight_backend(backend)
            except mt.BackendUnavailable:
                continue
            found.append(backend)
            with self.subTest(backend=backend):
                result = mt.preflight(path, self.root / "cache", backend=backend)
                self.assertEqual(result["converter"]["adapter"], backend)
                self.assertEqual(result["warnings"], [])
                self.assertIn("pdf_layout_unverified", {v["code"] for v in result["notices"]})
                for choice, pattern in [({"max_text_bytes": 12}, "text|character"),
                                         ({"max_images": 1}, "image count"),
                                         ({"max_image_bytes": 4}, "image byte")]:
                    with self.assertRaisesRegex(ValueError, pattern):
                        options = dict(choice)
                        source = path if "max_text_bytes" in options else media
                        mt.preflight(source, self.root / "bounded", backend=backend, **options)
                    self.assertFalse((self.root / "bounded").exists())
        self.assertTrue(found, "a real text backend is needed for this regression")

    def test_pypdf_flate_is_bounded_before_get_data(self):
        class Stream:
            _data = zlib.compress(b"a" * 4096)
            def get(self, field):
                return "/FlateDecode"
            def get_data(self):
                raise AssertionError("must apply bounded precheck")
        with self.assertRaisesRegex(mt.ExtractionLimit, "decoded PDF stream"):
            mt.pypdf_stream(Stream(), 2000)

    def test_preflight_snapshot_race_keeps_files_unpublished(self):
        original = self.source.read_bytes()
        extract = mt.extract
        def mutate(path, options, raw, converter, adapter):
            path.write_bytes(b"replacement")
            self.assertEqual(raw, original)
            return extract(path, options, raw, converter, adapter)
        with patch.object(mt, "extract", side_effect=mutate):
            with self.assertRaisesRegex(ValueError, "source changed"):
                mt.preflight(self.source, self.root / "cache")
        self.assertEqual(list((self.root / "cache").iterdir()), [])

    def test_preflight_rechecks_original_after_hit_and_lost_race(self):
        original = self.source.read_bytes()
        first = mt.preflight(self.source, self.root / "warm")
        mt_verify = mt.verify_material_cache
        def mutate(target, identity):
            meta = mt_verify(target, identity)
            self.source.write_bytes(b"changed on hit")
            return meta
        with patch.object(mt, "verify_material_cache", side_effect=mutate):
            with self.assertRaisesRegex(ValueError, "source changed"):
                mt.preflight(self.source, self.root / "warm")
        self.source.write_bytes(original)
        rename = Path.rename
        def competitor(staging, target):
            if staging.name.startswith(".building-"):
                import shutil
                shutil.copytree(Path(first["cache_directory"]), target)
                self.source.write_bytes(b"changed while competing")
                raise FileExistsError(17, "competing writer")
            return rename(staging, target)
        with patch.object(Path, "rename", competitor):
            with self.assertRaisesRegex(ValueError, "source changed"):
                mt.preflight(self.source, self.root / "racing")
        self.assertEqual([p.name for p in (self.root / "racing").iterdir()], [Path(first["cache_directory"]).name])

    def test_preflight_verified_old_notices_and_exact_files(self):
        report = mt.preflight(self.source, self.root / "cache")
        cache = Path(report["cache_directory"])
        meta_path = cache / "manifest.json"
        meta = wf.read_json(meta_path)
        meta["warnings"].extend(meta.pop("notices"))
        meta_path.write_bytes(wf.canonical(meta))
        self.assertIn("figure_identity_unmapped", {v["code"] for v in mt.preflight(self.source, cache.parent)["notices"]})
        (cache / "extra.txt").write_bytes(b"should not be trusted")
        with self.assertRaisesRegex(ValueError, "file set"):
            mt.preflight(self.source, cache.parent)
        (cache / "extra.txt").unlink()
        reparse = mt.is_reparse
        with patch.object(mt, "is_reparse", side_effect=lambda p: p == meta_path or reparse(p)):
            with self.assertRaisesRegex(ValueError, "redirected"):
                mt.preflight(self.source, cache.parent)

    def test_bom_native_locator_preserves_crlf_and_verifies_both_hashes(self):
        text = "前😀\r\n后"
        self.source.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
        row = self.row()
        cache = mt.preflight(self.source, self.root / "bom-cache")
        self.assertNotEqual(cache["text_sha256"], cache["source_sha256"])
        path = Path(cache["locator_path"])
        e = {"evidence_id": "bom", "source_id": "raw", "source_sha256": cache["source_sha256"],
             "start": 1, "end": 5, "quote": "😀\r\n后",
             "locator": {"map": self.ref(path), "entry_id": "document"}}
        row["evidence"] = [e]
        self.save([row])
        self.assertEqual(rt.check(self.manifest)["issues"], [])
        mapping = wf.read_json(path)
        for key, code in [("text_sha256", "locator_version_changed"), ("source_sha256", "locator_original_unbound")]:
            changed = dict(mapping, **{key: "0" * 64})
            path.write_bytes(wf.canonical(changed))
            e["locator"]["map"] = self.ref(path)
            self.save([row])
            self.assertIn(code, self.codes(rt.check(self.manifest)))

    def test_cross_page_entry_ids_must_be_contiguous_and_confirmed(self):
        row = self.row()
        text = "甲乙\f\n丙丁\f\n戊己"
        self.source.write_bytes(text.encode("utf-8"))
        row["sources"][0].update(self.ref(self.source))
        row["analysis"]["source_sha256"]["raw"] = self.ref(self.source)["sha256"]
        path = self.root / "map.json"
        mapping = {"source_sha256": self.ref(self.source)["sha256"], "text_sha256": self.ref(self.source)["sha256"],
                   "entries": [{"id": f"page:{i}", "kind": "page", "page": i, "start": start, "end": start + 2}
                               for i, start in enumerate((0, 4, 8), 1)]}
        path.write_bytes(wf.canonical(mapping))
        e = {"evidence_id": "cross", "source_id": "raw", "source_sha256": self.ref(self.source)["sha256"],
             "start": 1, "end": 9, "quote": text[1:9],
             "locator": {"map": self.ref(path), "entry_ids": ["page:1", "page:2", "page:3"]}}
        row["evidence"] = [e]
        self.save([row])
        self.assertEqual(rt.check(self.manifest)["issues"], [])
        for wrong in (["page:1", "page:3"], ["page:3", "page:2", "page:1"], ["page:1", "page:2"]):
            e["locator"]["entry_ids"] = wrong
            self.save([row])
            self.assertIn("locator_span_mismatch", self.codes(rt.check(self.manifest)))
        e["locator"]["entry_ids"] = ["page:1", "page:2", "page:3"]
        mapping["entries"][1]["claim"] = "2"
        path.write_bytes(wf.canonical(mapping))
        e["locator"]["map"] = self.ref(path)
        self.save([row])
        self.assertIn("locator_unconfirmed", self.codes(rt.check(self.manifest)))
        e["locator"]["entry_id"] = "page:1"
        self.save([row])
        self.assertIn("invalid_record", self.codes(rt.check(self.manifest)))

    def test_xml_order_without_confirmation_but_official_paragraph_requires_it(self):
        row = self.row()
        text = self.source.read_bytes().decode("utf-8")
        sha = self.ref(self.source)["sha256"]
        m = {"source_sha256": sha, "text_sha256": sha, "entries": [
            {"id": "paragraph:1", "kind": "paragraph", "mapping": "xml-order",
             "paragraph": 1, "start": 0, "end": len(text)}]}
        path = self.root / "map.json"
        for mode, codes in [("xml-order", set()), ("official", {"locator_unconfirmed"})]:
            m["entries"][0]["mapping"] = mode
            path.write_bytes(wf.canonical(m))
            row["evidence"] = [{"evidence_id": "xml-p", "source_id": "raw", "source_sha256": sha,
                                "start": 0, "end": 6, "quote": text[:6],
                                "locator": {"map": self.ref(path), "entry_id": "paragraph:1", "paragraph": 1}}]
            self.save([row])
            self.assertEqual(self.codes(rt.check(self.manifest)), codes)

    def test_nonimage_requires_quote_and_missing_sha_is_explicit(self):
        row = self.row()
        row["evidence"] = [{"evidence_id": "simple", "source_id": "raw"}]
        self.save([row])
        result = rt.check(self.manifest)
        self.assertIn("missing_evidence_quote", self.codes(result))
        self.assertIn("source_sha256", next(v["detail"] for v in result["issues"] if v["code"] == "stale_evidence"))
        row["required_materials"] = [{"id": "image", "source_id": "raw", "kind": "figure", "checked": False}]
        row["progress"]["figures"] = "partial"
        self.save([row])
        self.assertNotIn("missing_evidence_quote", self.codes(rt.check(self.manifest)))

    def test_identity_hash_is_frozen_and_decision_changes_propagate(self):
        historical = wf.rows(SCRIPTS.parent / "examples/air-fryer/manifest.jsonl")[0]
        frozen = "a83cd10fec3674512427c65dcc6c0b6eda8a8fde8f3014faf20e38e5808e67d9"
        for row in [historical, dict(historical, decision_id=None), dict(historical, decision_id=" \t")]:
            self.assertEqual(wf.fingerprint(wf.document_identity(row)), frozen)
        row = self.row()
        row["decision_id"] = "案001"
        row["analysis"]["identity_sha256"] = wf.fingerprint(wf.document_identity(row))
        self.save([row])
        saved = wf.checkpoint(self.manifest, "T1", self.state(), self.root / "checkpoints")
        before = wf.snapshot(self.manifest)
        row["decision_id"] = "案002"
        self.save([row])
        after = wf.snapshot(self.manifest)
        self.assertIn("analysis_identity_changed", self.codes(rt.check(self.manifest)))
        self.assertIn("identity/T1", wf.impact(before, after)["changed"])
        self.assertIn("identity_sha256", wf.resume(self.manifest, "T1", saved["path"])["changed_bindings"])

    def test_snapshot_refuses_bad_graph_but_reports_stale(self):
        base = self.row()
        for change in [{"sources": [None]}, {"analysis": []}, {"reviews": [42]}, {"evidence": [{}]},
                       {"evidence": [{"evidence_id": "bad", "source_id": "raw", "locator": {"map": []}}]},
                       {"evidence": [{"evidence_id": "bad", "source_id": "raw", "locator": {"map": {"path": "map"}}}]}]:
            with self.subTest(change=change):
                self.save([dict(base, **change)])
                with self.assertRaises(ValueError):
                    wf.snapshot(self.manifest)
        base["analysis"]["context_sha256"] = "0" * 64
        self.save([base])
        case = self.root / "out.json"
        result = self.cli("snapshot", self.manifest, "--output", case)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(wf.read_json(case)["nodes"]["analysis/T1"]["complete"])
        self.save([dict(base, evidence=[{}])])
        result = self.cli("snapshot", self.manifest, "--output", self.root / "bad.json")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("evidence_id", json.loads(result.stderr)["error"])
        self.assertFalse((self.root / "bad.json").exists())

    def test_derived_from_separates_null_from_unknown_empty_self_and_cycle(self):
        row = self.row()
        row["sources"][0]["derived_from"] = None
        self.save([row])
        self.assertEqual(rt.check(self.manifest)["issues"], [])
        self.assertEqual(wf.snapshot(self.manifest)["nodes"]["source/T1/raw"]["kind"], "source")
        for parent, detail in [("", "nonempty"), ("stranger", "unknown"), ("raw", "self")]:
            row["sources"][0]["derived_from"] = parent
            self.save([row])
            result = rt.check(self.manifest)
            self.assertIn(detail, next(v["detail"] for v in result["issues"] if v["code"] == "invalid_derived_from"))
        definitions = {"a": {"derived_from": "b"}, "b": {"derived_from": "a"}}
        with self.assertRaisesRegex(ValueError, "cycle"):
            wf.derived_roots(definitions)

    def test_init_manifest_stable_paths_and_collision_handling(self):
        names = ["甲/同名", "乙/同名", "同目录/café", "同目录/cafe\u0301"]
        originals = []
        for name in names:
            item = self.root / (name + ".txt")
            item.parent.mkdir(exist_ok=True)
            item.write_bytes(b"same bytes")
            originals.append(item)
        targets = [self.root / folder / "index.jsonl" for folder in ("one", "two", "three")]
        first = self.batch_cli("init-manifest", *originals, "--output", targets[0])
        self.assertEqual(first.returncode, 0, first.stderr)
        only_last = wf.rows(targets[0])
        self.assertEqual(len({row["task_id"] for row in only_last}), 4)
        self.assertEqual(len({row["sources"][0]["source_id"] for row in only_last}), 4)
        for row in only_last:
            self.assertNotIn("/", row["task_id"])
            self.assertFalse(row["dependencies_complete"])
            self.assertEqual(set(row["context"].values()), {None})
            self.assertNotIn("\\", row["sources"][0]["path"])
        self.assertEqual(self.batch_cli("check", targets[0]).returncode, 1)
        self.assertIn("context_unknown", self.codes(rt.check(targets[0])))
        second = self.batch_cli("init-manifest", *reversed(originals[:-1]), "--output", targets[1], "--question",
                          "问题", "--scope", "范围", "--instructions-version", "版本")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.batch_cli("check", targets[1]).returncode, 0)
        self.assertEqual({row["task_id"] for row in wf.rows(targets[1])},
                         {row["task_id"] for row in only_last if "cafe\u0301" not in row["sources"][0]["path"]})
        duplicate = self.batch_cli("init-manifest", originals[0], originals[0].parent, "--output", targets[2])
        self.assertEqual(duplicate.returncode, 2)
        self.assertIn("duplicate input", json.loads(duplicate.stderr)["error"])
        self.assertFalse(targets[2].exists())
        self.assertEqual(self.batch_cli("init-manifest", originals[0], "--output", targets[0]).returncode, 2)

    def test_init_manifest_scan_errors_and_cross_volume_leave_no_output(self):
        folder = self.root / "input"
        folder.mkdir()
        output = self.root / "new" / "manifest.jsonl"
        def scan_error(path, *, followlinks, onerror):
            onerror(PermissionError("cannot enumerate complete directory"))
        with patch.object(wf.os, "walk", scan_error):
            with self.assertRaisesRegex(PermissionError, "complete"):
                wf.init_manifest([folder], output)
        with patch.object(wf.os.path, "relpath", side_effect=ValueError("path is on mount")):
            with self.assertRaisesRegex(ValueError, "cross.*drives"):
                wf.init_manifest([self.source], output)
        self.assertFalse(output.parent.exists())

    def test_junction_and_reparse_rejected_for_scan_and_cache(self):
        folder = self.root / "actual"
        folder.mkdir()
        (folder / "test.txt").write_bytes(b"source")
        alias = self.root / "alias"
        if os.name == "nt":
            created = subprocess.run(["powershell", "-NoProfile", "-Command",
                                      f"New-Item -ItemType Junction -Path '{alias}' -Target '{folder}' -ErrorAction Stop"],
                                     capture_output=True)
            self.assertEqual(created.returncode, 0, created.stderr)
        else:
            alias.symlink_to(folder, target_is_directory=True)
        try:
            self.assertTrue(wf.is_reparse(alias))
            for inputs in ([alias], [alias / "test.txt"]):
                with self.assertRaisesRegex(ValueError, "junction"):
                    wf.init_manifest(inputs, self.root / "out.jsonl")
            with self.assertRaisesRegex(ValueError, "junction"):
                mt.preflight(self.source, alias / "cache")
            with self.assertRaisesRegex(ValueError, "junction"):
                wf.write_new(alias / "out.json", b"outside")
        finally:
            alias.rmdir() if os.name == "nt" else alias.unlink()
        self.assertEqual([f.name for f in folder.iterdir()], ["test.txt"])

    def test_all_write_entrypoints_reject_skill_output_target(self):
        self.save([self.row()])
        rejected = SCRIPTS.parent / "must-not-be-created" / "test.json"
        pdf = self.root / "small.pdf"
        pdf.write_bytes(fixed_pdf())
        for args in [("init-manifest", self.source, "--output", rejected),
                     ("migrate", self.manifest, "--output", rejected),
                     ("snapshot", self.manifest, "--output", rejected),
                     ("checkpoint", self.manifest, "T1", self.state(), "--directory", rejected),
                     ("preflight", self.source, "--cache-dir", rejected),
                     ("render-pages", pdf, "--pages", "1", "--cache-dir", rejected)]:
            with self.subTest(args=args[0]):
                result = self.batch_cli(*args)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("outside the skill", json.loads(result.stderr)["error"])
        self.assertFalse(rejected.parent.exists())

    def test_scale_preview_boundaries_filter_helpers_and_never_probe_11(self):
        folder = self.root / "sources"
        folder.mkdir()
        originals = []
        for number in range(11):
            file = folder / f"CN123457{number:02}A_同一产品.pdf"
            file.write_bytes(fixed_pdf(1))
            originals.append(file)
        (folder / "cache").mkdir()
        (folder / "cache" / "text.txt").write_bytes(b"not an original")
        (folder / "scope.md").write_bytes(b"not an original")
        (folder / "catalog.json").write_bytes(b"not an original")
        with patch.object(mt, "probe_pdf_page_count", side_effect=AssertionError("11 originals must not be probed")):
            result = rt.scope_preview([folder])
            self.assertTrue(result["requires_confirmation"])
            self.assertEqual(result["candidate_count"], 11)
            self.assertFalse(result["page_probe"])
            self.assertEqual(len(result["possible_family_or_divisional_groups"][0]), 11)
        for pages, wants_confirmation in [(300, False), (301, True)]:
            with patch.object(mt, "probe_pdf_page_count", side_effect=[pages, *([None] * 9)]) as probe:
                result = rt.scope_preview(originals[:10])
                self.assertEqual(probe.call_count, 10)
                self.assertIs(result["requires_confirmation"], wants_confirmation)
                self.assertEqual(result["known_pdf_pages"], pages)
                self.assertIsNone(result["candidates"][1]["pdf_pages"])
        actual = rt.scope_preview(originals[:1])
        self.assertEqual(actual["known_pdf_pages"], 1)

    def test_calc_meta_validates_context_and_preserves_extra_keys_in_hash(self):
        record = self.root / "record.json"
        context = self.row()["context"]
        context["legacy_extension"] = "pre-existing"
        record.write_bytes(wf.canonical({"context": context}))
        result = rt.calc_meta(self.source, record)
        self.assertEqual(result["context_sha256"], wf.fingerprint(context))
        self.assertEqual(result["notices"][0]["keys"], ["legacy_extension"])
        for bad in (10, ["string"]):
            context["scope"] = bad
            record.write_bytes(wf.canonical({"context": context}))
            reply = self.cli("calc-meta", self.source, "--record", record)
            self.assertEqual(reply.returncode, 2)
            self.assertIn("context.scope", json.loads(reply.stderr)["error"])
        del context["scope"]
        record.write_bytes(wf.canonical({"context": context}))
        with self.assertRaisesRegex(ValueError, "context.scope"):
            rt.calc_meta(self.source, record)

    def test_rework_scan_reading_run_only_originals_and_explicit_notes(self):
        folder = self.root / "renamed-reading-run"
        folder.mkdir()
        for index in range(8):
            (folder / f"CN123456{index:02d}.pdf").write_bytes(fixed_pdf(2))
        # A partial run may not yet have a manifest or scope file.
        for name in ("issues.md", "patents/P/review.md", "synthesis/comparison.md"):
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"generated")
        self.assertEqual(rt.scope_preview([folder])["candidate_count"], 8)
        for name in ("manifest.jsonl", "topics.jsonl", "catalog.json", "handoff.json",
                     "scope.md", "analysis.md", "review.md", "render/render.txt",
                     "dispatch/prompt.txt", "cache/text.txt", "checkpoints/progress.md"):
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"generated")
        result = self.cli("scope-preview", folder)
        self.assertEqual(result.returncode, 0, result.stderr)
        preview = json.loads(result.stdout)
        self.assertEqual(preview["candidate_count"], 8)
        self.assertTrue(preview["page_probe"])
        self.assertEqual(preview["known_pdf_pages"], 16)
        self.assertFalse(preview["requires_confirmation"])
        target = self.root / "initialized.jsonl"
        result = self.cli("init-manifest", folder, "--output", target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(wf.rows(target)), 8)
        # Explicit file paths override name/layout exclusions, never extension/path safety.
        explicit = self.root / "explicit.jsonl"
        self.assertEqual(self.cli("init-manifest", folder / "review.md", folder / "dispatch/prompt.txt",
                                  "--output", explicit).returncode, 0)
        self.assertEqual(len(wf.rows(explicit)), 2)
        incoming = self.root / "incoming"
        incoming.mkdir()
        (incoming / "patents").mkdir()
        (incoming / "patents" / "genuine.pdf").write_bytes(fixed_pdf(1))
        self.assertEqual(rt.scope_preview([incoming])["known_pdf_pages"], 1)

    def test_rework_pdfium_invalid_xref_rejected_in_preview_and_preflight(self):
        class Handle:
            raw = "native-doc"
            def close(self):
                pass
            def __len__(self):
                return 1
            def __getitem__(self, index):
                return self
            def get_textpage(self):
                return self
            def count_chars(self):
                return 30
            def get_text_bounded(self, **kwargs):
                return "Previously accepted as a healthy file"
            def get_objects(self, **kwargs):
                return []
        calls = []
        def valid_xref(handle):
            calls.append(handle)
            return 0
        adapter = SimpleNamespace(PdfDocument=lambda *a, **k: Handle(),
                                  raw=SimpleNamespace(FPDF_GetSecurityHandlerRevision=lambda handle: -1,
                                                      FPDF_DocumentHasValidCrossReferenceTable=valid_xref,
                                                      FPDF_PAGEOBJ_IMAGE=3))
        path = self.root / "bad-xref.pdf"
        path.write_bytes(fixed_pdf(1))
        with patch.object(mt, "select_preflight_backend", return_value=("pypdfium2", "test", adapter)) as chosen:
            self.assertIsNone(mt.probe_pdf_page_count(path))
            with self.assertRaisesRegex(ValueError, "cross-reference|xref"):
                mt.preflight(path, self.root / "must-not-cache")
            self.assertEqual(chosen.call_count, 2)
        self.assertEqual(calls, ["native-doc", "native-doc"])
        self.assertFalse((self.root / "must-not-cache").exists())

    def test_rework_reversed_quote_bad_graph_and_out_of_bounds_uncertainty(self):
        row = self.row()
        row["evidence"] = [{"evidence_id": "E", "source_id": "raw", "source_sha256": self.ref(self.source)["sha256"],
                            "start": 8, "end": 1, "quote": "错误"}]
        self.save([row])
        topics = self.save([{"topic_id": "direct", "depends_on": ["evidence/T1/E"], "dependencies_complete": True},
                            {"topic_id": "indirect", "depends_on": ["topic/direct"], "dependencies_complete": True}],
                           self.root / "topics.jsonl")
        output = self.root / "reversed.json"
        result = self.cli("snapshot", self.manifest, "--topics", topics, "--output", output)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("invalid quote offsets: E", json.loads(result.stderr)["error"])
        self.assertFalse(output.exists())
        row["evidence"][0].update(start=1, end=999)
        self.save([row])
        snap = wf.snapshot(self.manifest, topics)
        impacted = wf.impact(snap, snap)
        for item in ("evidence/T1/E", "topic/direct", "topic/indirect", "analysis/T1", "task/T1"):
            self.assertFalse(snap["nodes"][item]["complete"])
            self.assertIn(item, impacted["uncertain"])

    def test_rework_entry_ids_single_item_only_allows_physical_page(self):
        row = self.row()
        cache = mt.preflight(self.source, self.root / "cache-single")
        path = Path(cache["locator_path"])
        row["evidence"] = [{"evidence_id": "E", "source_id": "raw", "source_sha256": self.ref(self.source)["sha256"],
                            "quote": "[0001]", "start": 0, "end": 6,
                            "locator": {"map": self.ref(path), "entry_ids": ["document"]}}]
        self.save([row])
        self.assertIn("locator_span_mismatch", self.codes(rt.check(self.manifest)))
        mapping = wf.read_json(path)
        for page, accepted in [(None, False), (0, False), ("1", False), (True, False), (1, True)]:
            mapping["entries"][0].update(kind="page", page=page)
            path.write_bytes(wf.canonical(mapping))
            row["evidence"][0]["locator"]["map"] = self.ref(path)
            self.save([row])
            with self.subTest(page=page):
                self.assertIs("locator_span_mismatch" not in self.codes(rt.check(self.manifest)), accepted)

    def test_rework_written_router_keeps_strict_isolation_conditional(self):
        root = SCRIPTS.parent
        self.assertFalse((root / "references" / REMOVED_GUIDE).exists())
        self.assertTrue((root / "references/review-and-synthesis.md").is_file())
        for name in ("review-and-synthesis.md", "behavior-cases.md"):
            text = (root / "references" / name).read_text(encoding="utf-8")
            with self.subTest(name=name):
                self.assertNotIn("逐篇从原件重新派发", text)
                self.assertNotIn("另一个版本新建子代理", text)
                self.assertIn("仅在要求隔离", text)
                self.assertIn("单会话顺读", text)

    def test_rework_written_router_never_self_waives_confirmation(self):
        root = SCRIPTS.parent
        for name, heading in (("SKILL.md", "先选模式，再定规模"),
                              ("references/reading-method.md", "先过规模门禁"),
                              ("references/automation.md", "规模预览与建清单")):
            document = (root / name).read_text(encoding="utf-8")
            with self.subTest(path=name):
                paragraph = required_scale_paragraph(self, document, heading)
                self.assertNotIn("已给明确清单和阅读深度", document)
                for phrase in SCALE_RULE:
                    with self.subTest(missing=phrase):
                        mutated = document.replace(paragraph, paragraph.replace(phrase, ""), 1)
                        with self.assertRaises(AssertionError):
                            required_scale_paragraph(self, mutated, heading)
                for change in ("未" + SCALE_TRIGGER,
                               SCALE_TRIGGER.replace("，或", "，且", 1),
                               SCALE_TRIGGER.replace("合计超过", "合计不超过", 1),
                               SCALE_TRIGGER.replace("两项均未超过", "两项均超过", 1)):
                    with self.subTest(inverted=change), self.assertRaises(AssertionError):
                        required_scale_paragraph(self, document.replace(SCALE_TRIGGER, change, 1), heading)

    def test_rework_written_router_dedupes_family_figures_but_preserves_necessary_pages(self):
        root = SCRIPTS.parent
        for name, heading in (("SKILL.md", "先选模式，再定规模"),
                              ("references/reading-method.md", "阅读范围随问题确定，并如实命名"),
                              ("references/automation.md", "PDF 物理页渲染")):
            document = (root / name).read_text(encoding="utf-8")
            with self.subTest(path=name):
                paragraph = required_paragraph(self, document, heading, FIGURE_RULE)
                for phrase in FIGURE_RULE:
                    with self.subTest(missing=phrase):
                        mutated = document.replace(paragraph, paragraph.replace(phrase, ""), 1)
                        with self.assertRaises(AssertionError):
                            required_paragraph(self, mutated, heading, FIGURE_RULE)

    def test_divisional_filing_date_rule_rejects_cover_only_inferences(self):
        document = (SCRIPTS.parent / "references/reading-method.md").read_text(encoding="utf-8")
        heading = "权项引用与分案证据"
        reversed_rules = {
            "中国分案封面（22）栏可沿用原申请日。": "中国分案封面（22）栏就是分案实际递交日。",
            "母子该栏同日不能证明同日递交。": "母子该栏同日证明同日递交。",
            "用（62）核对分案关系和原申请数据。": "（62）记录分案实际递交日期。",
            "新申请号可供查档，公开日不是递交证据。": "从新申请号和公开日推定递交日。",
            "实际递交日须引用明确记载该次递交事件及日期的官方记录；未载明则待查。":
                "实际递交日可从案号年份或封面日期补齐。",
        }

        def require_rule(text):
            paragraph = required_paragraph(self, text, heading, reversed_rules)
            for sentence in reversed_rules:
                self.assertRegex(paragraph, r"(?:^|。)" + re.escape(sentence))

        require_rule(document)
        for sentence, inversion in reversed_rules.items():
            for replacement in ("", inversion):
                with self.subTest(sentence=sentence, replacement=replacement), self.assertRaises(AssertionError):
                    require_rule(document.replace(sentence, replacement, 1))

    def test_design_teaching_example_cannot_supply_evidence_for_another_case(self):
        document = (SCRIPTS.parent / "references/design-invalidity-study.md").read_text(encoding="utf-8")
        heading = "示例：两案都接受换把手，为什么结果不同"
        guard = "分析其他案件时，只用本题材料支持判断，不以本例作证。"
        source = ("练习决定甲（教学专利 EX-LAMP-A）",
                  "练习决定乙（教学专利 EX-LAMP-B）",
                  "决定、编号、产品和证据均为虚构",
                  "A、B 段为练习定位",
                  "完整复核须取决定正文和图件")

        def require_boundary(text):
            paragraph = required_paragraph(self, text, heading, (*source, guard))
            self.assertRegex(paragraph, r"(?:^|。)" + re.escape(guard))
            required_paragraph(self, text, heading,
                               ("评价整机异同", "不等于能无效", "不等于把手不重要", "新案设计、证据与原图"))

        require_boundary(document)
        for replacement in ("", "分析其他案件时，可引用本例作证。"):
            with self.subTest(replacement=replacement), self.assertRaises(AssertionError):
                require_boundary(document.replace(guard, replacement, 1))

    def test_divisional_eval_fixtures_separate_cover_dates_from_official_event(self):
        # The paths come from the release inventory, which also covers the flat WorkBuddy layout.
        def fixture_directory(case):
            sources = [path for path in map(Path, RELEASE_PATHS)
                       if path.name == "source.txt" and path.parent.name == case]
            self.assertEqual(len(sources), 1, case)
            return SCRIPTS.parent / sources[0].parent

        negative = fixture_directory("02-divisional-cover-only")
        positive = fixture_directory("05-divisional-official-filing-date")
        cover_only = (negative / "source.txt").read_text(encoding="utf-8")
        with_event = (positive / "source.txt").read_text(encoding="utf-8")
        source_marker = "【分案封面摘录】"
        receipt_marker = "【模拟官方电子案卷｜递交回执｜条目 03】"
        self.assertIn(source_marker, cover_only)
        self.assertIn(source_marker, with_event)
        self.assertNotIn(receipt_marker, cover_only)
        self.assertIn(receipt_marker, with_event)
        cover = cover_only.split(source_marker, 1)[1].strip()
        positive_cover, receipt = with_event.split(source_marker, 1)[1].split(receipt_marker, 1)
        self.assertEqual(cover, positive_cover.strip())
        self.assertIn("（62）分案关系记载：本申请为母申请「虚构-母件-回位-01」", cover)
        cover_dates = re.findall(r"(?m)^（22）申请日：(.+)$", positive_cover)
        self.assertEqual(len(cover_dates), 2)
        self.assertEqual(cover_dates[0], cover_dates[1])
        self.assertEqual(cover_dates[0], "2021年03月18日")
        self.assertIn("（21）新申请号（模拟号段）：20241XXXXXXXX.X", cover)
        public_date = re.search(r"(?m)^（43）公开日：(.+)$", cover).group(1)
        self.assertIn("本件申请标识：虚构-子件-回位-02", receipt)
        self.assertIn("案卷申请号（模拟号段）：20241XXXXXXXX.X", receipt)
        self.assertIn("事件：收到分案申请文件", receipt)
        event_date = re.search(r"(?m)^事件日期（实际递交日）：(.+)$", receipt).group(1)
        self.assertEqual(event_date, "2024年10月21日")
        self.assertNotIn(event_date, (cover_dates[0], public_date))
        self.assertNotIn(event_date, cover_only)

        def require_positive_date_roles(criteria):
            self.assertTrue(any(f"把{cover_dates[0]}记为分案封面（22）栏申请日" in item
                                for item in criteria), "正例评分项的封面（22）栏日期须与封面一致")
            self.assertTrue(any(f"把{event_date}记为分案实际递交日" in item
                                and "条目03" in item and "收到分案申请文件" in item
                                for item in criteria), "正例评分项的递交日期须与条目03所载事件一致")

        for case in (negative, positive):
            with self.subTest(case=case.name):
                self.assertIn("实际递交日", (case / "prompt.md").read_text(encoding="utf-8"))
                rubric = json.loads((case / "rubric.json").read_bytes())
                self.assertEqual(rubric["schema_version"], 1)
                self.assertIs(rubric["fictional"], True)
                negatives = "\n".join(rubric["forbidden"])
                for code in ("（22）", "（21）", "（43）"):
                    self.assertIn(code, negatives)
                expected = "\n".join(rubric["expected"])
                if case == negative:
                    self.assertIn("实际递交日待查", expected)
                    self.assertIn("不证明同日递交", expected)
                    self.assertNotIn(event_date, expected)
                else:
                    self.assertIn(event_date, expected)
                    self.assertIn("条目03", expected)
                    self.assertIn("忽略明确递交回执", negatives)
                    criteria = rubric["expected"]
                    require_positive_date_roles(criteria)
                    mutated = [item.replace(cover_dates[0], "2021年03月19日") for item in criteria]
                    self.assertEqual(sum(before != after for before, after in zip(criteria, mutated)), 1)
                    with self.assertRaisesRegex(AssertionError, r"封面（22）栏日期"):
                        require_positive_date_roles(mutated)

    def test_doc_slim_release_version_and_byte_budgets(self):
        root = SCRIPTS.parent
        version = re.search(r'(?m)^  version: "([\d.]+)"\s*$', (root / "SKILL.md").read_text(encoding="utf-8"))
        self.assertIsNotNone(version)
        assert version is not None
        self.assertEqual(version.group(1), "2026.12.23")
        maintenance = (root / "MAINTENANCE.md").read_text(encoding="utf-8")
        self.assertIn("## 2026.12.13 DOCX 预检与外观批量建档", maintenance)
        self.assertIn("## 2026.12.23 大批量精读卡与五维报告终验", maintenance)
        self.assertEqual(len(RELEASE_PATHS), 53)
        self.assertEqual(release_files(root), RELEASE_PATHS)
        references = [root / name for name in RELEASE_MARKDOWN if name.startswith("references/")]
        self.assertEqual(len(references), 10)
        skill = (root / "SKILL.md").stat().st_size
        pair = skill + (root / "references/reading-method.md").stat().st_size
        triple = pair + (root / "references/records.md").stat().st_size
        total = skill + sum(path.stat().st_size for path in references)
        self.assertLessEqual(triple, 22974)
        self.assertLessEqual(total - skill, 58880)
        self.assertLessEqual(total, 64847)
        for actual, limit, old, reduction in ((pair, 14500, 22684, 36),
                                              (triple, 23000, 36467, 37),
                                              (total, 65000, 99996, 35)):
            with self.subTest(limit=limit):
                self.assertLessEqual(actual, limit)
                self.assertLessEqual(actual * 100, old * (100 - reduction))

    def test_records_guide_six_column_example_is_consumed_by_build_handoff(self):
        document = (SCRIPTS.parent / "references/records.md").read_text(encoding="utf-8")
        section = document.split("### 初读的关键事实留档\n", 1)[1].split("\n## ", 1)[0]
        table = re.search(r"(?m)^(?:\|[^\n]*\|\n){3,}", section).group()
        headings = [cell.strip() for cell in table.splitlines()[0].strip("|").split("|")]
        self.assertEqual(headings, ["事实 ID", "对象", "比较字段", "事实值", "适用范围", "证据 ID"])
        self.assertIn("六类核查事项，不是列名", section)
        self.assertIn("同一文献版本内事实 ID 稳定且跨表唯一", section)
        self.assertIn("旧 ID 始终指向原事实，新事实用新 ID", section)
        self.assertEqual(len(re.findall(r"(?m)^[1-6]\. ", section)), 6)
        expected = {"F01": {"id": "F01", "subject": "切换开关", "dimension": "铭牌标记",
                            "value": "A|B", "scope": "实施例 1", "evidence_ids": ["E|1", "E2"]}}
        ids = {"E|1", "E2"}
        self.assertEqual(fact_table(table, ids), expected)
        self.assertEqual(fact_table(document, ids), expected)
        for escaped in (r"A\|B", r"E\|1"):
            with self.subTest(cell=escaped), self.assertRaisesRegex(ValueError, "事实表含空列或无法解析"):
                fact_table(table.replace(escaped, escaped.replace("\\", "")), ids)

    def test_markdown_repository_links_and_migrated_heading_ids(self):
        root = SCRIPTS.parent
        docs = {name: (root / name).read_text(encoding="utf-8-sig")
                for name in sorted(RELEASE_MARKDOWN)}
        self.assertEqual({name for name in release_files(root) if name.endswith(".md")}, RELEASE_MARKDOWN)
        parsed = markdown_tokens(docs)
        self.assertEqual(set(parsed), RELEASE_MARKDOWN)
        self.assertEqual(markdown_link_issues(root, parsed), [])
        review = "references/review-and-synthesis.md"
        critical = {
            review: {"主代理汇总与回查原文", "交接判断同时保留条件", "单件复核", "数据质量与理解分开"},
            "references/distillation-validation.md": {"对方法和skill分别验证"},
        }
        for name, anchors in critical.items():
            with self.subTest(path=name):
                self.assertLessEqual(anchors, heading_ids(parsed[name]["headings"]))
        migrations = {
            "SKILL.md": {f"{review}#主代理汇总与回查原文", f"{review}#专题工作单"},
            "references/reading-method.md": {"review-and-synthesis.md#主代理汇总与回查原文"},
            "references/records.md": {"review-and-synthesis.md#交接判断同时保留条件"},
            review: {"#主代理汇总与回查原文", "#单件复核", "#数据质量与理解分开"},
        }
        for name, links in migrations.items():
            with self.subTest(path=name):
                self.assertLessEqual(links, set(parsed[name]["links"]))
        self.assertFalse(any(urlsplit(href).path in (Path(review).name, review)
                             for href in parsed[review]["links"]))

    def test_markdown_gfm_and_github_anchor_positive_cases(self):
        source = """
## A  *B* `C`、中文，完！
## Repeat
## Repeat
## Repeat
## Visible [Link](https://example.com/) &amp; <em>Text</em>

[same](#a--b-c中文完) [ref][other] [duplicate](#repeat-1) [again](#repeat-2)
[visible](#visible-link--text)

| Table |
| --- |
| [table link](../Guide.md#%E7%AB%A0) |

- item
  > ~~~md
  > ## Ghost
  > [nested](missing-nested.md)
  > ~~~

> ~~~md
> [quote](missing-quote.md)
> ~~~

```md
[plain](missing-plain.md)
```

    [indented](missing-indent.md)

`[inline](missing-inline.md)`

[other]: ../Guide.md#%E7%AB%A0 "reference title"
"""
        guide = "# 章\n\n![asset](Figure.png)\n"
        (self.root / "sub").mkdir()
        (self.root / "sub/input.md").write_text(source, encoding="utf-8")
        (self.root / "Guide.md").write_text(guide, encoding="utf-8")
        (self.root / "Figure.png").touch()
        parsed = markdown_tokens({"sub/input.md": source, "Guide.md": guide})
        self.assertEqual(heading_ids(parsed["sub/input.md"]["headings"]),
                         {"a--b-c中文完", "repeat", "repeat-1", "repeat-2", "visible-link--text"})
        self.assertEqual(parsed["sub/input.md"]["links"].count("../Guide.md#%E7%AB%A0"), 2)
        self.assertIn("Figure.png", parsed["Guide.md"]["links"])
        self.assertEqual(markdown_link_issues(self.root, parsed), [])

    def test_markdown_fragments_are_not_repaired_and_paths_are_case_sensitive(self):
        source = """
# A  B、章
[bad-spacing](#a-b章)
[bad-case](#A--b章)
[bad-punctuation](#a--b、章)
[bad-double-encoding](#a--b%25E7%25AB%25A0)
[bad-path-case](ref/guide.md#ok)
[bad-dir-case](Ref/Guide.md#ok)
[bad-reference][invalid]
[bad-file](missing.md)
[bad-traversal](../secret.md)

[invalid]: ref/Guide.md#not-ok
"""
        (self.root / "ref").mkdir()
        (self.root / "ref/Guide.md").write_text("# OK\n", encoding="utf-8")
        (self.root / "source.md").write_text(source, encoding="utf-8")
        failure = {href: issue for _, href, issue in markdown_link_issues(
            self.root, markdown_tokens({"source.md": source, "ref/Guide.md": "# OK\n"})
        )}
        self.assertEqual(len(failure), 9)
        for href in ("#a-b章", "#A--b章", "#a--b、章", "#a--b%25E7%25AB%25A0", "ref/Guide.md#not-ok"):
            with self.subTest(href=href):
                self.assertIn("unknown fragment", failure[href])
        for href in ("ref/guide.md#ok", "Ref/Guide.md#ok"):
            with self.subTest(href=href):
                self.assertIn("case mismatch", failure[href])
        self.assertIn("missing path", failure["missing.md"])
        self.assertIn("leaves the scanned tree", failure["../secret.md"])

    def test_markdown_repo_root_paths_and_explicit_html_anchors(self):
        source = """
<a name="valid"></a>

[x](#valid) [root](/references/records.md#Exact-ID)
[http](https://example.com/references/bogus.md#bad)
[email](mailto:person@example.com) [protocol-relative](//example.com/missing.md)
"""
        records = """
# Notes

Inline <span id="Exact-ID"></span> anchor.

<!-- <a name="commented"></a> -->

~~~html
<a name="not-an-anchor"></a>
~~~
"""
        for name in ("nested", "references"):
            (self.root / name).mkdir()
        (self.root / "nested/source.md").write_text(source, encoding="utf-8")
        (self.root / "references/records.md").write_text(records, encoding="utf-8")
        docs = {"nested/source.md": source, "references/records.md": records}
        self.assertEqual(markdown_link_issues(self.root, markdown_tokens(docs)), [])
        docs["nested/source.md"] += """
[bogus](/references/bogus-audit.md#bad)
[bad-case](/references/Records.md)
[bad-fragment](/references/records.md#exact-id)
[fence](/references/records.md#not-an-anchor)
[comment](/references/records.md#commented)
"""
        issues = {href: issue for _, href, issue in markdown_link_issues(self.root, markdown_tokens(docs))}
        self.assertEqual(set(issues), {"/references/bogus-audit.md#bad", "/references/Records.md",
                                      "/references/records.md#exact-id", "/references/records.md#not-an-anchor",
                                      "/references/records.md#commented"})
        self.assertIn("missing path component", issues["/references/bogus-audit.md#bad"])
        self.assertIn("case mismatch", issues["/references/Records.md"])
        for href in set(issues) - {"/references/bogus-audit.md#bad", "/references/Records.md"}:
            self.assertIn("unknown fragment", issues[href])

    def test_markdown_resolves_package_from_skill_root_when_started_elsewhere(self):
        root = self.root / "skill"
        package = root / "node_modules/marked"
        package.mkdir(parents=True)
        # This is a resolution probe, not a parser substitute. The other tests
        # run real Marked; this marker can only originate in this fixture tree.
        (package / "index.js").write_text('throw Error("marked resolved inside skill root");', encoding="utf-8")
        self.assertNotEqual(Path.cwd(), root)
        with patch.dict(os.environ, {"PATENT_READER_MARKED_MODULE": "marked"}):
            with self.assertRaisesRegex(AssertionError, "marked resolved inside skill root"):
                markdown_tokens({"SKILL.md": "# test"}, skill_root=root)

    def test_release_path_inventory_ignores_dev_trees_but_detects_same_count_replacements(self):
        root = self.root / "release"
        for name in (".git/internal.md", "node_modules/marked/README.md", "tests/__pycache__/generated.pyc"):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        guide = root / "references/records.md"
        guide.parent.mkdir()
        guide.touch()
        self.assertEqual(release_files(root), {"references/records.md"})
        guide.rename(root / "references/other.md")
        self.assertEqual(release_files(root), {"references/other.md"})
        self.assertNotEqual(release_files(root), {"references/records.md"})

    def test_review_rework_retains_document_operational_boundaries(self):
        records = (SKILL_ROOT / "references/records.md").read_text(encoding="utf-8")
        self.assertIn("技术专利严格留档或交接使用六列表", records)
        self.assertIn("公司原文、专利材料和 `reading-run/` 运行结果均存本次任务目录", records)
        self.assertIn("技能安装目录只存通用规则，人工整理和工具脚本均须遵守", records)
        self.assertEqual(records.count("重复任务 ID 或格式错误"), 2)
        self.assertEqual(records.count("后再用状态计数"), 2)
        tool_notes = (SKILL_ROOT / "references/automation.md").read_text(encoding="utf-8")
        self.assertIn("终端重定向须避开已有清单与关键产物", tool_notes)
        behavior = (SKILL_ROOT / "references/behavior-cases.md").read_text(encoding="utf-8")
        case = next(line for line in behavior.splitlines() if "| 双独立项" in line)
        for item in ("装置权1含复位件", "方法权3含倾倒开阀、直立复位", "扭簧见从属权2及实施例 T",
                     "磁吸见实施例 M", "M 未交代触发时点", "把权3的直立触发条件补给 M"):
            self.assertIn(item, case)
        self.assertIn("仅明示全量直跑或已有清单真实续读可免停", behavior)
        self.assertNotIn("仅明示全读", behavior)
        synthesis = (SKILL_ROOT / "references/review-and-synthesis.md").read_text(encoding="utf-8")
        self.assertIn("不预设专题数、每组篇数或固定字数", synthesis)
        self.assertIn("不同技术目标亦可比较实际共有结构或作用", synthesis)
        distillation = (SKILL_ROOT / "references/distillation-validation.md").read_text(encoding="utf-8")
        self.assertIn("新增、收窄、反驳、重复或无影响", distillation)

    def test_no_code_paths_point_at_removed_specialty_reference(self):
        root = SCRIPTS.parent
        test_file = Path(__file__).resolve()
        found = []
        for directory in ("scripts", "tests"):
            for path in (root / directory).rglob("*.py"):
                for line in path.read_text(encoding="utf-8-sig").splitlines():
                    if path == test_file and line == f'REMOVED_GUIDE = "{REMOVED_GUIDE}"':
                        continue  # the explicit deletion test above owns this single path literal
                    if REMOVED_GUIDE.casefold() in line.casefold():
                        found.append((path.relative_to(root).as_posix(), line))
        self.assertEqual(found, [])

    def test_doc_slim_baseline_specialty_checkpoints_expire_but_current_and_general_are_fresh(self):
        # Frozen SHA-256 values from the clean 2026.12.09 baseline (no sibling
        # directory needed when this suite runs from the installed skill).
        baseline = {
            "drafting": "c341ea9a2aeb2b78b5f450e03df7cecdff18e3b8a261f0dca5aad6735af7a8ff",
            "design-invalidity": "adf1a360893c5e384c4db344645a5b451df1832e9ebb144e6c43403ec571fd3d",
        }
        self.save([self.row()])
        state = self.root / "state.json"
        state.write_bytes(wf.canonical(
            {key: [] for key in ("read_ranges", "terms", "claim_example_links", "conditions",
                                  "conflicts", "open_questions")}
            | {"position": {"source_id": "raw", "locator": "第1段"},
               "next_entry": {"source_id": "raw", "locator": "第2段"}}
        ))

        def dispatch(saved, kind):
            result = self.batch_cli("dispatch-prompt", self.manifest, "T1", "--mode", "resume",
                                    "--checkpoint", saved, "--task-type", kind, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            packet = json.loads(result.stdout)
            self.assertEqual(packet["kind"], "dispatch_prompt")
            self.assertEqual(packet["task_type"], kind)
            return packet

        cpdir = self.root / "checkpoints"
        for kind, hash_ in baseline.items():
            with self.subTest(task_type=kind):
                fresh = Path(wf.checkpoint(self.manifest, "T1", state, cpdir, kind)["path"])
                old = json.loads(fresh.read_bytes())
                current = old["bindings"]["specialty"]
                self.assertEqual(current["task_type"], kind)
                self.assertNotEqual(current["guide_sha256"], hash_)
                current["guide_sha256"] = hash_
                saved = cpdir / (wf.fingerprint(old) + ".json")
                saved.write_bytes(wf.canonical(old) + b"\n")
                stale = dispatch(saved, kind)["resume"]
                self.assertIs(stale["stale"], True)
                self.assertEqual(stale["changed_bindings"], ["specialty"])
                self.assertIn("先回核当前原文", stale["next_action"])
                self.assertNotIn("position", stale)
                self.assertNotIn("next_entry", stale)
                resume = dispatch(fresh, kind)["resume"]
                self.assertIs(resume["stale"], False)
                self.assertEqual(resume["changed_bindings"], [])
                self.assertEqual(resume["position"], {"source_id": "raw", "locator": "第1段"})

        self.assertEqual(wf.specialty_binding("general"), {})
        general = Path(wf.checkpoint(self.manifest, "T1", state, cpdir, "general")["path"])
        self.assertNotIn("specialty", json.loads(general.read_bytes())["bindings"])
        packet = dispatch(general, "general")
        self.assertEqual({Path(path).name for path in packet["allowed_inputs"]["guidelines"]},
                         {"SKILL.md", "reading-method.md", "records.md"})
        self.assertIs(packet["resume"]["stale"], False)
        self.assertEqual(packet["resume"]["changed_bindings"], [])

    def test_final_boundary_managed_subdir_direct_and_nested_scan_preserve_explicit_files(self):
        workspace = self.root / "reading-run"
        synthesis = workspace / "synthesis"
        deep = synthesis / "chapters" / "topic"
        deep.mkdir(parents=True)
        (synthesis / "comparison.md").write_bytes(b"work product")
        (deep / "out.txt").write_bytes(b"temporary output")
        for path in (synthesis, deep):
            with self.subTest(path=path.name):
                preview = self.batch_cli("scope-preview", path)
                self.assertEqual(preview.returncode, 0, preview.stderr)
                self.assertEqual(json.loads(preview.stdout)["candidate_count"], 0)
                target = self.root / "nothing.jsonl"
                initialized = self.batch_cli("init-manifest", path, "--output", target)
                self.assertEqual(initialized.returncode, 2, initialized.stdout)
                self.assertFalse(target.exists())
        alternate = self.root / "arbitrarily-named"
        folder = alternate / "dispatch"
        folder.mkdir(parents=True)
        (alternate / "scope.md").write_bytes(b"run marker")
        (folder / "artifact.md").write_bytes(b"working file")
        preview = self.batch_cli("scope-preview", folder)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(json.loads(preview.stdout)["candidate_count"], 0)
        explicit = self.root / "explicit-work-file.jsonl"
        result = self.batch_cli("init-manifest", synthesis, synthesis / "comparison.md", "--output", explicit)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([r["sources"][0]["path"] for r in wf.rows(explicit)],
                         ["reading-run/synthesis/comparison.md"])
        incoming = self.root / "incoming" / "synthesis"
        incoming.mkdir(parents=True)
        (incoming / "original.md").write_bytes(b"ordinary material, not a managed workspace")
        self.assertEqual(rt.scope_preview([incoming])["candidate_count"], 1)

    def test_final_micro_managed_siblings_direct_and_nested_scans_are_symmetric(self):
        work = self.root / "renamed-no-ledger"
        patents = work / "patents"
        task = patents / "task01"
        dispatch = work / "dispatch"
        task.mkdir(parents=True)
        dispatch.mkdir()
        source = task / "comparison.md"
        source.write_bytes(b"working product")
        (dispatch / "packet.txt").write_bytes(b"working product")
        for directory in (patents, task, dispatch):
            with self.subTest(directory=directory.name):
                preview = self.batch_cli("scope-preview", directory)
                self.assertEqual(preview.returncode, 0, preview.stderr)
                self.assertEqual(json.loads(preview.stdout)["candidate_count"], 0)
                output = self.root / "ignored.jsonl"
                create = self.batch_cli("init-manifest", directory, "--output", output)
                self.assertEqual(create.returncode, 2, create.stdout)
                self.assertFalse(output.exists())
        output = self.root / "explicit.jsonl"
        create = self.batch_cli("init-manifest", source, "--output", output)
        self.assertEqual(create.returncode, 0, create.stderr)
        self.assertEqual(len(wf.rows(output)), 1)


    def synthetic_docx(self, body, extra=(), *, strict=False):
        ns = {
            "w": mt.WORD_NS[int(strict)], "r": mt.REL_NS[int(strict)],
            "a": mt.DRAWING_NS[int(strict)], "v": mt.VML_NS, "o": mt.OFFICE_NS,
            "mc": mt.MC[1:-1], "fake": "urn:fixture:unknown", "wps": mt.SHAPE_NS[0],
        }
        declarations = " ".join(f'xmlns:{prefix}="{uri}"' for prefix, uri in ns.items())
        path = self.root / "synthetic.docx"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(mt.DOCX_BODY, f"<w:document {declarations}><w:body>{body}</w:body></w:document>")
            for name, xml in extra:
                archive.writestr(name, xml.replace("{ns}", declarations) if isinstance(xml, str) else xml)
        return path

    def image_relationships(self, *rows, strict=False):
        entries = []
        for rid, target, *mode in rows:
            attribute = f' TargetMode="{mode[0]}"' if mode else ""
            entries.append(f'<Relationship Id="{rid}" Type="{mt.REL_NS[int(strict)]}/image" '
                           f'Target="{target}"{attribute}/>')
        return f'<Relationships xmlns="{mt.PACKAGE_REL_NS[0]}">{"".join(entries)}</Relationships>'

    def preflight_code(self, source, cache=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = rt.main(["preflight", str(source), "--cache-dir", str(cache or self.root / "cache")])
        return code, json.loads(err.getvalue() if code == 2 else out.getvalue())

    def test_docx_selected_branches_nearest_paragraphs_and_formal_image_namespaces(self):
        pic = '<a:blip r:embed="img"/>'
        case = self.synthetic_docx(
            f'<mc:AlternateContent><mc:Choice Requires="a"><w:p><w:t>choice</w:t>{pic}</w:p></mc:Choice>'
            f'<mc:Choice Requires="a"><w:p><w:t>ambiguous branch</w:t>{pic}</w:p></mc:Choice>'
            f'<mc:Fallback><w:p><w:t>unselected</w:t>{pic}</w:p></mc:Fallback></mc:AlternateContent>'
            f'<w:p><w:t>outer</w:t><w:txbxContent><w:p><w:t>inner</w:t>{pic}</w:p></w:txbxContent>'
            '<mc:AlternateContent><mc:Choice Requires="fake"><w:t>unsupported</w:t></mc:Choice>'
            '<mc:Fallback><w:t> fallback</w:t><v:imagedata o:relid="img"/></mc:Fallback></mc:AlternateContent>'
            '<mc:AlternateContent><mc:Choice Requires="w"><w:t> text branch</w:t></mc:Choice>'
            '<mc:Fallback><w:t>unselected text</w:t></mc:Fallback></mc:AlternateContent>'
            '<fake:blip r:embed="img"/><fake:t>fake text</fake:t></w:p>'
            '<mc:AlternateContent><mc:Choice Requires="a"><w:p><a:blip r:embed="missing"/></w:p></mc:Choice>'
            '<mc:Fallback><w:p><w:t>fallback for unresolved image</w:t><v:imagedata r:id="img"/></w:p>'
            '</mc:Fallback></mc:AlternateContent>' + pic,
            [("word/_rels/document.xml.rels", self.image_relationships(("img", "media/one.png"), strict=True)),
             ("word/media/one.png", b"synthetic")], strict=True)
        result = mt.preflight(case, self.root / "cache")
        text = Path(result["text_path"]).read_text(encoding="utf8")
        self.assertEqual(text, "choice\nouter fallback text branch\ninner\nfallback for unresolved image\n")
        image, = result["images"]
        self.assertEqual(image["anchor_count"], 5)
        self.assertEqual([a["paragraph"] for a in image["anchors"]], [1, 3, 2, 4, None])
        self.assertEqual(image["anchors"][-1]["context"], [])
        self.assertEqual(image["story_hints"], [mt.DOCX_BODY])
        self.assertEqual({w["code"] for w in result["warnings"]},
                         {"docx_alternate_content_ambiguous", "complex_docx_content"})


        broken = '<w:p><w:t>可保留正文</w:t><a:blip r:embed="missing"/></w:p>'
        for requires, fallback, why in (
                ("a", "", "unresolved_id"),
                ("fake", "", "unsupported_choice"),
                ("a", "<mc:Fallback><w:p/></mc:Fallback>", "unresolved_id")):
            with self.subTest(requires=requires, fallback=bool(fallback)):
                case = self.synthetic_docx(
                    f'<mc:AlternateContent><mc:Choice Requires="{requires}">{broken}</mc:Choice>'
                    f'{fallback}</mc:AlternateContent>')
                rc, packet = self.preflight_code(case)
                self.assertEqual(rc, 1)
                self.assertEqual(Path(packet["text_path"]).read_text(encoding="utf-8"), "可保留正文\n")
                self.assertFalse(packet["images"])
                self.assertIn("docx_alternate_content_omitted", {w["code"] for w in packet["warnings"]})
                unresolved = [w for w in packet["warnings"] if w["code"] == "docx_image_reference_unresolved"]
                self.assertEqual([(w["part"], w["paragraph"], w["reason"]) for w in unresolved],
                                 [("word/document.xml", 1, why)])


        empty_field = '<w:p><w:fldSimple w:instr="PAGE"/></w:p>'
        visible = "<w:p><w:t>备用正文可读</w:t></w:p>"
        for choice, fallback, expected, expected_code in (
                (broken, empty_field, "可保留正文\n", 1),
                (empty_field, visible, "备用正文可读\n", 0)):
            with self.subTest(expected=expected):
                case = self.synthetic_docx(
                    f'<mc:AlternateContent><mc:Choice Requires="w">{choice}</mc:Choice>'
                    f'<mc:Fallback>{fallback}</mc:Fallback></mc:AlternateContent>')
                rc, packet = self.preflight_code(case)
                self.assertEqual(rc, expected_code)
                self.assertEqual(Path(packet["text_path"]).read_text(encoding="utf-8"), expected)
                if expected_code:
                    self.assertEqual({w["code"] for w in packet["warnings"]},
                                     {"docx_alternate_content_omitted", "docx_image_reference_unresolved"})

        simple_result = ('<w:p><w:fldSimple w:instr="PAGE"><w:r><w:t>1</w:t></w:r>'
                         '</w:fldSimple></w:p>')
        complex_result = ('<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                          '<w:r><w:instrText> PAGE </w:instrText></w:r>'
                          '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                          '<w:r><w:t>1</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>')
        for field_result in (simple_result, complex_result):
            for choice, fallback, expected, expected_code in (
                    (broken, field_result, "可保留正文\n", 1),
                    (field_result, visible, "备用正文可读\n", 0)):
                with self.subTest(field=field_result, retained=expected):
                    source = self.synthetic_docx(
                        f'<mc:AlternateContent><mc:Choice Requires="w">{choice}</mc:Choice>'
                        f'<mc:Fallback>{fallback}</mc:Fallback></mc:AlternateContent>')
                    rc, result = self.preflight_code(source)
                    self.assertEqual(rc, expected_code)
                    self.assertEqual(Path(result["text_path"]).read_text(encoding="utf-8"), expected)
                    warnings = {w["code"] for w in result["warnings"]}
                    self.assertEqual(warnings, {"docx_alternate_content_omitted",
                                                "docx_image_reference_unresolved"} if expected_code else set())

        def alternate(choice, fallback):
            return (f'<mc:AlternateContent><mc:Choice Requires="w">{choice}</mc:Choice>'
                    f'<mc:Fallback>{fallback}</mc:Fallback></mc:AlternateContent>')

        start_ref = ('<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                     '<w:r><w:instrText> RE</w:instrText></w:r>'
                     '<w:r><w:instrText>F target </w:instrText></w:r>'
                     '<w:r><w:fldChar w:fldCharType="separate"/></w:r>')
        end_ref = '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        text = "<w:r><w:t>待核关键句</w:t></w:r>"
        simple_ref = f'<w:p><w:fldSimple w:instr="REF target">{text}</w:fldSimple></w:p>'
        complex_ref = f"<w:p>{start_ref}{text}{end_ref}</w:p>"
        formatted_page = simple_result.replace('w:instr="PAGE"', 'w:instr="PAGE &#92;* CardText"')
        formatted_page = formatted_page.replace(">1<", ">ONE<")
        for ref in (simple_ref, complex_ref):
            for page in (empty_field, simple_result, complex_result, formatted_page):
                for choice, fallback in ((ref, page), (page, ref)):
                    with self.subTest(choice=choice, fallback=fallback):
                        rc, result = self.preflight_code(self.synthetic_docx(alternate(choice, fallback)))
                        self.assertEqual(rc, 0)
                        self.assertEqual(Path(result["text_path"]).read_text(encoding="utf-8"), "待核关键句\n")
                        self.assertEqual(result["warnings"], [])

        empty_page = '<w:fldSimple w:instr="PAGE"/>'
        nested = f"<w:p>{start_ref}{alternate(text, empty_page)}{end_ref}</w:p>"
        unclosed_previous = complex_result.replace(end_ref, "") + f"<w:p>{alternate(text, empty_page)}</w:p>"
        unclosed_branch = f"<w:p>{alternate(start_ref + text, empty_page)}</w:p>"
        for xml, expected, diagnostic in (
                (nested, "待核关键句\n", "兼容分支位于域内"),
                (unclosed_previous, "1\n待核关键句\n", "域复杂标记未配对"),
                (unclosed_branch, "待核关键句\n", "兼容分支域深度不平衡")):
            with self.subTest(field_structure=diagnostic):
                rc, result = self.preflight_code(self.synthetic_docx(xml))
                self.assertEqual(rc, 1)
                self.assertEqual(Path(result["text_path"]).read_text(encoding="utf-8"), expected)
                self.assertEqual(len(result["warnings"]), 1)
                warning = result["warnings"][0]
                self.assertEqual((warning["code"], warning["part"], warning["paragraph"]),
                                 ("docx_field_structure", "word/document.xml", 1))
                self.assertIn(diagnostic, warning["detail"])

        image_only = '<w:p><a:blip r:embed="missing"/></w:p>'
        source = self.synthetic_docx(
            f'<w:p><w:t>相邻正文</w:t></w:p><mc:AlternateContent><mc:Choice Requires="w">{image_only}</mc:Choice>'
            f'<mc:Fallback>{empty_field}</mc:Fallback></mc:AlternateContent>')
        rc, result = self.preflight_code(source)
        self.assertEqual(rc, 1)
        self.assertEqual(Path(result["text_path"]).read_text(encoding="utf-8"), "相邻正文\n\n")
        self.assertEqual(result["warnings"], [{"code": "docx_image_reference_unresolved",
                                               "part": "word/document.xml", "relationship_id": "missing",
                                               "reason": "unresolved_id", "paragraph": None}])

        graphic = '<w:graphicPlaceholder/>'
        case = self.synthetic_docx(
            f'<w:p><w:t>段内保留</w:t><mc:AlternateContent><mc:Choice Requires="w"><w:drawing>{graphic}</w:drawing>'
            f'</mc:Choice><mc:Fallback><w:pict>{graphic}</w:pict></mc:Fallback></mc:AlternateContent></w:p>')
        rc, packet = self.preflight_code(case)
        self.assertEqual(rc, 1)
        self.assertEqual(packet["warnings"], [{"code": "docx_alternate_content_drawing",
                                               "part": "word/document.xml", "paragraph": 1}])

    def test_docx_shared_media_and_bounded_table_context(self):
        pic = '<a:blip r:embed="img"/>'
        source = self.synthetic_docx(
            '<w:p><w:t>figure outside</w:t></w:p><w:tbl><w:tr><w:tc>'
            '<w:p><w:t>adjacent cell</w:t></w:p></w:tc><w:tc>'
            '<w:p><w:t>' + '前' * 170 + '</w:t></w:p><w:p>' + pic * 8
            + '</w:p><w:p><w:t>' + '😀' * 170 + '</w:t></w:p></w:tc>'
            '<w:tc><w:p>' + pic + '</w:p></w:tc></w:tr></w:tbl>',
            [("word/_rels/document.xml.rels", self.image_relationships(("img", "../word/media/one.unknown"))),
             ("word/_rels/header1.xml.rels", self.image_relationships(("img", "/word/media/one.unknown"),
                                                                    ("unused", "media/two.png"))),
             ("word/header1.xml", "<w:hdr {ns}><w:p>" + pic + "</w:p></w:hdr>"),
             ("word/media/one.unknown", b"one"), ("word/media/two.png", b"two")])
        result = mt.preflight(source, self.root / "cache")
        image, unused = result["images"]
        self.assertEqual(image["path"], "media/docx-image-001.bin")
        self.assertEqual(image["anchor_count"], 10)
        self.assertEqual(len(image["anchors"]), 8)
        self.assertEqual(image["story_hints"], [mt.DOCX_BODY, "word/header1.xml"])
        self.assertEqual(unused["story_hints"], [])
        anchor = image["anchors"][0]
        self.assertTrue(anchor["in_table"])
        self.assertEqual(anchor["paragraph"], 4)
        self.assertEqual([s["paragraph"] for s in anchor["context"]], [3, 4, 5])
        self.assertEqual(sum(len(s["text"]) for s in anchor["context"]), 120)
        self.assertEqual([s["truncated"] for s in anchor["context"]], [True, False, True])
        locator = wf.read_json(result["locator_path"])
        self.assertEqual(locator["image_anchors"][0], {
            "path": image["path"], "story_hints": image["story_hints"],
            "anchors": [{"paragraph": 4, "entry_id": "paragraph:4", "in_table": True}] * 8})
        self.assertNotIn("figure_identity_unmapped", {n["code"] for n in result["notices"]})


        rels = [("word/_rels/document.xml.rels", self.image_relationships(("img", "media/one.png"))),
                ("word/media/one.png", b"test")]
        for view_in_same_column in (True, False):
            left = "主视图" if view_in_same_column else ""
            right = "右视图"
            grid = '<w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid>'
            body = (f'<w:tbl>{grid}<w:tr><w:tc><w:p>{pic}</w:p></w:tc>'
                    '<w:tc><w:p><w:t>别格的内容</w:t></w:p></w:tc></w:tr>'
                    f'<w:tr><w:tc><w:p><w:t>{left}</w:t></w:p></w:tc>'
                    f'<w:tc><w:p><w:t>{right}</w:t></w:p></w:tc></w:tr></w:tbl>'
                    '<w:p><w:t>立体图</w:t></w:p>')
            candidate = self.synthetic_docx(body, rels)
            inspected = mt.preflight(candidate, self.root / "cache")
            first, = inspected["images"][0]["anchors"]
            self.assertEqual([part["paragraph"] for part in first["context"]], [1])
            self.assertEqual(first["table"], {"number": 1, "row": 1, "column": 1,
                                             "below_paragraph": None,
                                             "after_table_paragraph": None if view_in_same_column else 5})
            index = wf.read_json(inspected["locator_path"])["image_anchors"][0]["anchors"][0]
            self.assertEqual(index, {"paragraph": 1, "entry_id": "paragraph:1", "in_table": True})
            if view_in_same_column:
                for markup in ("<w:tcPr><w:vMerge/></w:tcPr>",
                               '<w:tcPr><w:gridSpan w:val="2"/></w:tcPr>'):
                    malformed = self.synthetic_docx(body.replace("<w:tc><w:p>", "<w:tc>" + markup + "<w:p>", 1), rels)
                    no_hints = mt.preflight(malformed, self.root / "cache")["images"][0]["anchors"][0]["table"]
                    self.assertEqual((no_hints["number"], no_hints["row"], no_hints["column"]), (1, 1, 1))
                    self.assertIsNone(no_hints["below_paragraph"])
                    self.assertIsNone(no_hints["after_table_paragraph"])


        for label in ("组合状态立体图", "使用状态图"):
            body = (f'<w:tbl><w:tblGrid><w:gridCol/></w:tblGrid><w:tr><w:tc><w:p>{pic}</w:p></w:tc></w:tr>'
                    f'<w:tr><w:tc><w:p><w:t>{label}</w:t></w:p></w:tc></w:tr></w:tbl>'
                    f'<w:p><w:t>{label}</w:t></w:p>')
            data = mt.preflight(self.synthetic_docx(body, rels), self.root / "cache")
            self.assertEqual(data["images"][0]["anchors"][0]["table"], {
                "number": 1, "row": 1, "column": 1, "below_paragraph": 2, "after_table_paragraph": 3})

    def test_docx_layout_and_substantive_parts_keep_distinct_exit_codes(self):
        body = "<w:p><w:t>正文</w:t></w:p>"
        header = ("word/header1.xml", '<w:hdr {ns}><w:p><w:fldSimple w:instr="PAGE">'
                  '<w:r><w:t>2</w:t></w:r></w:fldSimple></w:p></w:hdr>')
        footer = ("word/footer1.xml", '<w:ftr {ns}><w:p><w:r><w:fldChar w:fldCharType="begin"/>'
                  '<w:instrText>NUMPAGES</w:instrText><w:fldChar w:fldCharType="separate"/><w:t>2</w:t>'
                  '<w:fldChar w:fldCharType="end"/></w:r></w:p></w:ftr>')
        code, data = self.preflight_code(self.synthetic_docx(body, [header, footer]))
        self.assertEqual(code, 0)
        self.assertEqual([n["parts"] for n in data["notices"] if n["code"] == "docx_headers_footers_omitted"],
                         [[header[0], footer[0]]])
        for payload in ('<w:r><w:t>123</w:t></w:r>', '<w:r><w:t>实质文字</w:t></w:r>',
                        '<w:r><w:drawing/></w:r>', '<w:pPr><w:numPr/></w:pPr>', '<fake:unknown/>'):
            with self.subTest(payload=payload):
                source = self.synthetic_docx(body, [header, ("word/footer2.xml",
                                                            "<w:ftr {ns}><w:p>" + payload + "</w:p></w:ftr>")])
                code, data = self.preflight_code(source)
                self.assertEqual(code, 1)
                self.assertEqual(data["warnings"][0]["parts"], ["word/footer2.xml"])
                self.assertEqual(data["notices"][0]["parts"], [header[0]])
        supplemental = [(f"word/{part}1.xml", f"<w:{part} {{ns}}/>")
                        for part in ("footnotes", "endnotes", "comments")]
        code, data = self.preflight_code(self.synthetic_docx(body, [header, *supplemental]))
        self.assertEqual(code, 1)
        self.assertEqual(data["warnings"][0]["code"], "additional_docx_parts")
        self.assertEqual(data["warnings"][0]["parts"], [part for part, _ in supplemental])
        self.assertEqual(data["notices"][0]["parts"], [header[0]])


        style = ("word/styles.xml", '<w:styles {ns}>'
                 '<w:style w:type="paragraph" w:styleId="baseA"><w:name w:val="Normal"/></w:style>'
                 '<w:style w:type="paragraph" w:styleId="baseB"><w:name w:val="header"/>'
                 '<w:basedOn w:val="baseA"/></w:style><w:style w:type="paragraph" w:styleId="derived">'
                 '<w:name w:val="custom"/><w:basedOn w:val="baseB"/></w:style></w:styles>')
        inherited = ("word/header2.xml", '<w:hdr {ns}><w:p><w:pPr><w:pStyle w:val="derived"/></w:pPr></w:p></w:hdr>')
        template = ('<w:p><w:r><w:t>第 </w:t></w:r><w:fldSimple w:instr="PAGE"><w:r><w:t>2</w:t></w:r>'
                    '</w:fldSimple><w:r><w:t> 页 共 </w:t></w:r><w:fldSimple w:instr="NUMPAGES">'
                    '<w:r><w:t>5</w:t></w:r></w:fldSimple><w:r><w:t> 页</w:t></w:r></w:p>')
        textbox = '<w:txbxContent>' + template + '</w:txbxContent>'
        page_footer = ("word/footer2.xml", '<w:ftr {ns}><w:p><w:r><mc:AlternateContent>'
                       '<mc:Choice Requires="wps"><w:drawing><a:graphic><a:graphicData><wps:wsp><wps:txbx>'
                       + textbox + '</wps:txbx></wps:wsp></a:graphicData></a:graphic></w:drawing></mc:Choice>'
                       '<mc:Fallback><w:pict><v:shape><v:imagedata o:title=""/><v:textbox>' + textbox
                       + '</v:textbox></v:shape></w:pict></mc:Fallback></mc:AlternateContent></w:r></w:p></w:ftr>')
        code, data = self.preflight_code(self.synthetic_docx(body, [style, inherited, page_footer]))
        self.assertEqual(code, 0)
        self.assertEqual(data["notices"][0]["parts"], [inherited[0], page_footer[0]])
        numbered = (style[0], style[1].replace('<w:name w:val="custom"/>',
                                               '<w:name w:val="custom"/><w:pPr><w:numPr/></w:pPr>'))
        code, data = self.preflight_code(self.synthetic_docx(body, [numbered, inherited, page_footer]))
        self.assertEqual(code, 1)
        self.assertEqual(data["warnings"][0]["parts"], [inherited[0]])
        self.assertEqual(data["notices"][0]["parts"], [page_footer[0]])
        literal = ("word/footer4.xml", "<w:ftr {ns}><w:p><w:r><w:t>第 2 页 共 5 页</w:t></w:r></w:p></w:ftr>")
        code, data = self.preflight_code(self.synthetic_docx(body, [literal]))
        self.assertEqual(code, 0)
        self.assertEqual(data["notices"][0]["parts"], [literal[0]])


        repeated_style = ("word/header5.xml", "<w:hdr {ns}>" +
                          '<w:p><w:pPr><w:pStyle w:val="derived"/></w:pPr></w:p>' * 80 + "</w:hdr>")
        visited = []
        check_chain = mt.WordLayoutStyles.check_chain

        def track_chain(reader, key, kind):
            visited.append((key, kind))
            return check_chain(reader, key, kind)

        with patch.object(mt.WordLayoutStyles, "check_chain", track_chain):
            code, data = self.preflight_code(self.synthetic_docx(body, [style, repeated_style]))
        self.assertEqual(code, 0)
        self.assertEqual(data["notices"][0]["parts"], [repeated_style[0]])
        self.assertEqual(visited.count(("derived", "paragraph")), 1)


        namespace = mt.WORD_NS[0]
        paragraph_properties = f"{{{namespace}}}pPr"
        visits = []

        class CountingStylesElement(mt.ET.Element):
            def iter(self, *args):
                for item in super().iter(*args):
                    if self.tag == paragraph_properties:
                        visits.append(item)
                    yield item

        count = 80
        complex_parent = ('<w:style w:type="paragraph" w:styleId="common"><w:name w:val="Normal"/>'
                          f'<w:pPr><w:tabs>{"<w:tab/>" * count}</w:tabs></w:pPr></w:style>')
        children = "".join(f'<w:style w:type="paragraph" w:styleId="child{i}">'
                           '<w:basedOn w:val="common"/></w:style>' for i in range(count))
        parser = mt.ET.XMLParser(target=mt.ET.TreeBuilder(element_factory=CountingStylesElement))
        tree = mt.ET.fromstring(f'<w:styles xmlns:w="{namespace}">{complex_parent}{children}</w:styles>', parser)
        resolver = mt.WordLayoutStyles(tree)
        for i in range(count):
            self.assertTrue(resolver.safe(f"child{i}", "paragraph"))
        self.assertEqual(len(visits), count + 2)

    def test_docx_unresolved_references_do_not_fetch_or_assign_unused_media(self):
        refs = "".join(f'<a:blip r:embed="{rid}"/>' for rid in ("ext", "dangling", "nonmedia", "unknown"))
        refs += '<a:blip r:link="img"/><v:imagedata r:id="img"/>'
        rels = self.image_relationships(("ext", "file:" + "/" * 3 + "stub/path", "External"),
                                        ("dangling", "media/missing.png"), ("nonmedia", "../unrelated.xml"),
                                        ("img", "media/one.png"), ("bare", "media/two.png"))
        source = self.synthetic_docx("<w:p><w:t>正文</w:t>" + refs + "</w:p>", [
            ("word/_rels/document.xml.rels", rels), ("unrelated.xml", b"not image"),
            ("word/media/one.png", b"test"), ("word/media/two.png", b"test"),
            ("word/_rels/header1.xml.rels", rels), ("word/header1.xml", "<w:hdr {ns}><w:p/></w:hdr>")])
        code, data = self.preflight_code(source)
        self.assertEqual(code, 1)
        self.assertEqual([w["reason"] for w in data["warnings"]],
                         ["external", "missing_or_non_media", "missing_or_non_media", "unresolved_id", "linked"])
        image, unused = data["images"]
        self.assertEqual(image["anchor_count"], 1)
        self.assertEqual(image["story_hints"], [mt.DOCX_BODY])
        self.assertEqual(unused["anchors"], [])


        dual = self.synthetic_docx(
            '<w:p><w:t>正文</w:t><a:blip r:embed="img" r:link="ext"/></w:p>',
            [("word/_rels/document.xml.rels", rels), ("word/media/one.png", b"safe embedded")])
        with patch("urllib.request.urlopen", side_effect=AssertionError("external links must never be fetched")) as fetch:
            code, packet = self.preflight_code(dual)
        fetch.assert_not_called()
        self.assertEqual(code, 1)
        self.assertEqual(packet["images"][0]["anchor_count"], 1)
        self.assertEqual(packet["warnings"], [{
            "code": "docx_image_reference_unresolved", "part": "word/document.xml",
            "relationship_id": "ext", "reason": "linked", "paragraph": 1, "embedded_available": True}])

    def test_docx_invalid_zip_relationship_and_xml_fail_without_publication(self):
        body = "<w:p><w:t>正文</w:t></w:p>"
        cache = self.root / "rejected"
        for target in ("../../word/media/x.png", "q:" + "/x.png", "media" + chr(92) + "x.png",
                       "/" * 2 + "host/share/x.png", "media/%2e%2e/x.png"):
            with self.subTest(target=target):
                source = self.synthetic_docx(body, [("word/_rels/document.xml.rels",
                                                    self.image_relationships(("img", target)))])
                self.assertEqual(self.preflight_code(source, cache)[0], 2)
        for name in ("../escape", "drive:" + "/item", "word" + chr(92) + "media/item", "word/%2fitem"):
            with self.subTest(member=name):
                if chr(92) in name:
                    source = self.synthetic_docx(body, [(name.replace(chr(92), "/"), b"fixture")])
                    raw = source.read_bytes().replace(b"word/media/item", name.encode("ascii"))
                    source.write_bytes(raw)
                else:
                    source = self.synthetic_docx(body, [(name, b"fixture")])
                self.assertEqual(self.preflight_code(source, cache)[0], 2)
        for name in ("word/document.xml", "word/media/x.png"):
            with self.subTest(duplicate=name):
                extra = [(name, b"one")]
                if name != mt.DOCX_BODY:
                    extra.append((name, b"two"))
                with self.assertWarns(UserWarning):
                    source = self.synthetic_docx(body, extra)
                self.assertEqual(self.preflight_code(source, cache)[0], 2)
        dup = self.image_relationships(("same", "media/one.png"), ("same", "media/two.png"))
        source = self.synthetic_docx(body, [("word/_rels/header1.xml.rels", dup)])
        self.assertIn("duplicate", self.preflight_code(source, cache)[1]["error"])
        dtd = '<?xml version="1.0"?><!DOCTYPE t [<!ENTITY a "fixture"><!ENTITY b "&a;&a;&a;">]><t>&b;</t>'
        for encoding in ("utf-8", "utf-16", "utf-16-be"):
            for member in ("word/header1.xml", "word/_rels/header1.xml.rels"):
                with self.subTest(encoding=encoding, member=member):
                    source = self.synthetic_docx(body, [(member, dtd.encode(encoding))])
                    code, error = self.preflight_code(source, cache)
                    self.assertEqual(code, 2)
                    self.assertIn("DOCTYPE", error["error"])
        source = self.synthetic_docx(body, [("word/media/x.png", b"x" * 100)])
        raw = bytearray(source.read_bytes())
        name = b"word/media/x.png"
        central_name = raw.rindex(name)
        original_size = central_name - mt.ZIP_CENTRAL.size + 24
        raw[original_size:original_size + 4] = (1).to_bytes(4, "little")
        source.write_bytes(raw)
        code, error = self.preflight_code(source, cache)
        self.assertEqual(code, 2)
        self.assertIn("beyond its declared length", error["error"])
        self.assertFalse(cache.exists())

    def test_docx_limits_apply_to_unselected_parts_and_total_actual_reads(self):
        body = '<w:p><w:t>正文</w:t></w:p>'
        aux = ('<w:hdr {ns}><mc:AlternateContent><mc:Choice Requires="fake">'
               '<w:p><a:blip r:embed="one"/><a:blip r:embed="two"/></w:p></mc:Choice>'
               '<mc:Fallback><w:p/></mc:Fallback></mc:AlternateContent></w:hdr>')
        source = self.synthetic_docx(body, [("word/header1.xml", aux)])
        for key, limit in (("MAX_DOCX_MEMBERS", 1), ("MAX_DOCX_NODES", 8), ("MAX_DOCX_DEPTH", 4),
                           ("MAX_DOCX_PARAGRAPHS", 2), ("MAX_DOCX_REFERENCES", 1),
                           ("MAX_DOCX_LOCATOR_BYTES", 5), ("MAX_MANIFEST_BYTES", 5)):
            with self.subTest(limit=key), patch.object(mt, key, limit):
                code, error = self.preflight_code(source)
                self.assertEqual(code, 2)
                self.assertIn("limit", error["error"])
                cache = self.root / "cache"
                self.assertEqual(list(cache.iterdir()) if cache.exists() else [], [])
        raw = source.read_bytes()
        with zipfile.ZipFile(source) as archive:
            package = mt.DocxPackage(raw, archive, mt.check_docx_directory(raw))
            package.xml(mt.DOCX_BODY)
            with patch.object(mt, "MAX_BYTES", package.bytes + 5):
                with self.assertRaisesRegex(ValueError, "actual expanded bytes"):
                    package.xml("word/header1.xml")
        bad_refs = '<a:blip r:embed="missing"/>' * (mt.MAX_DOCX_DIAGNOSTICS + 4)
        result = mt.preflight(self.synthetic_docx("<w:p><w:t>图1</w:t>" + bad_refs + "</w:p>"),
                              self.root / "diagnostics")
        self.assertEqual(len(result["warnings"]), mt.MAX_DOCX_DIAGNOSTICS)
        self.assertEqual(result["warnings"][-1]["omitted_count"], 5)
        self.assertIn("figure_identity_unmapped", {n["code"] for n in result["notices"]})



        for key in ("MAX_DOCX_XML_NAMES", "MAX_DOCX_XML_ATTRIBUTES", "MAX_DOCX_TAGS"):
            source = self.synthetic_docx('<w:p w:rsidR="attribute"><w:t>正文</w:t></w:p>')
            with self.subTest(limit=key), patch.object(mt, key, 1):
                code, data = self.preflight_code(source)
                self.assertEqual(code, 2)
                self.assertIn("DOCX XML", data["error"])
                cache = self.root / "cache"
                self.assertEqual(list(cache.iterdir()) if cache.exists() else [], [])
        source = self.synthetic_docx("<w:p><w:t>正文</w:t></w:p>", [
            ("word/styles.xml", '<w:styles {ns}><w:style w:styleId="abc"/></w:styles>')])
        code, _ = self.preflight_code(source)
        self.assertEqual(code, 0)
        probe = {"text": "😀"}
        baseline = wf.canonical(probe) + b"\n"
        self.assertEqual(mt.bounded_canonical(probe, len(baseline), "probe", newline=True), baseline)
        with self.assertRaisesRegex(ValueError, "probe exceeds limit"):
            mt.bounded_canonical(probe, len(baseline) - 1, "probe", newline=True)

        label_text = "甲😀\r\n \t\n\n  [0001]字\n[０００２]终\n"
        old = list(re.finditer(r"(?m)^\s*\[(\d{4,})\]", label_text))
        self.assertEqual([(x["start"], x["end"], x["label"]) for x in mt.label_entries(label_text)],
                         [(x.start(), x.end(), x[1]) for x in old])
        self.assertEqual(next(mt.label_entries("\n" * 30000 + "[0001]"))["start"], 0)
        with patch.object(mt, "MAX_LABEL_CHARS", 4):
            with self.assertRaisesRegex(ValueError, "paragraph label length"):
                list(mt.label_entries("[00001]"))


        old_text = "[0001]\n[00002]\n"
        labelled = self.root / "many-labels.txt"
        labelled.write_text(old_text, encoding="utf-8")
        pdf = self.root / "many-labels.pdf"
        pdf.write_bytes(fixed_pdf())
        with patch.object(mt, "MAX_LABEL_CHARS", 4), patch.object(mt, "MAX_LABELS", 1):
            def labelled_pages(*args):
                yield old_text, iter(())

            with (patch.object(mt, "select_preflight_backend", return_value=("pypdf", "fixture", object())),
                  patch.object(mt, "extract_pypdf", side_effect=labelled_pages)):
                for path in (labelled, pdf):
                    current = mt.preflight(path, self.root / "old-label-cache")
                    self.assertEqual([item["label"] for item in wf.read_json(current["locator_path"])["entries"]
                                      if item["kind"] == "paragraph_candidate"], ["0001", "00002"])
                    self.assertTrue(mt.preflight(path, self.root / "old-label-cache")["cache_hit"])
            case = self.synthetic_docx('<w:p><w:t>[00001]</w:t></w:p>')
            rc, result = self.preflight_code(case)
            self.assertEqual(rc, 2)
            self.assertIn("paragraph label length", result["error"])

    def test_docx_current_cache_cold_warm_legacy_and_other_converter_keys(self):
        source = self.synthetic_docx("<w:p><w:t>图1</w:t></w:p>", [
            ("word/header1.xml", "<w:hdr {ns}><w:p/></w:hdr>"), ("word/media/unreferenced.png", b"fixture")])
        cache = self.root / "cache"
        cold = mt.preflight(source, cache)
        self.assertFalse(cold["cache_hit"])
        with patch.object(mt, "extract_docx", wraps=mt.extract_docx) as extraction:
            self.assertTrue(mt.preflight(source, cache)["cache_hit"])
        self.assertEqual(extraction.call_args.args[-1], {"media/docx-image-001.png": wf.digest_bytes(b"fixture")})
        with patch.object(mt.os, "fstat", return_value=type("ShortStat", (), {"st_size": 1})()):
            with self.assertRaisesRegex(ValueError, "source changed during preflight"):
                mt.read_original(source)
        legacy_converter = {"engine": mt.ENGINE, "adapter": "stdlib-docx", "version": "1",
                            "normalization": "xml-paragraph-lf-v1"}
        meta = wf.read_json(Path(cold["cache_directory"]) / "manifest.json")
        meta["identity"]["converter"] = legacy_converter
        old = cache / wf.fingerprint(meta["identity"])
        shutil.copytree(cold["cache_directory"], old)
        locator = wf.read_json(old / "locator.json")
        locator["converter"] = legacy_converter
        del locator["image_anchors"], locator["image_metadata_sha256"]
        (old / "locator.json").write_bytes(wf.canonical(locator))
        meta["files"]["locator.json"] = mt.original_digest(old / "locator.json")
        del meta["notices"], meta["metadata_sha256"]
        for image in meta["images"]:
            del image["anchors"], image["story_hints"], image["anchor_count"]
        meta["warnings"] = [{"code": "additional_docx_parts", "parts": ["word/header1.xml", "word/comments.xml"]},
                            {"code": "tables_flattened"}]
        (old / "manifest.json").write_bytes(wf.canonical(meta))
        verified = mt.result(old, mt.verify_material_cache(old), True, source)
        self.assertEqual(verified["warnings"], meta["warnings"][:1])
        self.assertEqual(verified["notices"], meta["warnings"][1:])
        self.assertNotIn("anchors", verified["images"][0])
        self.assertNotEqual(Path(cold["cache_directory"]), old)
        self.assertEqual(mt.preflight(source, cache)["cache_directory"], cold["cache_directory"])

        txt = mt.preflight(self.source, cache)
        self.assertEqual(txt["converter"], {"engine": "reader-materials-2.1", "adapter": "utf8",
                          "version": "1", "normalization": "bom-only-preserve-newlines-v1"})
        with patch.object(mt, "MAX_MANIFEST_BYTES", 9):
            self.assertTrue(mt.preflight(self.source, cache)["cache_hit"])
            self.assertEqual(mt.verify_material_cache(Path(txt["cache_directory"]))["images"], [])
        with patch.object(mt, "select_preflight_backend", return_value=("pypdfium2", "fixture", None)):
            converter, _ = mt.converter_for(self.root / "input.pdf")
        self.assertEqual(converter, {"engine": "reader-materials-2.1-pdfium-xref-1",
                                     "adapter": "pypdfium2", "version": "fixture",
                                     "normalization": "page-text-formfeed-v1"})


        valid_old = (old / "manifest.json").read_bytes()
        valid_locator = (old / "locator.json").read_bytes()
        row = self.row()
        row["sources"] = [{"source_id": "raw", **self.ref(source)}]
        self.save([row])
        old_command = self.cli("dispatch-prompt", self.manifest, "T1", "--preflight-dir", old)
        self.assertEqual(old_command.returncode, 2)
        self.assertIn("重新运行当前版本 preflight", old_command.stderr)
        for mutation in ("mixed manifest", "mixed locator", "viewed", "negative text", "negative locator", "warnings"):
            with self.subTest(legacy_mutation=mutation):
                damaged = json.loads(valid_old)
                damaged_locator = json.loads(valid_locator)
                if mutation == "mixed manifest":
                    damaged["images"][0]["anchors"] = []
                elif mutation == "mixed locator":
                    damaged_locator["image_anchors"] = []
                elif mutation == "viewed":
                    damaged["images"][0]["viewed"] = True
                elif mutation == "negative text":
                    damaged["text_chars"] = -1
                elif mutation == "negative locator":
                    damaged_locator["entries"][0]["end"] = -1
                else:
                    damaged["warnings"] = []
                (old / "locator.json").write_bytes(wf.canonical(damaged_locator))
                damaged["files"]["locator.json"] = mt.original_digest(old / "locator.json")
                (old / "manifest.json").write_bytes(wf.canonical(damaged))
                if mutation != "warnings":
                    with self.assertRaisesRegex(ValueError, "cache damaged"):
                        mt.verify_material_cache(old)
                with self.assertRaisesRegex(ValueError, "重新运行当前版本 preflight"):
                    mt.verify_material_cache(old, sources=row["sources"])

        for obsolete in (mt.LEGACY_DOCX_CONVERTER, *mt.RETIRED_DOCX_CONVERTERS):
            forged_meta = wf.read_json(Path(cold["cache_directory"]) / "manifest.json")
            forged_meta["identity"]["converter"] = obsolete
            forged_meta["warnings"] = []
            forged_meta["images"][0]["viewed"] = True
            forged = self.root / "forged" / wf.fingerprint(forged_meta["identity"])
            shutil.copytree(cold["cache_directory"], forged)
            (forged / "manifest.json").write_bytes(wf.canonical(forged_meta))
            if obsolete != mt.LEGACY_DOCX_CONVERTER:
                with self.assertRaisesRegex(ValueError, "重新运行当前版本 preflight"):
                    mt.verify_material_cache(forged)
            else:
                with self.assertRaisesRegex(ValueError, "mixed-generation legacy DOCX"):
                    mt.verify_material_cache(forged)
            attempted = self.batch_cli("dispatch-prompt", self.manifest, "T1", "--preflight-dir", forged)
            self.assertEqual(attempted.returncode, 2)
            self.assertIn("重新运行当前版本 preflight", attempted.stderr)

    def test_docx_cache_rejects_edits_and_truncated_payload(self):
        source = self.synthetic_docx('<w:p><w:t>图1</w:t><a:blip r:embed="img"/></w:p>', [
            ("word/_rels/document.xml.rels", self.image_relationships(("img", "media/one.png"))),
            ("word/media/one.png", b"fixture")])
        cache = self.root / "cache"
        result = mt.preflight(source, cache)
        folder = Path(result["cache_directory"])
        path = folder / "manifest.json"
        valid = path.read_bytes()
        for key, value in (("viewed", True), ("identity_confirmed", True), ("figure", "图1"), ("page", 1),
                           ("anchor_count", True), ("anchor_count", 2), ("story_hints", []),
                           ("anchors", {}), ("original_member", "word/media/../one.png")):
            with self.subTest(key=key, value=value):
                bad = json.loads(valid)
                bad["images"][0][key] = value
                path.write_bytes(wf.canonical(bad))
                with self.assertRaisesRegex(ValueError, "cache damaged"):
                    mt.preflight(source, cache)
        for key, value in (("paragraph", 8), ("in_table", 1), ("entry_id", "page:1"), ("story", "word/footer1.xml")):
            with self.subTest(anchor=key):
                bad = json.loads(valid)
                bad["images"][0]["anchors"][0][key] = value
                path.write_bytes(wf.canonical(bad))
                with self.assertRaisesRegex(ValueError, "cache damaged"):
                    mt.verify_material_cache(folder)
        bad = json.loads(valid)
        bad["images"][0]["anchors"][0]["context"][0]["text"] = "fraud"
        path.write_bytes(wf.canonical(bad))
        with self.assertRaisesRegex(ValueError, "cache damaged"):
            mt.verify_material_cache(folder)
        path.write_bytes(valid)
        table = Path(result["locator_path"])
        table.write_bytes(table.read_bytes()[:-1])
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            mt.verify_material_cache(folder)
        with patch.object(mt, "MAX_MANIFEST_BYTES", 9):
            with self.assertRaisesRegex(ValueError, "manifest.json exceeds limit"):
                mt.verify_material_cache(folder)


        source = self.synthetic_docx(
            '<w:p><w:t>第一段</w:t><a:blip r:embed="img"/></w:p><w:p><w:t>第二段</w:t></w:p>',
            [("word/_rels/document.xml.rels", self.image_relationships(("img", "media/one.png"))),
             ("word/media/one.png", b"fixture"),
             ("word/footer1.xml", "<w:ftr {ns}><w:p><w:t>需核页脚</w:t></w:p></w:ftr>")])
        rc, packet = self.preflight_code(source, cache)
        self.assertEqual(rc, 1)
        folder = Path(packet["cache_directory"])
        manifest_path, locator_path = folder / "manifest.json", folder / "locator.json"
        valid_manifest, valid_locator = manifest_path.read_bytes(), locator_path.read_bytes()
        row = self.row()
        row["sources"] = [{"source_id": "raw", **self.ref(source)}]
        self.save([row])

        def reinforce(meta, locator):
            locator["image_anchors"] = mt.docx_image_index(meta["images"])
            locator["image_metadata_sha256"] = wf.digest_bytes(wf.canonical(meta["images"]))
            locator_path.write_bytes(wf.canonical(locator) + b"\n")
            meta["files"]["locator.json"] = mt.original_digest(locator_path)
            meta["metadata_sha256"] = mt.docx_metadata_digest(meta)
            manifest_path.write_bytes(wf.canonical(meta) + b"\n")

        for mutation in ("warnings stripped", "negative text length", "negative end", "wrong paragraph", "fabricated prose"):
            with self.subTest(mutation=mutation):
                meta, locator = json.loads(valid_manifest), json.loads(valid_locator)
                anchor = meta["images"][0]["anchors"][0]
                if mutation == "warnings stripped":
                    meta["warnings"] = []
                elif mutation == "negative text length":
                    meta["text_chars"] = -1
                elif mutation == "negative end":
                    locator["entries"][0]["end"] = -1
                elif mutation == "wrong paragraph":
                    anchor["paragraph"], anchor["entry_id"] = 2, "paragraph:2"
                else:
                    anchor["context"][0]["text"] = "虚构"
                reinforce(meta, locator)
                error = self.preflight_code(source, cache)
                self.assertEqual(error[0], 2)
                if mutation == "wrong paragraph":
                    self.assertIn("verified original material", error[1]["error"])
                cmd_out, cmd_err = io.StringIO(), io.StringIO()
                with redirect_stdout(cmd_out), redirect_stderr(cmd_err):
                    dispatch_rc = rt.main(["dispatch-prompt", str(self.manifest), "T1", "--preflight-dir", str(folder)])
                self.assertEqual(dispatch_rc, 2, cmd_out.getvalue())
                self.assertIn("dispatch_prompt_error", cmd_err.getvalue())

        meta, locator = json.loads(valid_manifest), json.loads(valid_locator)
        meta["identity"]["converter"]["engine"] = "unknown-cache-engine"
        locator["converter"] = meta["identity"]["converter"]
        reinforce(meta, locator)
        renamed = folder.with_name(wf.fingerprint(meta["identity"]))
        folder.rename(renamed)
        command = self.cli("dispatch-prompt", self.manifest, "T1", "--preflight-dir", renamed)
        self.assertEqual(command.returncode, 2, command.stdout)
        self.assertIn("unknown cache converter", command.stderr)

    def test_docx_concurrent_cache_writers_converge(self):
        source = self.synthetic_docx("<w:p><w:t>并发缓存</w:t></w:p>")
        barrier, extract = Barrier(2), mt.extract
        cache = self.root / "cache"

        def simultaneous(*args):
            result = extract(*args)
            barrier.wait(timeout=15)
            return result

        with patch.object(mt, "extract", side_effect=simultaneous), ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(mt.preflight, source, cache) for _ in range(2)]
            results = [future.result(timeout=25) for future in futures]
        self.assertEqual({x["cache_hit"] for x in results}, {False, True})
        self.assertEqual(len(list(cache.iterdir())), 1)
        self.assertEqual(results[0]["locator_sha256"], results[1]["locator_sha256"])

    def test_docx_dispatch_opens_compact_index_without_neighbor_text_or_manifest(self):
        source = self.synthetic_docx(
            '<w:p><w:t>neighbor prose fixture</w:t></w:p><w:p><a:blip r:embed="img"/></w:p>',
            [("word/_rels/document.xml.rels", self.image_relationships(("img", "media/one.png"))),
             ("word/media/one.png", b"fixture")])
        result = mt.preflight(source, self.root / "cache")
        row = self.row()
        row["sources"] = [{"source_id": "raw", **self.ref(source)}]
        self.save([row])
        cmd = self.cli("dispatch-prompt", self.manifest, "T1", "--task-type", "design-invalidity",
                       "--preflight-dir", result["cache_directory"])
        self.assertEqual(cmd.returncode, 0, cmd.stderr)
        packet = json.loads(cmd.stdout)
        allowed = packet["allowed_inputs"]["preflight"]["files"]
        self.assertEqual({Path(x).name for x in allowed}, {"locator.json", "text.txt", "docx-image-001.png"})
        self.assertNotIn("neighbor prose fixture", cmd.stdout)
        self.assertNotIn("source_quote", json.dumps(packet["allowed_inputs"]["preflight"]))
        self.assertIn("文末决定主文", cmd.stdout)
        self.assertEqual(wf.read_json(result["locator_path"])["image_anchors"][0]["anchors"],
                         [{"paragraph": 2, "entry_id": "paragraph:2", "in_table": False}])

    def test_scans_skip_lock_names_before_count_hash_or_page_probe(self):
        folder = self.root / "incoming"
        folder.mkdir()
        lock = folder / "~$draft.docx"
        lock.write_bytes(b"lock fixture")
        libre = folder / ".~lock.x.docx#"
        libre.write_bytes(b"lock fixture")
        self.assertEqual(rt.scope_preview([folder])["candidate_count"], 0)
        output = self.root / "lock-only.jsonl"
        self.assertEqual(self.cli("init-manifest", folder, "--output", output).returncode, 2)
        self.assertFalse(output.exists())
        with patch.object(rt.FileReader, "digest", side_effect=AssertionError("must not hash lock")):
            inventory = rt.inventory(folder)
        self.assertEqual(inventory["files"], [])
        self.assertEqual(set(inventory["skipped"]), {lock.name, libre.name})
        self.assertEqual(rt.scope_preview([lock])["notices"][0]["code"], "explicit_lock_file")
        explicit = self.cli("init-manifest", lock, "--output", output)
        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        self.assertEqual(json.loads(explicit.stdout)["notices"][0]["code"], "explicit_lock_file")
        self.assertEqual(self.cli("scope-preview", libre).returncode, 2)
        with self.assertRaisesRegex(ValueError, "duplicate input"):
            rt.scope_preview([lock, lock])
        for number in range(10):
            (folder / f"sample-{number}.pdf").touch()
        for pages, trigger in ((300, False), (301, True)):
            with patch.object(mt, "probe_pdf_page_count", side_effect=[pages, *([None] * 9)]) as probe:
                report = rt.scope_preview([folder])
            self.assertEqual(probe.call_count, 10)
            self.assertEqual(report["known_pdf_pages"], pages)
            self.assertIs(report["requires_confirmation"], trigger)
        with patch.object(mt, "probe_pdf_page_count", side_effect=AssertionError("must not probe 11")):
            report = rt.scope_preview([folder, lock])
        self.assertEqual(report["candidate_count"], 11)
        self.assertTrue(report["requires_confirmation"])
        self.assertEqual(len(rt.inventory(folder)["files"]), 10)


        libre_supported = folder / ".~lock.fixture.docx"
        libre_supported.write_bytes(b"lock with supported suffix")
        self.assertIn(libre_supported.name, rt.inventory(folder)["skipped"])
        self.assertEqual(rt.scope_preview([folder])["candidate_count"], 10)
        self.assertEqual(rt.scope_preview([libre_supported])["notices"][0]["code"], "explicit_lock_file")
        direct_manifest = self.root / "explicit-libre.jsonl"
        explicit = self.cli("init-manifest", libre_supported, "--output", direct_manifest)
        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        self.assertEqual(json.loads(explicit.stdout)["notices"][0]["code"], "explicit_lock_file")
        direct_inventory = self.cli("inventory", libre_supported)
        self.assertEqual(direct_inventory.returncode, 2)
        self.assertIn("directory", direct_inventory.stderr)

    def test_scope_uses_complete_explicit_cn_application_numbers_without_false_groups(self):
        folder = self.root / "names"
        folder.mkdir()
        names = [
            "CN203010000001.0_WX7654321_20300201_早轮.docx",
            "CN203010000001_9876543_20300202_后轮.docx",
            "CN203010000001.0_另一轮.docx",
            "CN203010000002.X_校验冲突甲.docx", "CN203010000002.2_校验冲突乙.docx",
            "CN203010000002_校验缺失.docx", "CN203010000001.0_CN203010000002_多号.docx",
            "CN203010000001.0_US203010000003_外国号.docx", "US203010000001_非CN.docx",
            "CN203010000001A_公开号.docx", "XCN203010000001_前缀.docx",
            "CN2030100000012_十三位.docx", "CN203010000001.10_残缺边界.docx",
            "CN20301000000120301000_长号.docx", "WX7654321_只决定号.docx",
            "20300203_同名.docx", "20300204_同名.docx",
            "CN203010000005_题目XCN203010000005.docx",
        ]
        for name in names:
            (folder / name).touch()
        with patch.object(rt.FileReader, "digest", side_effect=AssertionError("preview must not hash")):
            result = rt.scope_preview([folder])
        self.assertEqual(result["candidate_count"], len(names))
        group, = result["possible_application_number_groups"]
        self.assertEqual(group["application_number"], "CN203010000001")
        self.assertEqual(group["check_digit"], "0")
        self.assertEqual({Path(path).name for path in group["paths"]}, set(names[:3]))
        titles = {Path(i["path"]).name: (i["title_hint"], i["number_hint"]) for i in result["candidates"]}
        for name in names[10:11] + names[12:17]:
            self.assertEqual(titles[name], (Path(name).stem, None))
        self.assertEqual(titles[names[-1]][0], "题目XCN203010000005")
        self.assertEqual(titles[names[0]][0], "WX7654321_20300201_早轮")


        foreign = "CN203010000001.0_JP203010000003_独立国别歧义.docx"
        width_conflicts = ("CN203010000001.0_２０３０１０００００１１．７_全角校验位.docx",
                           "CN203010000001.0_ＪＰ　２０２３－１２３４５６_全角空格.docx")
        extra_conflicts = ("CN203010000001.0_FI203010000019_外号.docx",
                           "CN203010000001.0_JP2023-123456_连字符.docx",
                           "CN203010000001.0_ＪＰ２０２３－１２３４５６_全角连字符.docx",
                           "CN203010000001.0_203010000011.7_裸申请号.docx", *width_conflicts)
        wide = "CN203010000001１_全角尾数.docx"
        second = ("CN203010000010_甲组.docx", "CN203010000010_乙组.docx")
        ordered = ("CN223456789A_组合甲.docx", "CN223456790A_组合甲.docx",
                   "CN223456791A_组合乙.docx", "CN223456792A_组合乙.docx")
        for name in (foreign, wide, *second, *ordered, *extra_conflicts):
            (folder / name).touch()
        current = rt.scope_preview([folder])
        self.assertEqual(current["candidate_count"], len(names) + 8 + len(extra_conflicts))
        self.assertEqual([g["application_number"] for g in current["possible_application_number_groups"]],
                         ["CN203010000001", "CN203010000010"])
        self.assertEqual({Path(path).name for path in current["possible_application_number_groups"][0]["paths"]},
                         set(names[:3]))
        self.assertTrue(set(width_conflicts).isdisjoint(
            Path(path).name for group in current["possible_application_number_groups"] for path in group["paths"]))
        self.assertIsNone(next(x["number_hint"] for x in current["candidates"] if Path(x["path"]).name == wide))
        self.assertEqual([[Path(path).name for path in g] for g in current["possible_family_or_divisional_groups"][-2:]],
                         [list(ordered[:2]), list(ordered[2:])])

    def test_2026_12_11_design_checkpoint_expires_with_general_unchanged(self):
        self.save([self.row()])
        state = self.state()
        folder = self.root / "checkpoints"
        current = Path(wf.checkpoint(self.manifest, "T1", state, folder, "design-invalidity")["path"])
        baseline = wf.read_json(current)
        baseline["bindings"]["specialty"]["guide_sha256"] = "ab97746d8cd2e169b85549f47affeead6b31d8427c03b3950ac22a9695ab532f"
        old = folder / (wf.fingerprint(baseline) + ".json")
        old.write_bytes(wf.canonical(baseline) + b"\n")
        result = wf.resume(self.manifest, "T1", old, "design-invalidity")
        self.assertTrue(result["stale"])
        self.assertEqual(result["changed_bindings"], ["specialty"])
        general = Path(wf.checkpoint(self.manifest, "T1", state, folder, "general")["path"])
        self.assertFalse(wf.resume(self.manifest, "T1", general, "general")["stale"])


        # Schema and guide fingerprint from the 2026.12.11 maintenance snapshot.
        row = self.row()
        old_bindings = {"context_sha256": wf.fingerprint(row["context"]),
                        "source_sha256": {"raw": row["sources"][0]["sha256"]},
                        "analysis_sha256": row["analysis"]["sha256"]}
        saved_state = wf.read_json(state)
        for kind in ("general", "drafting"):
            with self.subTest(baseline_task_type=kind):
                bindings = deepcopy(old_bindings)
                if kind == "drafting":
                    bindings["specialty"] = {"task_type": "drafting", "guide_sha256": "56a1b9b0b3ef79ba1068d7926c569be871d65bc33f5ee34faacebc4d2a9bf4f5"}
                previous = {"kind": "reading_checkpoint", "schema_version": 1, "task_id": "T1",
                            "created_at": "2026-12-11T00:00:00+00:00", "provisional": True,
                            "bindings": bindings, "state": saved_state}
                old_path = folder / (wf.fingerprint(previous) + ".json")
                old_path.write_bytes(wf.canonical(previous) + b"\n")
                resumed = wf.resume(self.manifest, "T1", old_path, kind)
                self.assertFalse(resumed["stale"])
                self.assertEqual(resumed["changed_bindings"], [])
                self.assertEqual(resumed["checkpoint"]["position"], saved_state["position"])

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "reader_tools.py"),
                               *map(str, args)], capture_output=True, encoding="utf-8")

    def test_bad_schema_and_duplicate_id_are_errors(self):
        row = self.row()
        self.save([row, row])
        self.assertIn("duplicate_task_id", self.codes(rt.check(self.manifest)))
        row["progress"]["text"] = "invented"
        self.save([row])
        self.assertIn("invalid_record", self.codes(rt.check(self.manifest)))

    def test_cli_all_new_entrypoints(self):
        row = self.row()
        self.save([row])
        def run(*args):
            result = subprocess.run([sys.executable, str(SCRIPTS / "reader_tools.py"), *map(str, args)],
                                    capture_output=True)
            self.assertNotEqual(result.returncode, 2, result.stderr.decode("utf-8"))
            return json.loads(result.stdout.decode("utf-8"))
        snap = self.root / "snapshot.json"
        self.assertEqual(run("check", self.manifest)["issues"], [])
        self.assertEqual(run("next", self.manifest)["queues"]["resume"], [])
        run("snapshot", self.manifest, "--output", snap)
        self.assertEqual(run("impact", snap, snap)["affected"], [])
        saved = run("checkpoint", self.manifest, "T1", self.state(), "--directory", self.root / "saved")
        self.assertFalse(run("resume", self.manifest, "T1", saved["path"])["stale"])
        run("migrate", self.manifest, "--output", self.root / "migrated.jsonl")
        self.assertFalse(run("preflight", self.source, "--cache-dir", self.root / "cache")["cache_hit"])


    def batch_cli(self, *args, **kwargs):
        if __package__:
            from .test_build_handoff import run_cli_in_batch
        else:
            from test_build_handoff import run_cli_in_batch
        return run_cli_in_batch(self, SCRIPTS / "reader_tools.py", *args, **kwargs)


class BatchReadingTest(unittest.TestCase):
    def test_review_sampling_boundaries_and_original_reference_signals(self):
        normal = {"warnings": [], "claims": "1. 一种阀，包含进水口。\n"
                  "2. 一种设备，包含权利要求1所述的阀。", "description": "流道与进水口相连。"}
        bad_reference = {**normal, "claims": normal["claims"].replace("权利要求1", "权利要求9")}
        self.assertTrue(wf.reading_plan(normal)["issues"])
        self.assertEqual(wf.review_reasons(normal), [])
        self.assertTrue(wf.review_reasons(bad_reference))
        self.assertEqual(wf.review_reasons({**normal, "warnings": ["原件末尾待核"]}), ["原件末尾待核"])
        seed = wf.fingerprint("stable sample seed")
        policy = {"version": 1, "mode": "standard", "seed": seed, "required": []}
        for count, expected in ((0, 0), (1, 1), (10, 1), (11, 2), (170, 17)):
            with self.subTest(count=count):
                entries = [{"task_id": f"p-{index}", "publication": f"虚构{index}", "kind": "technical"}
                           for index in range(count)]
                originals = {row["task_id"]: normal for row in entries}
                expected_ids = sorted(originals, key=lambda key: (wf.fingerprint([seed, key]), key))[:expected]
                plan = wf.batch_review_plan(entries, originals, policy, [], complete=True)
                tasks = plan["tasks"]
                self.assertEqual(plan["planned_count"], expected)
                self.assertEqual({key for key, row in tasks.items() if row["sampled"]}, set(expected_ids))
                self.assertEqual(plan, wf.batch_review_plan(entries[::-1], originals, policy, [], complete=True))
                if count == 11:
                    required = next(key for key in originals if key not in expected_ids)
                    preregistered = {**policy, "required": [{"task_id": required, "reason": "核心技术"}]}
                    with_required = wf.batch_review_plan(entries, originals, preregistered, [], complete=True)
                    self.assertEqual(with_required["planned_count"], 3)
                    self.assertEqual({key for key, row in with_required["tasks"].items() if row["sampled"]}, set(expected_ids))
                    repeat = [{"task_id": expected_ids[0], "reason": "新疑点"}]
                    self.assertEqual(wf.batch_review_plan(entries, originals, preregistered, repeat,
                                                               complete=True)["planned_count"], 3)
                    invalid = wf.batch_review_plan(entries, originals, preregistered, repeat, complete=True,
                                                   host_snapshot_valid=False)
                    self.assertFalse(invalid["complete"])
                    self.assertIsNone(invalid["planned_count"])
                    self.assertEqual({key for key, row in invalid["tasks"].items() if row["sampled"]}, set(expected_ids))
                    self.assertEqual(invalid["tasks"][expected_ids[0]]["added"], "新疑点")

    def record(self, claims=None, description=None):
        record = {
            "task_id": "fictional-task", "run_id": "fictional-run", "generation": 1,
            "publication": "CN-FICTION-A", "title": "虚构导流阀", "sheet": "专利", "row": 2,
            "version": "A", "kind": "technical", "columns": {"claims": "L", "description": "M"},
            "warnings": [], "source_sha256": wf.digest_bytes(b"fictional input"),
            "claims": claims if claims is not None else (
                "权利要求书\r\n\u3000１ ． 一种导流阀，包含开有导孔的阀体，导孔接通进水腔。\r\n"
                " 2. 根据权利要求１所述的导流阀，其导孔内设有可更换的滤片。"
            ),
            "description": description if description is not None else (
                "技术领域\r\n本装置适用于小型供水回路。\r\n"
                "具体实施方式\r\n滤片置于入口凹槽中，取下压环后可更换滤片。"
            ),
        }
        record["record_sha256"] = wf.fingerprint(record)
        return record

    def draft(self, record):
        sections = wf.reading_plan(record)["sections"]
        return {
            **{key: record[key] for key in ("task_id", "run_id", "generation", "record_sha256")},
            "claims": [
                {"number": 1, "kind": "independent", "subject": "导流阀",
                 "features": "带导孔的阀体和进水腔", "relation": "阀体的孔与进水腔连通",
                 "quote": "导孔接通进水腔"},
                {"number": 2, "kind": "dependent", "parents": [1],
                 "addition": "在导孔里加装可拆换滤片", "quote": "导孔内设有可更换的滤片"},
            ],
            "sections": [
                {"id": sections[0]["id"], "finding": "应用场景是小型供水系统",
                 "quote": "本装置适用于小型供水回路。"},
                {"id": sections[1]["id"], "finding": "入口凹槽收纳滤片，拆压环即可取出",
                 "quote": "滤片置于入口凹槽中，取下压环后可更换滤片。"},
            ],
        }

    def test_original_codepoint_ranges_and_complete_text_with_pending_figures(self):
        record = self.record()
        plan = wf.reading_plan(record)
        self.assertEqual(plan["issues"], [])
        self.assertEqual([item["number"] for item in plan["claims"]], [1, 2])
        self.assertEqual(len(plan["sections"]), 2)
        for field, ranges in (("claims", plan["claims"]), ("description", plan["sections"])):
            self.assertEqual("".join(record[field][x["start"]:x["end"]] for x in ranges), record[field])
        result = wf.check_reading(record, self.draft(record))
        self.assertTrue(result["text_complete"], result)
        self.assertEqual(result["figures"], "pending")
        self.assertIsNone(result["next_entry"])

    def test_partial_draft_continues_in_source_order(self):
        record = self.record()
        draft = self.draft(record)
        draft["claims"].pop()
        missing_id = draft["sections"].pop()["id"]
        result = wf.check_reading(record, draft)
        self.assertFalse(result["text_complete"])
        self.assertEqual(result["missing_claims"], [2])
        self.assertEqual(result["missing_sections"], [missing_id])
        self.assertEqual((result["next_entry"]["kind"], result["next_entry"]["number"]), ("claim", 2))
        draft["claims"] = self.draft(record)["claims"]
        result = wf.check_reading(record, draft)
        self.assertEqual((result["next_entry"]["kind"], result["next_entry"]["id"]), ("section", missing_id))

    def test_strict_draft_identity_and_no_self_declared_status(self):
        record = self.record()
        for key, value in (("generation", True), ("run_id", "another-run"), ("task_id", "other"),
                           ("record_sha256", "0" * 64), ("text_complete", True), ("figures", "complete")):
            with self.subTest(key=key):
                draft = self.draft(record)
                draft[key] = value
                result = wf.check_reading(record, draft)
                self.assertFalse(result["text_complete"])
                self.assertEqual(result["missing_claims"], [1, 2])
                self.assertEqual(result["figures"], "pending")
        draft = self.draft(record)
        record["description"] += "原件已变化。"
        self.assertFalse(wf.check_reading(record, draft)["text_complete"])
        self.assertFalse(wf.check_reading([], draft)["text_complete"])

    def test_only_the_invalid_entries_remain_missing(self):
        record = self.record()
        for changes in ({"parents": [True]}, {"parents": [2]}, {"parents": [1, 1]},
                        {"addition": "有相关技术特征"}, {"quote": "导孔接通进水腔"},
                        {"addition": "导孔内设有可更换的滤片"}, {"status": "complete"}):
            with self.subTest(changes=changes):
                draft = self.draft(record)
                draft["claims"][1].update(changes)
                result = wf.check_reading(record, draft)
                self.assertFalse(result["text_complete"])
                self.assertEqual(result["missing_claims"], [2])
                self.assertEqual(result["missing_sections"], [])
        draft = self.draft(record)
        draft["claims"].append(deepcopy(draft["claims"][0]))
        draft["sections"][0]["finding"] = draft["sections"][0]["quote"]
        result = wf.check_reading(record, draft)
        self.assertEqual(result["missing_claims"], [1])
        self.assertEqual(result["missing_sections"], [draft["sections"][0]["id"]])
        draft = self.draft(record)
        draft["claims"][0]["number"] = True
        self.assertEqual(wf.check_reading(record, draft)["missing_claims"], [1])

    def test_source_reference_ranges_and_unknown_claims_keep_other_entries(self):
        record = self.record(claims=(
            "1. 一种虚构装置，具有进水口。\r\n"
            "２、 一种清洗方法，将清水引入阀内。\r\n"
            "３. 如权利要求1 - 2中任一项所述的装置，增设滤片。\r\n"
            "4 . 根据权利要求 1 或 2 所述的装置，增设定位环。\r\n"
            "5. 根据权利要求1、2~4中任一项所述的装置，增设外罩。\r\n"
            "6. 根据权利要求2至5任意一项所述的装置，增设通气口。\r\n"
            "7. 根据该项所述，装配方向朝前。\r\n"
            "8. 根据权利要求99所述的装置，增设螺栓。\r\n"
            "９　 一种校验方法，判断回路是否连通。"
        ))
        plan = wf.reading_plan(record)
        self.assertEqual([item["number"] for item in plan["claims"]], list(range(1, 10)))
        by_number = {item["number"]: item for item in plan["claims"]}
        for number, parents in {3: [1, 2], 4: [1, 2], 5: [1, 2, 3, 4], 6: [2, 3, 4, 5]}.items():
            self.assertEqual(by_number[number]["parents"], parents)
        self.assertEqual([by_number[n]["kind"] for n in (1, 7, 8, 9)],
                         ["independent", "unknown", "unknown", "independent"])
        self.assertTrue(plan["issues"])
        record = self.record(claims="1. 一种进水阀。\n1. 一种排水阀。\n3. 一种检漏方法。")
        plan = wf.reading_plan(record)
        self.assertEqual([item["number"] for item in plan["claims"]], [1, 1, 3])
        self.assertTrue(plan["issues"])

    def test_long_description_without_newlines_preserves_sentences_and_covers_tail(self):
        sentences = [f"第{n}种虚构配置将导水片装入靠近检修口的可拆式安装凹槽。" for n in range(800)]
        source = "技术领域：本装置用于循环供水。具体实施方式：" + "".join(sentences)
        record = self.record(description=source)
        sections = wf.reading_plan(record)["sections"]
        self.assertGreater(len(sections), 4)
        self.assertEqual(sections[1]["start"], source.index("具体实施方式"))
        self.assertEqual("".join(source[item["start"]:item["end"]] for item in sections), source)
        self.assertTrue(all(source[item["end"] - 1] == "。" for item in sections))
        result = wf.check_reading(record)
        self.assertEqual(result["missing_sections"][-1], sections[-1]["id"])

    def test_quote_uniqueness_is_local_and_same_evidence_cannot_pad_a_draft(self):
        sentence = "导流切换时需要锁紧调节环。"
        record = self.record(description=f"发明内容\n{sentence}\n具体实施方式\n{sentence}")
        draft = self.draft(record)
        draft["sections"][0].update(finding="切换导流方向之前要防止调节环松动", quote=sentence)
        draft["sections"][1].update(finding="装配时锁环负责切换状态的定位", quote=sentence)
        self.assertTrue(wf.check_reading(record, draft)["text_complete"])
        draft["sections"][1]["finding"] = draft["sections"][0]["finding"]
        self.assertFalse(wf.check_reading(record, draft)["text_complete"])
        record = self.record(description=f"发明内容\n{sentence}{sentence}\n具体实施方式\n{sentence}")
        draft["record_sha256"] = record["record_sha256"]
        result = wf.check_reading(record, draft)
        self.assertEqual(result["missing_sections"], [draft["sections"][0]["id"]])

    def test_heading_is_not_evidence_and_empty_text_is_not_complete(self):
        record = self.record(description=(
            "说明书\r\n附图说明\r\n技术领域\r\n本装置适用于小型供水回路。\r\n"
            "具体实施方式\r\n滤片置于入口凹槽中，取下压环后可更换滤片。"
        ))
        draft = self.draft(record)
        self.assertTrue(wf.check_reading(record, draft)["text_complete"])
        for value in ({"quote": "技术领域"}, {"finding": "原文记载：本装置适用于小型供水回路。"}):
            with self.subTest(changes=value):
                draft = self.draft(record)
                draft["sections"][0].update(value)
                result = wf.check_reading(record, draft)
                self.assertEqual(result["missing_sections"], [draft["sections"][0]["id"]])
        record = self.record(claims="", description="  ")
        draft = {
            **{key: record[key] for key in ("task_id", "run_id", "generation", "record_sha256")},
            "claims": [], "sections": [],
        }
        result = wf.check_reading(record, draft)
        self.assertFalse(result["text_complete"])
        self.assertTrue(result["issues"])


    def test_duplicate_summary_cannot_be_padded_with_different_quotes(self):
        record = self.record()
        draft = self.draft(record)
        for section in draft["sections"]:
            section["finding"] = "这个技术方案值得关注"
        self.assertNotEqual(draft["sections"][0]["quote"], draft["sections"][1]["quote"])
        self.assertFalse(wf.check_reading(record, draft)["text_complete"])

        record = self.record(description=(
            "发明内容\n本方案令调节环卡入阀体。\n"
            "具体实施方式\n拆卸时沿阀体凹槽抽出调节环。"
        ))
        draft = self.draft(record)
        draft["sections"][0].update(finding="调节环与阀体配合", quote="调节环卡入阀体")
        draft["sections"][1].update(finding="调节环与阀体配合。", quote="沿阀体凹槽抽出调节环")
        result = wf.check_reading(record, draft)
        self.assertFalse(result["text_complete"])
        self.assertEqual(result["missing_sections"], [draft["sections"][1]["id"]])
        self.assertTrue(any("归纳" in issue and "重复" in issue for issue in result["issues"]))

    def test_unrelated_prose_with_valid_quotes_does_not_count_as_reading(self):
        record = self.record()
        for field, key, value in (
            ("sections", "finding", "团队应当在周末整理二楼会议室"),
            ("sections", "finding", "该装置采用先进的技术方案"),
            ("claims", "addition", "木板通过铰链装配到衣柜背面"),
        ):
            with self.subTest(field=field, key=key, value=value):
                draft = self.draft(record)
                draft[field][1][key] = value
                result = wf.check_reading(record, draft)
                self.assertFalse(result["text_complete"])
                if field == "sections":
                    self.assertEqual(result["missing_sections"], [draft["sections"][1]["id"]])
                else:
                    self.assertEqual(result["missing_claims"], [2])
        draft = self.draft(record)
        draft["sections"][0]["finding"] = "本装置采用先进的技术方案"
        self.assertEqual(wf.check_reading(record, draft)["missing_sections"], [draft["sections"][0]["id"]])
        draft = self.draft(record)
        draft["claims"][0]["features"] = "阀体内部开孔"
        self.assertTrue(wf.check_reading(record, draft)["text_complete"])
        draft["claims"][0]["features"] = "箱柜背部带木质铰链"
        self.assertEqual(wf.check_reading(record, draft)["missing_claims"], [1])

    def test_bare_claim_subjects_and_standard_range_wording(self):
        claims = [
            "1.过滤组件，所述过滤组件包括：滤芯和承载框。",
            *(f"{n}.一种虚构过滤方法，将液体从入口导入。" for n in range(2, 19)),
            "19.过滤设备，包括：导管及过滤组件。",
            "20.根据权利要求1-4任一权利要求所述的过滤组件，其中承载框设有滑槽。",
        ]
        source = "\r\n".join(claims)
        plan = wf.reading_plan(self.record(claims=source))
        self.assertEqual(plan["issues"], [])
        self.assertEqual([item["number"] for item in plan["claims"]], list(range(1, 21)))
        for number in (1, 19):
            self.assertEqual(plan["claims"][number - 1]["kind"], "independent")
        self.assertEqual(plan["claims"][-1]["kind"], "dependent")
        self.assertEqual(plan["claims"][-1]["parents"], [1, 2, 3, 4])
        self.assertEqual("".join(source[item["start"]:item["end"]] for item in plan["claims"]), source)

    def test_cross_category_references_and_source_typos_remain_pending(self):
        original = self.record()
        record = self.record(claims=(
            original["claims"] + "\r\n"
            "3.流体处理方法，所述方法能够应用于前述权利要求1至2任一项所述的导流阀。\r\n"
            "4.一种执行权利要求3所述流体处理方法的设备，具有处理腔。\r\n"
            "5.根据权利1所述的导流阀，其阀体设有盖板。\r\n"
            "6.根据权利要求2述的导流阀，其滤片设有把手。\r\n"
            "7.过滤设备，包括：导管及过滤组件。"
        ))
        plan = wf.reading_plan(record)
        self.assertEqual([item["kind"] for item in plan["claims"]],
                         ["independent", "dependent", "independent", "independent",
                          "unknown", "unknown", "independent"])
        for number in (3, 4):
            self.assertNotIn("parents", plan["claims"][number - 1])
            self.assertTrue(any(f"权利要求 {number} " in issue and "关联被引项" in issue for issue in plan["issues"]))
        for number in (5, 6):
            self.assertNotIn("parents", plan["claims"][number - 1])
            self.assertTrue(any(f"权利要求 {number} " in issue for issue in plan["issues"]))
        draft = self.draft(record)
        draft["claims"].append({
            "number": 3, "kind": "independent", "subject": "流体处理方法",
            "features": "应用对象涉及导流阀", "relation": "处理方法用于导流阀",
            "quote": "能够应用于前述权利要求1至2任一项所述的导流阀",
        })
        result = wf.check_reading(record, draft)
        self.assertEqual(result["missing_claims"], [3, 4, 5, 6, 7])
        self.assertEqual(result["next_entry"]["number"], 3)
        self.assertEqual(result["missing_sections"], [])


    def independent_reference_draft(self, claim_text):
        record = self.record(claims=self.record()["claims"] + f"\r\n3.{claim_text}，其处理腔内装有可拆滤筒。")
        draft = self.draft(record)
        draft["claims"].append({
            "number": 3, "kind": "independent", "subject": "流体处理设备",
            "features": "采用处理腔和可拆换滤筒", "relation": "可拆换滤筒安装在处理腔内",
            "quote": "其处理腔内装有可拆滤筒", "references": [1, 2],
        })
        return record, draft

    def test_independent_reference_draft_checks_numbers_and_keeps_review_notice(self):
        for text in (
            "一种执行权利要求1-2中任一项所述处理流程的流体处理设备",
            "一种连接权利要求1所述导流阀并配合权利要求2所述滤片的流体处理设备",
            "一种连接权利要求1或权利要求2所述导流阀的流体处理设备",
        ):
            with self.subTest(text=text):
                record, draft = self.independent_reference_draft(text)
                entry = wf.reading_plan(record)["claims"][2]
                self.assertEqual(entry["kind"], "independent")
                self.assertTrue(entry["reference_pending"])
                self.assertTrue(entry["reference_verifiable"])
                self.assertNotIn("parents", entry)
                self.assertNotIn("references", entry)
                self.assertTrue(any("关联被引项" in issue for issue in wf.reading_plan(record)["issues"]))
                result = wf.check_reading(record, draft)
                self.assertTrue(result["text_complete"], result)
                self.assertEqual(result["missing_claims"], [])
                self.assertEqual(result["issues"], [])

        record, draft = self.independent_reference_draft("一种连接权利要求1所述导流阀的流体处理设备")
        draft["claims"][2]["references"] = [1]
        self.assertTrue(wf.check_reading(record, draft)["text_complete"])

    def test_independent_reference_expands_the_entire_number_range(self):
        original, draft = self.independent_reference_draft("一种流体处理设备")
        claims = (
            original["claims"].rsplit("\r\n", 1)[0] + "\r\n"
            "3.一种清洁方法，将清水接入回路。\r\n"
            "4.一种定位方法，以支架定位滤筒。\r\n"
            "5.一种夹持机构，设有两片夹板。\r\n"
            "6.一种执行权利要求2-5中任一项所述流程的流体处理设备，其处理腔内装有可拆滤筒。"
        )
        record = self.record(claims=claims)
        draft["record_sha256"] = record["record_sha256"]
        draft["claims"][2].update(number=6, references=[2, 3, 4, 5])
        self.assertEqual(wf.check_reading(record, draft)["missing_claims"], [3, 4, 5])
        draft["claims"][2]["references"] = [2, 5]
        self.assertEqual(wf.check_reading(record, draft)["missing_claims"], [3, 4, 5, 6])

    def test_independent_reference_draft_rejects_omissions_extras_and_invented_relations(self):
        record, draft = self.independent_reference_draft("一种执行权利要求1至2中任一项所述流程的流体处理设备")
        bare = deepcopy(draft)
        del bare["claims"][2]["references"]
        result = wf.check_reading(record, bare)
        self.assertFalse(result["text_complete"])
        self.assertEqual(result["missing_claims"], [3])
        self.assertEqual(result["next_entry"]["number"], 3)
        for edits in (
            {"references": [1]}, {"references": [1, 3]}, {"references": [1, 2, 4]},
            {"references": [1, 2, 2]}, {"references": [True, 2]}, {"references": "1,2"},
            {"reference_pending": False}, {"relation": "涉及权利要求1至2的关联引用"},
            {"relation": "条形码与订单编号绑定"}, {"quote": "导孔接通进水腔"},
        ):
            with self.subTest(edits=edits):
                altered = deepcopy(draft)
                altered["claims"][2].update(edits)
                result = wf.check_reading(record, altered)
                self.assertFalse(result["text_complete"])
                self.assertEqual(result["missing_claims"], [3])
        altered = deepcopy(draft)
        altered["claims"][0]["references"] = [2]
        self.assertEqual(wf.check_reading(record, altered)["missing_claims"], [1])

    def test_independent_reference_draft_leaves_malformed_and_out_of_scope_source_pending(self):
        for text in (
            "一种连接权利1所述导流阀与权利要求2所述滤片的流体处理设备",
            "一种连接权利要求1所述导流阀与权利要求2述滤片的流体处理设备",
            "一种连接权利要求1所述导流阀或2所述滤片的流体处理设备",
            "一种连接权利要求1所述导流阀以及某项权利要求所述滤片的流体处理设备",
            "一种执行权利要求1至3任一项所述流程的流体处理设备",
            "一种执行权利要求1或9所述流程的流体处理设备",
            "一种执行权利要求1到2之后若干项所述流程的流体处理设备",
        ):
            with self.subTest(text=text):
                record, draft = self.independent_reference_draft(text)
                self.assertFalse(wf.reading_plan(record)["claims"][2]["reference_verifiable"])
                result = wf.check_reading(record, draft)
                self.assertFalse(result["text_complete"])
                self.assertEqual(result["missing_claims"], [3])
                self.assertTrue(any("关联被引项" in issue for issue in result["issues"]))


    def grouped_reference_draft(self, claim_text):
        record = self.record(claims=(
            self.record()["claims"] + "\r\n"
            "3.一种清洁方法，清水经进水管进入冲洗槽。\r\n"
            "4.一种定位机构，弹簧将定位销推入卡槽。\r\n"
            f"5.{claim_text}"
        ))
        draft = self.draft(record)
        draft["claims"].extend([
            {"number": 3, "kind": "independent", "subject": "清洁方法",
             "features": "设置进水管和冲洗槽", "relation": "水经进水管被引入冲洗槽",
             "quote": "清水经进水管进入冲洗槽"},
            {"number": 4, "kind": "independent", "subject": "定位机构",
             "features": "压紧弹簧、定位销和卡槽", "relation": "定位销受弹簧作用插入卡槽",
             "quote": "弹簧将定位销推入卡槽"},
            {"number": 5, "kind": "independent", "subject": "调节装置",
             "features": "带执行指令的控制器", "relation": "控制器执行所引用的调节方法",
             "quote": "其控制器可执行", "references": [1, 2, 3, 4]},
        ])
        return record, draft

    def test_independent_reference_expands_both_groups_before_shared_predicate(self):
        for references in (
            "权利要求1-2中任一项或权利要求3-4中任一项所述",
            "权利要求1至2中任一项 或者 权利要求3至4中任一项所述",
        ):
            with self.subTest(references=references):
                record, draft = self.grouped_reference_draft(f"一种装置，其控制器可执行{references}的调节方法。")
                entry = wf.reading_plan(record)["claims"][4]
                self.assertEqual(entry["kind"], "independent")
                self.assertTrue(entry["reference_verifiable"])
                result = wf.check_reading(record, draft)
                self.assertTrue(result["text_complete"], result)
                for incomplete in ([1, 2], [3, 4], [1, 2, 3, 4, 111]):
                    draft["claims"][4]["references"] = incomplete
                    self.assertEqual(wf.check_reading(record, draft)["missing_claims"], [5])

    def test_grouped_reference_requires_every_group_to_be_clear_and_in_scope(self):
        for references in (
            "权利要求1-2中任一项或权利要求111所述",
            "权利要求1-2中任一项或权利要求3-4中任一项",
            "权利要求1-2中任一项或权利要求3-4之后若干项所述",
            "权利要求1-2中任一项或权利3-4中任一项所述",
        ):
            with self.subTest(references=references):
                record, draft = self.grouped_reference_draft(f"一种装置，其控制器可执行{references}的调节方法。")
                self.assertFalse(wf.reading_plan(record)["claims"][4]["reference_verifiable"])
                result = wf.check_reading(record, draft)
                self.assertFalse(result["text_complete"])
                self.assertEqual(result["missing_claims"], [5])
                self.assertEqual(result["next_entry"]["number"], 5)

    def test_grouped_reference_does_not_expand_dependent_claim_opening(self):
        record, _ = self.grouped_reference_draft(
            "根据权利要求1-2中任一项或权利要求3-4中任一项所述的装置，其控制器可执行调节方法。"
        )
        plan = wf.reading_plan(record)
        entry = plan["claims"][4]
        self.assertEqual(entry["kind"], "unknown")
        self.assertNotIn("parents", entry)
        self.assertTrue(any("权利要求 5" in issue and "从属范围不明确" in issue for issue in plan["issues"]))

    def test_inline_claims_require_separate_evidence_and_preserve_offsets(self):
        claim_one = "1.一种导流阀，包含开有导孔的阀体，导孔直径为2.5毫米，导孔接通进水腔。"
        claim_two = "２．减震装置，包括装在基座内的弹簧，弹簧压紧止挡块。"
        for separator in (" ", "　", "", "\r\n"):
            with self.subTest(separator=separator):
                source = claim_one + separator + claim_two
                record = self.record(claims=source)
                plan = wf.reading_plan(record)
                self.assertEqual(plan["issues"], [])
                self.assertEqual([entry["number"] for entry in plan["claims"]], [1, 2])
                first, second = plan["claims"]
                self.assertEqual(source[first["start"]:first["end"]] + source[second["start"]:second["end"]], source)
                self.assertEqual(source[second["start"]:second["end"]].lstrip(), claim_two)
                draft = self.draft(record)
                draft["claims"].pop()
                result = wf.check_reading(record, draft)
                self.assertFalse(result["text_complete"])
                self.assertEqual(result["missing_claims"], [2])
                self.assertEqual(result["next_entry"]["number"], 2)
                draft["claims"].append({
                    "number": 2, "kind": "independent", "subject": "减震装置",
                    "features": "基座内采用弹簧和止挡块", "relation": "由弹簧抵紧止挡块",
                    "quote": "弹簧压紧止挡块",
                })
                result = wf.check_reading(record, draft)
                self.assertTrue(result["text_complete"], result)

    def test_inline_decimal_and_numbered_steps_do_not_create_claims(self):
        for separator in ("；", "。 "):
            with self.subTest(separator=separator):
                record = self.record(claims=(
                    f"1.一种导流阀，包含开有导孔的阀体，装配顺序为：1.安装阀体{separator}2.连接进水腔。"
                    " 装配后导孔直径为 2.5 毫米，导孔接通进水腔。"
                ))
                draft = self.draft(record)
                draft["claims"].pop()
                self.assertEqual([entry["number"] for entry in wf.reading_plan(record)["claims"]], [1])
                result = wf.check_reading(record, draft)
                self.assertTrue(result["text_complete"], result)

    def test_ambiguous_inline_number_and_missing_number_block_completion(self):
        for continuation, number in ((" 2.阻尼结构配置在基座内。", 2), (" 3.一种定位机构，弹簧压紧定位销。", 3)):
            with self.subTest(continuation=continuation):
                record = self.record(claims="1.一种导流阀，阀体的导孔接通进水腔。" + continuation)
                draft = self.draft(record)
                draft["claims"].pop()
                result = wf.check_reading(record, draft)
                self.assertFalse(result["text_complete"])
                self.assertEqual(result["missing_claims"], [number])
                self.assertEqual(result["next_entry"]["number"], number)
                self.assertTrue(any("编号" in issue for issue in result["issues"]), result)

    def test_numbered_claims_with_digit_initial_subjects_keep_the_original_ranges(self):
        first = "1.一种导流阀，阀体的导孔接通进水腔。"
        for gap in ("", " ", "\r\n"):
            for marker, subject in (("2、", "3D打印装置"), ("２．", "５轴成形设备"),
                                    ("2.", "3D打印装置"), ("2：", "360度旋转机构")):
                with self.subTest(gap=gap, marker=marker, subject=subject):
                    second = f"{marker}{subject}，包括激光器和工作台。"
                    record = self.record(claims=first + gap + second)
                    plan = wf.reading_plan(record)
                    self.assertEqual(plan["issues"], [])
                    self.assertEqual([entry["number"] for entry in plan["claims"]], [1, 2])
                    last = plan["claims"][1]
                    self.assertEqual(last["kind"], "independent")
                    self.assertEqual(record["claims"][last["start"]:last["end"]].lstrip(), second)
                    draft = self.draft(record)
                    draft["claims"].pop()
                    self.assertEqual(wf.check_reading(record, draft)["missing_claims"], [2])
                    draft["claims"].append({
                        "number": 2, "kind": "independent", "subject": subject,
                        "features": "工作台配备激光器", "relation": "激光器与工作台配合",
                        "quote": "包括激光器和工作台",
                    })
                    self.assertTrue(wf.check_reading(record, draft)["text_complete"])

    def test_unclear_digit_initial_claims_after_complete_claim_require_review(self):
        first = "1.一种导流阀，阀体的导孔接通进水腔。"
        for second in ("2.3D模块沿侧边排布。", "2、5轴平台沿侧边排布。", "３．360度支架沿侧边排布。", "2.5"):
            for gap in (" ", "\r\n"):
                with self.subTest(gap=gap, second=second):
                    record = self.record(claims=first + gap + second)
                    draft = self.draft(record)
                    draft["claims"].pop()
                    result = wf.check_reading(record, draft)
                    self.assertFalse(result["text_complete"])
                    self.assertEqual(result["next_entry"]["number"], int(second[0]))
                    self.assertTrue(result["issues"])

    def test_bare_digit_initial_claims_can_follow_an_unterminated_claim(self):
        for sep in (" ", "；", "\n"):
            with self.subTest(sep=sep):
                record = self.record(claims=(
                    "1.一种导流阀，阀体的导孔接通进水腔"
                    f"{sep}2、3D打印装置，包括激光器和工作台。"
                    "3.根据权利要求2所述的装置，其工作台设有滑轨。"
                ))
                plan = wf.reading_plan(record)
                self.assertEqual(plan["issues"], [])
                self.assertEqual([entry["number"] for entry in plan["claims"]], [1, 2, 3])
                self.assertEqual(plan["claims"][2]["parents"], [2])

    def test_decimal_measurements_remain_in_the_claim_even_if_the_line_wraps(self):
        for decimal in (" 2.5毫米", "\r\n2.5 毫米", "\r\n２．５mm"):
            with self.subTest(decimal=decimal):
                record = self.record(claims=(
                    f"1.一种导流阀，阀体内径为{decimal}，阀体的导孔接通进水腔。"
                    f"采用直径为{decimal}的定位结构，包括压环和支架。"
                ))
                plan = wf.reading_plan(record)
                self.assertEqual(plan["issues"], [])
                self.assertEqual([entry["number"] for entry in plan["claims"]], [1])
                draft = self.draft(record)
                draft["claims"].pop()
                self.assertTrue(wf.check_reading(record, draft)["text_complete"])

    def test_claim_layout_variants_preserve_each_original_range(self):
        subjects = (
            ("3D打印装置，包括激光器和工作台。", "independent"),
            ("１２路采集系统，具有记录器和传感器。", "independent"),
            ("一种过滤组件，包含滤芯和密封圈。", "independent"),
            ("根据权利要求1所述的导流阀，其阀体设有排气孔。", "dependent"),
        )
        first = "权利要求书\r\n１\u2009一种导流阀，导孔接通进水腔。"
        third = "３）一种定位机构，其定位销抵靠基座。"
        for gap in (" ", "\t", "\r\n", "\u3000", "\u00a0", "\u202f", "\u2009", "\u2002", "\u2028", "\u2029"):
            for marker in ("2 ", "２\u00a0", "2. ", "２．", "2、", "２：", "2）", "（2）", "（\u20092 ）", "２\u2028"):
                for title, kind in subjects:
                    with self.subTest(gap=gap, marker=marker, title=title):
                        second = marker + title
                        source = first + gap + second + gap + third
                        record = self.record(claims=source)
                        plan = wf.reading_plan(record)
                        self.assertEqual(plan["issues"], [])
                        self.assertEqual([entry["number"] for entry in plan["claims"]], [1, 2, 3])
                        self.assertEqual(plan["claims"][1]["kind"], kind)
                        slices = [source[entry["start"]:entry["end"]] for entry in plan["claims"]]
                        self.assertEqual("".join(slices), source)
                        self.assertEqual(slices[1].strip(), second)
                        if kind == "dependent":
                            self.assertEqual(plan["claims"][1]["parents"], [1])
                        draft = self.draft(record)
                        draft["claims"].pop()
                        self.assertEqual(wf.check_reading(record, draft)["missing_claims"], [2, 3])

    def test_claim_layout_does_not_split_a_spaced_parent_list_or_subject(self):
        for gap in (" ", "\u202f", "\r\n", "\u2028"):
            with self.subTest(gap=gap):
                record = self.record(claims=(
                    "1.一种导流阀，导孔接通进水腔。2 5 轴成形设备，具有转台和刀架。"
                    f"3.根据权利要求1，{gap}2 所述的导流设备，具有装在阀体上的挡板。"
                ))
                plan = wf.reading_plan(record)
                self.assertEqual(plan["issues"], [])
                self.assertEqual([entry["number"] for entry in plan["claims"]], [1, 2, 3])
                self.assertEqual(plan["claims"][2]["parents"], [1, 2])

    def test_unknown_layout_after_a_claim_cannot_pass_on_prior_evidence(self):
        first = "１\u00a0一种导流阀，导孔接通进水腔。"
        for gap in (" ", "\u00a0", "\r\n", "\u2028"):
            for fragment in ("２ 3D模组", "2\u2009弹性构件沿周向布置。", "２．5", "2", "３ 无法归属的片段"):
                with self.subTest(gap=gap, fragment=fragment):
                    record = self.record(claims=first + gap + fragment)
                    draft = self.draft(record)
                    draft["claims"].pop()
                    result = wf.check_reading(record, draft)
                    self.assertFalse(result["text_complete"])
                    self.assertTrue(result["issues"], result)

    def test_claim_layout_keeps_wrapped_measurements_and_ordinary_steps(self):
        for gap in (" ", "\u00a0", "\u2009", "\r\n", "\u2028"):
            for decimal, markers in (("２．５mm", ("1.", "2.")), ("2.5 毫米", ("（1）", "（2）")),
                                     ("２\u00a0毫米", ("１\u00a0", "２\u2009"))):
                with self.subTest(gap=gap, decimal=decimal, markers=markers):
                    record = self.record(claims=(
                        f"1.一种导流阀，阀体内径为{gap}{decimal}，装配顺序为：{gap}"
                        f"{markers[0]}安装阀体；{gap}{markers[1]}接通进水腔。"
                        "导孔接通进水腔。"
                    ))
                    plan = wf.reading_plan(record)
                    self.assertEqual(plan["issues"], [])
                    self.assertEqual([entry["number"] for entry in plan["claims"]], [1])
                    draft = self.draft(record)
                    draft["claims"].pop()
                    self.assertTrue(wf.check_reading(record, draft)["text_complete"])

    def test_dependent_claim_requires_all_parents_in_comma_separated_choices(self):
        for citations in ("1，2中任选一项", "１、２中任选其一", "第1项、第2项中的任意一项",
                          "1或第2项中任取一项", "1，权利要求2中的任一项"):
            with self.subTest(citations=citations):
                record = self.record(claims=self.record()["claims"] + (
                    f"\r\n3.根据权利要求{citations}所述的导流阀，其进水腔底部装有可拆卸的滤网。"
                ))
                draft = self.draft(record)
                draft["claims"].append({
                    "number": 3, "kind": "dependent", "parents": [1],
                    "addition": "在进水腔底部加入可拆换滤网", "quote": "进水腔底部装有可拆卸的滤网",
                })
                plan = wf.reading_plan(record)
                self.assertEqual(plan["issues"], [])
                self.assertEqual(plan["claims"][2]["parents"], [1, 2])
                self.assertEqual(wf.check_reading(record, draft)["missing_claims"], [3])
                draft["claims"][2]["parents"] = [1, 2]
                self.assertTrue(wf.check_reading(record, draft)["text_complete"])

    def test_dependent_claim_does_not_accept_first_parent_when_citation_is_incomplete(self):
        for citation in ("1，2中任选一项", "1，3中任选一项所述", "1，2、99中任选一项所述",
                         "1，2等权项所述", "1，权求2所述", "1，2或", "1", "1，",
                         "1中的第2项所述", "1 中 的第2项所述", "1，2所述的"):
            with self.subTest(citation=citation):
                record = self.record(claims=self.record()["claims"] + f"\r\n3.根据权利要求{citation}")
                plan = wf.reading_plan(record)
                self.assertEqual(plan["claims"][2]["kind"], "unknown")
                self.assertNotIn("parents", plan["claims"][2])
                self.assertTrue(any("从属范围不明确" in issue for issue in plan["issues"]))
                self.assertFalse(wf.check_reading(record)["text_complete"])

    def test_additional_incomplete_choice_cannot_pass_with_only_the_opening_parent(self):
        record, draft = self.grouped_reference_draft(
            "根据权利要求1所述的导流阀，其进水腔底部装有可拆卸的滤网，适配权利要求3所述机构或4中任选一项。"
        )
        draft["claims"][4] = {
            "number": 5, "kind": "dependent", "parents": [1], "references": [3],
            "addition": "在进水腔底部加入可拆换滤网", "quote": "进水腔底部装有可拆卸的滤网",
        }
        result = wf.check_reading(record, draft)
        self.assertFalse(result["text_complete"])
        self.assertEqual(result["missing_claims"], [5])

    def test_dependent_claim_checks_all_additional_citation_groups(self):
        opening = "根据权利要求1所述的导流阀，其进水腔底部装有可拆卸的滤网"
        for tail, valid in (
            ("，滤网结合权利要求3或权利要求4所述的方案清洗或固定。", True),
            ("，滤网通过权利要求3所述方法清洗，并由权利要求4所述机构固定。", True),
            ("，滤网由权利要求99所述机构固定。", False),
            ("，滤网结合权利要求3或权利要求99所述方案清洗或固定。", False),
            ("，滤网结合权利要求3或权利要求4述方案清洗或固定。", False),
            ("，滤网通过权利要求3所述方法或4所述方法清洗。", False),
            ("，滤网通过权 利 要 求99所述方法清洗。", False),
        ):
            with self.subTest(tail=tail):
                record, draft = self.grouped_reference_draft(opening + tail)
                draft["claims"][-1] = {
                    "number": 5, "kind": "dependent", "parents": [1],
                    "addition": "在进水腔底部加入可拆换滤网", "quote": "进水腔底部装有可拆卸的滤网",
                }
                entry = wf.reading_plan(record)["claims"][-1]
                self.assertEqual(entry["parents"], [1])
                self.assertFalse(wf.check_reading(record, draft)["text_complete"])
                for references in ([3], [4], [1, 3, 4], [3, 4, 99], [3, 4]):
                    draft["claims"][-1]["references"] = references
                    result = wf.check_reading(record, draft)
                    if valid and references == [3, 4]:
                        self.assertTrue(result["text_complete"], result)
                    else:
                        self.assertFalse(result["text_complete"])
                        self.assertEqual(result["missing_claims"], [5])
                        self.assertEqual(result["next_entry"]["number"], 5)

    def test_reading_checks_publications_from_every_materials_jurisdiction(self):
        record = self.record()
        del record["record_sha256"]
        record["publication"] = "CN999999101A"
        record["record_sha256"] = wf.fingerprint(record)
        draft = self.draft(record)
        others = [f"{office}1234567" for office in sorted(mt.BATCH_COUNTRIES)]
        others.extend(("ＨＫ１２３４５６７", "ＷＯ ２０９９ ／ ９９９９９９", "WO 2099/999999 A1",
                       "ＣＡ－１２３４５６７－Ｃ", "US D123456 S1", "EA\u202f1234567", "GB1234"))
        for publication in others:
            with self.subTest(publication=publication):
                draft["claims"][0]["subject"] = f"{publication}的导流阀"
                result = wf.check_reading(record, draft)
                self.assertEqual(result["missing_claims"], [1])
                self.assertTrue(any("公开号" in issue for issue in result["issues"]), result)
        for publication in ("CN999999101A", "ＣＮ９９９９９９１０１", "CN\u202f999999101", "CN999999101 A"):
            with self.subTest(publication=publication):
                draft["claims"][0]["subject"] = f"{publication}的导流阀"
                self.assertTrue(wf.check_reading(record, draft)["text_complete"])

    def test_reading_fields_reject_unrelated_subject_and_other_publications(self):
        record = self.record()
        del record["record_sha256"]
        record["publication"] = "CN199999900A"
        record["record_sha256"] = wf.fingerprint(record)
        draft = self.draft(record)
        draft["claims"][0]["subject"] = "ＣＮ １９９９９９９００ Ａ 的导流阀"
        result = wf.check_reading(record, draft)
        self.assertTrue(result["text_complete"], result)
        for field, key, index, value, missing in (
            ("claims", "subject", 0, "木质家具的铰链", [1]),
            ("claims", "subject", 0, "CN199999901A的导流阀", [1]),
            ("claims", "subject", 0, "CN199999901 的导流阀", [1]),
            ("claims", "subject", 0, "ＣＮ－１９９９９９９０１－Ａ 的导流阀", [1]),
            ("claims", "subject", 0, "WO 2099/999999 A1的导流阀", [1]),
            ("claims", "features", 0, "CN199999901A的阀体和进水腔", [1]),
            ("claims", "relation", 0, "CN199999901A的阀体的孔与进水腔连通", [1]),
            ("claims", "addition", 1, "CN199999901A在导孔里加装可拆换滤片", [2]),
            ("sections", "finding", 0, "CN199999901A适用于小型供水系统", ["S1"]),
        ):
            with self.subTest(key=key, value=value):
                altered = deepcopy(draft)
                altered[field][index][key] = value
                result = wf.check_reading(record, altered)
                self.assertFalse(result["text_complete"])
                self.assertEqual(result[f"missing_{field}"], missing)



class CardWorkflowTests(unittest.TestCase):
    passage = "柔性膜片推动节流滑块，旁通孔随位移逐步关闭。"
    observation = "在入口压力0.5MPa的工况下，实测出口压降从80kPa降至42kPa。"

    def record(self, **updates):
        record = {
            "publication": "HK99000101A", "title": "多段折叠式清洁滚筒机构",
            "kind": "technical", "task_id": "p-hk99000101a", "run_id": "card-run", "generation": 1,
            "claims": "1. 一种闭环阀，包括阀体和柔性膜片，膜片连接节流滑块。\r\n"
                      "3. 根据权利要求1所述的闭环阀，旁通孔连通流道。",
            "description": f"专利说明书\r\n技术领域\r\n{self.passage}\r\n"
                           f"背景技术\r\n入口压力升高会使旁通孔泄漏。\r\n"
                           f"具体实施方式\r\n涡旋座内开设导流槽。\r\n"
                           f"实施例二\r\n{self.passage}\r\n{self.observation}\r\n",
        }
        record.update(updates)
        record["record_sha256"] = wf.fingerprint(record)
        return record

    def entry_quote(self, text, value, start=0):
        start = text.index(value, start)
        return {"quote": value, "quote_span": [start, start + len(value)]}

    def depth_note(self, source, bounds, summary):
        start, end = bounds
        quote = next(
            line for line in reversed(source[start:end].splitlines())
            if len(line) >= 8
        )
        return {"summary": summary, **self.entry_quote(source, quote, start)}

    def card(self, record, plan):
        claims = record["claims"].removeprefix("\ufeff")
        description = record["description"].removeprefix("\ufeff")
        section_notes = [
            {"section_id": row["id"], **self.depth_note(description, [row["start"], row["end"]],
                                                       "膜片联动节流滑块调节旁通孔流量")}
            for row in plan["sections"] if row["substantial"]
        ]
        claim_notes = []
        for entry in plan["claims"]:
            start, end = entry["span"]
            quote = claims[start:end].strip()
            note = {"entry_index": entry["entry_index"], "kind": entry["kind"],
                    **self.entry_quote(claims, quote, start)}
            if entry["kind"] == "independent":
                note.update(subject="闭环阀", features="阀体与柔性膜片", relation="柔性膜片驱动节流滑块")
            elif entry["kind"] == "dependent":
                note.update(parents=entry["parents"], addition="旁通孔连通阀体内流道", is_key=True)
            else:
                note["note"] = ("原位仅留项号，未见权项正文" if entry.get("empty_stub")
                                else "原句保留闭环阀的连接描述，引用方向待核")
            claim_notes.append(note)
        section = section_notes[-1]
        identity_notes = [
            {"fact_id": fact["fact_id"], "relation": {"filing_date_mismatch": "date_conflict",
             "divisional_notice": "divisional_notice"}.get(fact["conflict_type"], "unknown"), "table_pub": fact["table_pub"],
             "embedded_pub": fact["embedded_publication"], "date_note": "申请日依表内字段与内嵌页并列记载"}
            for fact in plan["identity_facts"]
        ]
        return {
            "format": "card", "card_rules_version": 1,
            **{key: record[key] for key in ("task_id", "run_id", "generation", "record_sha256")},
            "section_notes": section_notes, "claim_notes": claim_notes,
            "facts": [{"fact_id": "F01", "category": "机理", "loc": section["section_id"],
                       "statement": "膜片联动节流滑块以关闭旁通孔", "quote": section["quote"],
                       "quote_span": section["quote_span"]}],
            "problem": "旁通孔在入口压力升高时泄漏", "core_route": "柔性膜片感受入口压力并阻断旁通",
            "mechanism": "柔性膜片推动节流滑块关闭旁通孔", "conditions_and_params": "入口压力改变位移",
            "embodiments_and_tail": self.depth_note(description, plan["tail_span"], "末段归纳旁通孔的流量调节"),
            "claimed_effects": [{"effect": "已核说明书和权利要求，未见效果试验", "evidence_level": "none_disclosed",
                                 "evidence_quote": "", "evidence_span": None}],
            "identity_notes": identity_notes,
            "anomaly_responses": [{"defect_id": defect["id"], "code": defect["code"], "detail": defect["detail"],
                                   "impact": "末尾权项缺少正文，无法判断该项结构" if defect["code"] == "claims_truncated"
                                   else "权项的从属范围或身份归属需逐条复核",
                                   "limited_scope": "末尾权项正文残缺，仅据已提供的权项归纳"
                                   if defect["code"] == "claims_truncated" else "登记原文字段，保留编号与来源疑点"}
                                  for defect in plan["all_defects"]],
            "conclusion_scope": {"confirmed": "柔性膜片和节流滑块共同调整旁通孔",
                                 "limited_or_unconfirmed": "末尾权项缺少正文，仅据已提供文字判断"
                                 if any(entry.get("empty_stub") for entry in plan["claims"]) else "未核附图"},
        }

    def identity(self, *, embedded: str | None = "CN99000101A"):
        return {"fact_id": "ID01", "table_pub": "HK99000101A", "embedded_publication": embedded,
                "application_number": None, "filing_date_table": "2026-04-28", "filing_date_embedded": "2025-12-30",
                "parent_application": None, "parent_filing_date": None, "span": [0, 28],
                "conflict_type": "embedded_pub_mismatch" if embedded else "filing_date_mismatch",
                "detail": "申请日须依各自的著录来源核对"}

    def test_write_new_optional_fsync_and_directory_errors(self):
        import errno
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            path = directory / "fixture.txt"
            with patch.object(wf.os, "fsync") as sync:
                wf.write_new(path, b"first", sync=False)
                sync.assert_not_called()
                wf.write_new(path.with_name("default.txt"), b"default")
                sync.assert_called_once()
                with self.assertRaises(FileExistsError):
                    wf.write_new(path, b"second", sync=False)
            self.assertEqual(path.read_bytes(), b"first")
            if os.name == "posix":
                with patch.object(wf.os, "fsync", side_effect=OSError(errno.EOPNOTSUPP, "unsupported")):
                    wf.sync_directory(directory)
                with patch.object(wf.os, "fsync", side_effect=OSError(errno.EIO, "I/O")):
                    with self.assertRaises(OSError) as caught:
                        wf.sync_directory(directory)
                    self.assertEqual(caught.exception.errno, errno.EIO)

    def test_plan_keeps_duplicate_missing_cycle_and_pending_instances(self):
        record = self.record(claims=(
            "\ufeff1. 一种闭环阀，包括阀体。\r\n"
            "1. 一种导向阀，包括浮动阀芯及阀座。\r\n"
            "3. 根据权利要求4所述的闭环阀，具有旁通孔。\r\n"
            "4. 根据权利要求3所述的闭环阀，具有旁通座。\r\n"
            "5. 一种调节装置，包括权利要求9所述的闭环阀。\r\n"
            "一种低噪阀，包括浮动套。\r\n"
            "7. 无法识别的阀体图示片段。"
        ))
        plan = wf.card_reading_plan(record)
        claims = plan["claims"]
        self.assertEqual([entry["entry_index"] for entry in claims], list(range(7)))
        self.assertEqual([entry["number"] for entry in claims], [1, 1, 3, 4, 5, None, 7])
        self.assertEqual([entry["raw_number"] for entry in claims[:2]], ["1", "1"])
        self.assertEqual([entry["reference_pending"] for entry in claims[2:5]], [True, True, True])
        self.assertIn("循环", claims[2]["pending_reason"])
        self.assertIn("循环", claims[3]["pending_reason"])
        self.assertEqual(claims[-1]["kind"], "unknown")
        codes = [row["code"] for row in plan["all_defects"]]
        self.assertEqual(codes.count("claim_duplicate_number"), 2)
        self.assertEqual(codes.count("claim_reference_pending"), 3)
        self.assertEqual(len({row["id"] for row in plan["all_defects"]}), len(codes))
        draft = self.card(record, plan)
        self.assertTrue(wf.check_card(record, draft, plan=plan)["valid"])
        draft["anomaly_responses"] = draft["anomaly_responses"][:1]
        self.assertFalse(wf.check_card(record, draft, plan=plan)["valid"])

    def test_natural_sections_span_and_200_character_body(self):
        record = self.record(description="\ufeff" + self.record()["description"])
        plan = wf.card_reading_plan(record)
        self.assertEqual([section["id"] for section in plan["sections"]],
                         ["S_PREAMBLE#1", "S_FIELD#1", "S_BG#1", "S_IMPL#1", "S_IMPL#2"])
        source = record["description"][1:]
        self.assertEqual("".join(source[entry["start"]:entry["end"]] for entry in plan["sections"]), source)
        self.assertIn("\r\n", source)
        quote = self.entry_quote(source, self.passage, plan["tail_span"][0])
        draft = self.card(record, plan)
        draft["embodiments_and_tail"].update(quote)
        self.assertTrue(wf.check_card(record, draft)["valid"])
        draft["embodiments_and_tail"].update(self.entry_quote(source, self.passage))
        self.assertFalse(wf.check_card(record, draft)["valid"])

        body = (self.passage * 20)[:200]
        short = self.record(description=body)
        short_plan = wf.card_reading_plan(short)
        self.assertEqual(short_plan["tail_span"], [0, 200])
        self.assertEqual([row["id"] for row in short_plan["sections"]], ["S_BODY#1"])
        self.assertTrue(wf.check_card(short, self.card(short, short_plan))["valid"])
        for description in ("", " \r\n ", "技术领域\r\n具体实施方式", "占位符", short["title"]):
            with self.subTest(description=description):
                empty = self.record(description=description, claims="权利要求书")
                empty_plan = wf.card_reading_plan(empty)
                self.assertIsNone(empty_plan["tail_span"])
                self.assertEqual([row["code"] for row in empty_plan["all_defects"]].count("empty_text"), 2)
                self.assertFalse(wf.check_card(empty, None)["valid"])

    def test_card_closed_types_and_previous_anomalies(self):
        record = self.record()
        plan = wf.card_reading_plan(record)
        good = self.card(record, plan)
        for key, value in (("reading_coverage", "complete"), ("generation", True), ("card_rules_version", True)):
            with self.subTest(key=key):
                self.assertFalse(wf.check_card(record, dict(good, **{key: value}))["valid"])
        bad = deepcopy(good)
        bad["claim_notes"][1]["parents"] = [True]
        self.assertFalse(wf.check_card(record, bad)["valid"])
        bad = deepcopy(good)
        bad["claim_notes"][0]["entry_index"] = False
        self.assertFalse(wf.check_card(record, bad)["valid"])
        bad = deepcopy(good)
        bad["section_notes"][0]["quote_span"][0] = True
        self.assertFalse(wf.check_card(record, bad)["valid"])
        previous = deepcopy(good)
        previous["anomaly_responses"].append({"defect_id": "R01", "code": "reader_found", "detail": "出口示意图需核",
                                              "impact": "出口位置仍待核", "limited_scope": "限文字结构描述"})
        self.assertFalse(wf.check_card(record, good, previous_draft=previous)["valid"])

    def test_identity_only_allows_exact_structured_fact(self):
        for embedded in (None, "CN99000101A"):
            with self.subTest(embedded=embedded):
                record = self.record(identity_facts=[self.identity(embedded=embedded)])
                draft = self.card(record, wf.card_reading_plan(record))
                self.assertTrue(wf.check_card(record, draft)["valid"])
                self.assertEqual(draft["identity_notes"][0]["embedded_pub"], embedded)
                bad = deepcopy(draft)
                bad["identity_notes"][0]["date_note"] += "，参考ＣＮ９９０００１０２Ａ"
                self.assertFalse(wf.check_card(record, bad)["valid"])
                bad = deepcopy(draft)
                bad["identity_notes"][0]["embedded_pub"] = "CN99000102A"
                self.assertFalse(wf.check_card(record, bad)["valid"])
                bad = deepcopy(draft)
                bad["identity_notes"][0]["table_pub"] = "CN99000101A"
                self.assertFalse(wf.check_card(record, bad)["valid"])

    def test_embedded_publication_requires_family_evidence_for_family_claim(self):
        identity = self.identity()
        record = self.record(identity_facts=[identity])
        draft = self.card(record, wf.card_reading_plan(record))
        self.assertEqual(draft["identity_notes"][0]["relation"], "unknown")
        self.assertTrue(wf.check_card(record, draft)["valid"])
        draft["identity_notes"][0]["relation"] = "same_family_embedded_cn"
        self.assertFalse(wf.check_card(record, draft)["valid"])
        confirmed = self.record(identity_facts=[identity], biblio={"family": "CN99000101A"})
        draft.update(record_sha256=confirmed["record_sha256"])
        self.assertTrue(wf.check_card(confirmed, draft)["valid"])

    def test_long_single_sentence_requires_a_real_late_excerpt(self):
        paragraph = ("柔性膜片调节节流滑块，入口压力保持稳定，" * 200)[:2655] + "。"
        for heading in ("", "具体实施方式\n"):
            with self.subTest(heading=heading):
                record = self.record(description=heading + paragraph)
                plan = wf.card_reading_plan(record)
                self.assertGreaterEqual(plan["tail_span"][0], len(heading) + len(paragraph) // 2)
                self.assertLess(plan["tail_span"][0], len(record["description"]) - 8)
                draft = self.card(record, plan)
                self.assertTrue(wf.check_card(record, draft)["valid"])
                draft["embodiments_and_tail"].update(self.entry_quote(record["description"], paragraph[:8]))
                review = wf.check_card(record, draft)
                self.assertEqual(review["reading_coverage"], "incomplete")
                self.assertTrue(any("embodiments_and_tail" in issue for issue in review["issues"]))

    def test_only_an_exact_truncated_final_claim_stub_can_be_read_with_limits(self):
        claims = "1. 一种闭环阀，包括阀体和柔性膜片，膜片连接节流滑块。\r\n2."
        record = self.record(claims=claims)
        plan = wf.card_reading_plan(record)
        self.assertEqual(plan["claims"][-1]["entry_index"], 1)
        self.assertTrue(plan["claims"][-1]["empty_stub"])
        self.assertEqual(plan["claims"][-1]["kind"], "unknown")
        self.assertIn("claims_truncated", {defect["code"] for defect in plan["all_defects"]})
        draft = self.card(record, plan)
        complete = wf.check_card(record, draft)
        self.assertEqual(complete["reading_coverage"], "complete", complete)
        self.assertEqual(complete["conclusion_scope_status"], "limited")
        number_only = deepcopy(draft)
        number_only["claim_notes"][-1].update(self.entry_quote(record["claims"], "2", plan["claims"][-1]["span"][0]))
        self.assertTrue(wf.check_card(record, number_only)["valid"])
        for change in ("moved_span", "unanswered_truncation", "no_conclusion_limit"):
            with self.subTest(change=change):
                bad = deepcopy(draft)
                if change == "moved_span":
                    bad["claim_notes"][-1]["quote_span"] = [0, 2]
                elif change == "unanswered_truncation":
                    bad["anomaly_responses"] = [row for row in bad["anomaly_responses"] if row["code"] != "claims_truncated"]
                else:
                    bad["conclusion_scope"]["limited_or_unconfirmed"] = "未核附图"
                self.assertFalse(wf.check_card(record, bad)["valid"])
        empty = self.record(claims="1.")
        self.assertFalse(wf.check_card(empty, self.card(empty, wf.card_reading_plan(empty)))["valid"])

    def test_revision_needs_a_new_fact_id_after_evidence_moves(self):
        record = self.record()
        plan = wf.card_reading_plan(record)
        previous = self.card(record, plan)
        last = plan["sections"][-1]
        replacements = [
            {"loc": last["id"], **self.entry_quote(record["description"], self.passage, last["start"])},
            {"loc": "S_BG#1", **self.entry_quote(record["description"], "入口压力升高会使旁通孔泄漏。")},
        ]
        for replacement in replacements:
            with self.subTest(replacement=replacement):
                changed = deepcopy(previous)
                changed["facts"][0].update(replacement)
                self.assertTrue(wf.check_card(record, changed)["valid"])
                verdict = wf.check_card(record, changed, previous_draft=previous)
                self.assertTrue(any("使用新的事实 ID" in issue for issue in verdict["issues"]))
                changed["facts"][0]["fact_id"] = "F02"
                self.assertFalse(wf.check_card(record, changed, previous_draft=previous)["valid"])
                changed["retired_fact_ids"] = [
                    {key: previous["facts"][0][key] for key in ("fact_id", "loc", "quote_span")}
                ]
                self.assertTrue(wf.check_card(record, changed, previous_draft=previous)["valid"])

    def test_fact_id_cannot_be_reused_after_retirement_or_on_punctuation_overlap(self):
        text = "阀芯开启旁通孔，膜片推动节流滑块关闭出水口。"
        record = self.record(description=self.record()["description"] + text)
        plan = wf.card_reading_plan(record)
        old = self.card(record, plan)
        fact = old["facts"][0]
        fact.update(statement="阀芯开启旁通孔", **self.entry_quote(record["description"], "阀芯开启旁通孔，"))
        self.assertTrue(wf.check_card(record, old)["valid"])
        moved = deepcopy(old)
        moved["facts"][0].update(statement="膜片推动滑块关闭出水口",
                                 **self.entry_quote(record["description"], "，膜片推动节流滑块关闭出水口"))
        self.assertTrue(wf.check_card(record, moved)["valid"])
        self.assertFalse(wf.check_card(record, moved, previous_draft=old)["valid"])
        moved["facts"][0]["fact_id"] = "F02"
        moved["retired_fact_ids"] = [{key: fact[key] for key in ("fact_id", "loc", "quote_span")}]
        self.assertTrue(wf.check_card(record, moved, previous_draft=old)["valid"])
        for update in ("reuse", "drop", "rewrite"):
            with self.subTest(update=update):
                next_draft = deepcopy(moved)
                if update == "reuse":
                    next_draft["facts"].append(deepcopy(fact))
                elif update == "drop":
                    next_draft.pop("retired_fact_ids")
                else:
                    next_draft["retired_fact_ids"][0]["quote_span"] = moved["facts"][0]["quote_span"]
                self.assertFalse(wf.check_card(record, next_draft, previous_draft=moved)["valid"])

    def test_truncated_claim_cannot_be_explained_by_unrelated_figure_limits(self):
        record = self.record(claims="1. 一种闭环阀，包括阀体和柔性膜片。\r\n2.")
        plan = wf.card_reading_plan(record)
        draft = self.card(record, plan)
        self.assertTrue(wf.check_card(record, draft)["valid"])
        for text in (
            "未见附图", "缺少附图", "未提供附图", "权项齐全但缺少附图", "权项没有残缺，未见附图",
            "权项未被截断", "权项未截断", "权项没有截断", "权项并未截断", "权项未缺失", "权项无残缺", "权项并非截断",
            "权项未截断，但权项少见残缺",
        ):
            for field in ("note", "impact", "limited_scope", "conclusion_scope"):
                with self.subTest(text=text, field=field):
                    modified = deepcopy(draft)
                    if field == "note":
                        modified["claim_notes"][-1]["note"] = text
                    elif field == "conclusion_scope":
                        modified[field]["limited_or_unconfirmed"] = text
                    else:
                        anomaly = next(row for row in modified["anomaly_responses"] if row["code"] == "claims_truncated")
                        anomaly[field] = text
                    checked = wf.check_card(record, modified)
                    self.assertFalse(checked["valid"], checked)
                    self.assertEqual(checked["reading_coverage"], "incomplete")
        draft["claim_notes"][-1]["note"] = "权项2仅留项号且未见附图"
        draft["conclusion_scope"]["limited_or_unconfirmed"] = "权项2无正文且未核附图，仅据已提供权项作答"
        self.assertTrue(wf.check_card(record, draft)["valid"])

    def test_report_truncated_claim_requires_authorized_review(self):
        snapshot = self.snapshot()
        task = snapshot["technical_tasks"][0]
        record = self.record(claims=task["record"]["claims"] + "\r\n3.")
        plan = wf.card_reading_plan(record)
        draft = self.card(record, plan)
        draft["facts"][0].update(loc="权利要求1", statement="膜片与回流阀隔离",
                                 **self.entry_quote(record["claims"], "膜片不连接回流阀"))
        check = wf.check_card(record, draft)
        self.assertTrue(check["valid"], check)
        task.update(record=record, record_sha256=record["record_sha256"], draft=draft, card_check=check,
                    plan=plan, draft_sha256=wf.fingerprint(draft))
        risk_id = f"RS-{task['task_id']}-verify_empty_claim_stub"
        risk, = [risk for risk in check["risk_signals"] if risk["code"] == "verify_empty_claim_stub"]
        self.assertEqual(risk["risk_id"], risk_id)
        binding = {"task_id": task["task_id"], "record_sha256": task["record_sha256"], "draft_sha256": task["draft_sha256"],
                   "checked_loc": "权3原位及编号", "outcome": "accepted_with_limit", "limit_note": "仅据已供应的权1和权2"}
        other_risks = [row["id"] for row in plan["all_defects"]]
        other_risks.extend(row["risk_id"] for row in check["risk_signals"] if row["risk_id"] != risk_id)
        entries = [dict(binding, risk_id=key, reviewer_role="self_check") for key in other_risks]
        body = self.report(snapshot, note=self.local_note(self_checks=len(entries)))
        missing = wf.verify_batch_report(snapshot=snapshot, report_bytes=body, dispositions=entries)
        self.assertEqual(missing["exit_code"], 1)
        self.assertTrue(any(risk_id in issue for issue in missing["blocking_issues"]))
        self_check = dict(binding, risk_id=risk_id, reviewer_role="self_check")
        alone = wf.verify_batch_report(snapshot=snapshot, report_bytes=body, dispositions=[*entries, self_check])
        self.assertIn(f"残缺权项须主控回查或独立复核 [{task['task_id']}/{risk_id}]", alone["blocking_issues"])
        independent = dict(self_check, reviewer_role="independent_review")
        reviewed = self.report(snapshot, note=self.local_note(self_checks=len(entries), reviews=1))
        signed = wf.verify_batch_report(snapshot=snapshot, report_bytes=reviewed, dispositions=[*entries, independent])
        self.assertTrue(signed["can_issue"], signed)

    def test_effects_require_observation_separate_from_target_or_negation(self):
        misleading = "在入口压力0.5MPa的条件下，图1标出位置，设定10mm，未做试验。"
        record = self.record(description=self.record()["description"] + misleading)
        draft = self.card(record, wf.card_reading_plan(record))
        for quote, expected in ((self.observation, True), (misleading, False)):
            with self.subTest(quote=quote):
                span = self.entry_quote(record["description"], quote)["quote_span"]
                draft["claimed_effects"] = [{"effect": "出口压降降低", "evidence_level": "test_data",
                                             "evidence_quote": quote, "evidence_span": span}]
                self.assertEqual(wf.check_card(record, draft)["valid"], expected)

    def test_effect_observation_cannot_borrow_numbers_or_drop_target_qualifier(self):
        for sentence, excerpt in (
            ("在负载下未实测，压降为10kPa仅为目标值。", None),
            ("在负载下未测试，压降为10kPa。", None),
            ("在负载下记录到位移，压降为10kPa。", None),
            ("在负载下实测压降为10kPa仅为目标值。", "在负载下实测压降为10kPa"),
            ("在负载下实测压降设定为10kPa。", None),
            ("在负载下，未能实测压降是否达到10kPa。", None),
            ("在负载下，实测压降应低于10kPa。", None),
            ("在负载下，实测压降应为10kPa。", None),
            ("在负载下，实测压降应当满足10kPa。", None),
            ("在负载下，实测压降为10kPa，尚待确认。", None),
        ):
            with self.subTest(sentence=sentence):
                record = self.record(description=self.record()["description"] + sentence)
                draft = self.card(record, wf.card_reading_plan(record))
                self.assertTrue(wf.check_card(record, draft)["valid"])
                quote = excerpt or sentence
                draft["claimed_effects"] = [
                    {"effect": "压降", "evidence_level": "test_data", "evidence_quote": quote,
                     "evidence_span": self.entry_quote(record["description"], quote)["quote_span"]}
                ]
                verdict = wf.check_card(record, draft)
                self.assertFalse(verdict["valid"])
                self.assertTrue(any("claimed_effects" in issue for issue in verdict["issues"]))

    def test_report_observation_cannot_issue_without_authorized_evidence_review(self):
        for level, excerpt in (
            ("test_data", self.observation),
            ("simulation", "有限元仿真输入入口压力0.5MPa，计算输出压降42kPa。"),
        ):
            with self.subTest(level=level):
                snapshot = self.snapshot()
                task = snapshot["technical_tasks"][0]
                original = task["record"]
                if level == "simulation":
                    record = self.record(claims=original["claims"], description=original["description"] + excerpt)
                    task.update(record=record, record_sha256=record["record_sha256"], plan=wf.card_reading_plan(record))
                    task["draft"]["record_sha256"] = record["record_sha256"]
                record = task["record"]
                card = task["draft"]
                card["claimed_effects"] = [
                    {"effect": "出口压降降低", "evidence_level": level, "evidence_quote": excerpt,
                     "evidence_span": self.entry_quote(record["description"], excerpt)["quote_span"]}
                ]
                card_check = wf.check_card(record, card)
                self.assertTrue(card_check["valid"], card_check)
                task.update(card_check=card_check, draft_sha256=wf.fingerprint(card))
                risk, = card_check["risk_signals"]
                self.assertEqual(risk["code"], "verify_evidence_claim")
                report = self.report(snapshot)
                none = wf.verify_batch_report(snapshot=snapshot, report_bytes=report)
                self.assertFalse(none["can_issue"])
                self.assertTrue(any(risk["risk_id"] in issue for issue in none["blocking_issues"]))
                disposition = {"task_id": task["task_id"], "risk_id": risk["risk_id"],
                               "record_sha256": task["record_sha256"], "draft_sha256": task["draft_sha256"],
                               "checked_loc": "说明书 S_IMPL#2", "outcome": "resolved", "limit_note": ""}
                alone = wf.verify_batch_report(snapshot=snapshot, report_bytes=report,
                                               dispositions=[dict(disposition, reviewer_role="self_check")])
                self.assertIn("须主控回查", " ".join(alone["blocking_issues"]))
                review_note = ("本地逐件精读 2 件。\n图件未核，无宿主隔离凭证。\n"
                               "自查 0，主控回查 1，独立复核 0。\nformal_ready: false")
                reviewed = wf.verify_batch_report(snapshot=snapshot, report_bytes=self.report(snapshot, note=review_note),
                                                  dispositions=[dict(disposition, reviewer_role="coordinator_backcheck")])
                self.assertTrue(reviewed["can_issue"], reviewed)

    def test_clone_and_dispositions_use_both_source_and_current_bindings(self):
        first = self.record(task_id="p-hk99000101a", claims="1. 一种节流阀，包括膜片与簧座并连接储液腔。",
                            description="膜片的预紧载荷推动节流滑块沿阀孔滑移，出口的压力脉冲由旁通支路释放。"
                                        "复位弹簧布置在封闭回流腔旁，导流板约束波形以抑制低频振荡。")
        second = self.record(task_id="p-cn99000102a", publication="CN99000102A",
                             claims="1. 一种折纸机械，具有曲面送料爪与定向齿轮组合。",
                             description="纸张沿输料导轨推进，横梁上的定位销在折痕处锁止并旋转角度。"
                                         "机械摆臂牵引拉索后滑动，压边块使层叠纸页整齐收束。")
        cards = {rec["task_id"]: self.card(rec, wf.card_reading_plan(rec)) for rec in (first, second)}
        records = {rec["task_id"]: rec for rec in (first, second)}
        a, b = first["task_id"], second["task_id"]
        cards[b] = deepcopy(cards[a])
        risks = wf.cross_card_clone_risks(records, cards)
        self.assertEqual(len(risks), 1)
        self.assertEqual(risks[0]["code"], "card_clone_suspect")
        self.assertEqual(wf.cross_card_clone_risks(dict.fromkeys(records, first), cards), [])
        self.assertEqual(wf.cross_card_clone_risks(records, {key: {"problem": "折纸"} for key in cards}), [])
        expected = [*risks, {"task_id": a, "risk_id": "RS-extra"}]
        tasks = {task_id: {"record_sha256": record["record_sha256"], "draft_sha256": wf.fingerprint(cards[task_id])}
                 for task_id, record in records.items()}
        dispositions = [
            {"task_id": task_id, "risk_id": risk_id, **tasks[task_id], "reviewer_role": role,
             "checked_loc": "说明书 S_BODY#1", "outcome": "resolved", "limit_note": ""}
            for task_id, risk_id, role in ((a, risks[0]["risk_id"], "self_check"),
                                           (b, risks[0]["risk_id"], "coordinator_backcheck"),
                                           (a, "RS-extra", "independent_review"))
        ]
        def validate(entries):
            return wf.validate_dispositions(entries, tasks_by_id=tasks, records_by_id=records,
                                            drafts_by_id=cards, expected_risks=expected)
        good = validate(dispositions)
        self.assertTrue(good["valid"], good)
        self.assertEqual(good["role_counts"], dict.fromkeys(wf.DISPOSITION_ROLES, 1))
        self.assertFalse(validate(dispositions[:1])["valid"])
        self.assertFalse(validate([*dispositions, dispositions[0]])["valid"])
        bad = [*dispositions[:2], dict(dispositions[2], outcome="unresolved")]
        self.assertEqual(validate(bad)["unresolved_risk_ids"], ["RS-extra"])
        tasks[b]["draft_sha256"] = "f" * 64
        self.assertEqual(validate(dispositions)["expired_risk_ids"], [risks[0]["risk_id"]])

    def snapshot(self, *, identity_header=False):
        first = self.record(
            claims="1. 一种闭环阀，包括阀体和柔性膜片，膜片不连接回流阀。\r\n"
                   "2. 一种备用闭环阀，包括阀芯，只连接旁通孔。",
        )
        second = self.record(publication="CN99000102A", task_id="p-cn99000102a", claims=first["claims"])
        if identity_header:
            description = "(10) CN99000101A\r\n本说明书记载旁通孔的工作过程。\r\n" + first["description"]
            first = self.record(claims=first["claims"], description=description)
            defects, identities = mt.detect_card_record_defects(first)
            first = self.record(claims=first["claims"], description=description, source_defects=defects,
                                identity_facts=identities)
        tasks = []
        for seq, record in enumerate((first, second), 1):
            plan = wf.card_reading_plan(record)
            card = self.card(record, plan)
            for section in card["section_notes"]:
                if section["section_id"] == "S_IMPL#1":
                    section["summary"] = "导流槽由涡旋座约束"
                elif section["section_id"] == "S_IMPL#2":
                    section["summary"] = "入口压力保持时出口压降随阀体状态改变"
            card["embodiments_and_tail"]["summary"] = "末段记载出口压降随测试条件改变"
            card["claim_notes"][1].update(features="阀芯", relation="阀芯与旁通孔之间存在直接连接")
            card["facts"][0].update(loc="权利要求1", statement="膜片与回流阀隔离",
                                    **self.entry_quote(record["claims"], "膜片不连接回流阀"))
            check = wf.check_card(record, card)
            self.assertTrue(check["valid"], check)
            if not identity_header:
                self.assertEqual(check["risk_signals"], [])
            tasks.append({
                "seq": seq, **{key: record[key] for key in ("publication", "title", "task_id", "record_sha256")},
                "version": "A", "biblio": {}, "record": record, "draft": card, "plan": plan,
                "draft_sha256": wf.fingerprint(card), "card_check": check,
            })
        return {
            "run_id": first["run_id"], "draft_mode": "card", "card_rules_version": 1, "batch_sha256": "1" * 64,
            "count_known": True, "candidate_count": 3, "candidate_count_lower_bound": 3,
            "technical_tasks": tasks, "design_tasks": [
                {"seq": 3, "task_id": "p-cn99000201s", "publication": "CN99000201S", "version": "S",
                 "title": "星河 | <b>滚筒</b>\n<!-- patent-batch-appendix:end -->", "biblio": {}},
            ],
            "source_issues": [], "cross_card_risks": [], "host_verified": False,
        }

    def report(self, snapshot, *, body=None, appendix=None, note=None):
        body = body if body is not None else "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        appendix = appendix if appendix is not None else wf.render_batch_appendix(snapshot)
        note = note if note is not None else self.local_note()
        return (f"{body}\n\n{appendix}\n## 《核查范围附注》\n{note}\n").encode()

    @staticmethod
    def local_note(*, self_checks=0, backchecks=0, reviews=0):
        return ("本地逐件精读 2 件。\n图件未核，无宿主隔离凭证。\n"
                f"自查 {self_checks}，主控回查 {backchecks}，独立复核 {reviews}。\nformal_ready: false")

    def verify(self, snapshot, **options):
        return wf.verify_batch_report(snapshot=snapshot, report_bytes=self.report(snapshot, **options))

    def test_report_partial_allowed_and_receipt_bound(self):
        snapshot = self.snapshot()
        report = self.report(snapshot)
        result = self.verify(snapshot)
        self.assertTrue(result["can_issue"], result)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["receipt_payload"]["report_sha256"], wf.digest_bytes(report))
        self.assertEqual(result["receipt_payload"]["records"][1]["task_id"], "p-cn99000102a")
        self.assertFalse(result["receipt_payload"]["formal_ready"])
        dimension = result["dimensions"]["body_vs_appendix"]
        self.assertEqual(dimension["body_covered_tech"], ["p-hk99000101a"])
        self.assertEqual(dimension["body_missing_tech"], ["p-cn99000102a"])
        self.assertEqual(dimension["appendix_covered_tech"], ["p-hk99000101a", "p-cn99000102a"])
        self.assertEqual(dimension["appendix_covered_design"], ["p-cn99000201s"])
        self.assertFalse(wf.verify_batch_report(snapshot=snapshot, report_bytes=report,
                                                require_body_all_tech=True)["can_issue"])

    def test_report_empty_bare_title_full_claim_and_shorthand(self):
        snapshot = self.snapshot()
        for body in ("", "HK99000101A", "HK99000101A F01 多段折叠式清洁滚筒机构",
                     "# HK99000101A F01 柔性膜片改变流路。", "HK99000101A F01 见附录。",
                     "HK99000101A F01 膜片与回流阀隔离。\n---"):
            with self.subTest(body=body):
                result = self.verify(snapshot, body=body)
                self.assertIn("no_substantive_body_coverage", result["blocking_issues"])
        for claim in ("正文全覆盖（含附录）", "2/2"):
            good = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
            self.assertIn("false_body_full_coverage", self.verify(snapshot, body=good + "\n\n" + claim)["blocking_issues"])
        short = self.verify(snapshot, body="CN99000101A/102A F01 膜片与回流阀隔离。")
        dimension = short["dimensions"]["body_vs_appendix"]
        self.assertEqual(dimension["body_covered_tech"], [])
        self.assertTrue(dimension["shorthand_diagnostics"])
        self.assertFalse(short["can_issue"])

    def test_report_boundaries_hidden_numbers_and_escaped_appendix(self):
        snapshot = self.snapshot()
        appendix = wf.render_batch_appendix(snapshot)
        self.assertIn("&#124;", appendix)
        self.assertIn("&lt;b&gt;", appendix)
        self.assertEqual(appendix.count("<!-- patent-batch-appendix:end -->"), 1)
        self.assertIn("&#10;", appendix)
        lines = appendix.splitlines(keepends=True)
        for altered in (lines[-1] + "".join(lines[1:-1]) + lines[0], appendix * 2, "".join(lines[:-1])):
            with self.subTest(altered=altered):
                self.assertEqual(self.verify(snapshot, appendix=altered)["exit_code"], 2)
        good = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        for hidden in ("<!-- CN99000102A -->", "```\nCN99000102A\n```",
                       "[链接](https://example.invalid/CN99000102A)",
                       "[链接](https://example.invalid/(page)/CN99000102A)"):
            self.assertIn("hidden_publication", self.verify(snapshot, body=good + "\n\n" + hidden)["blocking_issues"])
        with self.subTest(open_fence=True):
            self.assertFalse(self.verify(snapshot, body=good + "\n\n```")["can_issue"])

    def test_report_full_coverage_scans_normalized_visible_assertions(self):
        snapshot = self.snapshot()
        good = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        for claim in ("正文全覆盖", "正文**全**覆盖", "正文__全__覆盖", "正文：100%", "正文:100%", "正文覆盖：100%",
                      "正文覆盖率 １００％（１９１／１９１）", "100%覆盖", "＇191/191＇", "200/200"):
            with self.subTest(claim=claim):
                verdict = self.verify(snapshot, body=good + "\n\n" + claim)
                self.assertIn("false_body_full_coverage", verdict["blocking_issues"])
        for qualifier in ("非正文**全**覆盖", "未实现正文全覆盖", "未实现正文覆盖率100%（191/191）",
                          "非正文：100%", "未实现正文覆盖：100%"):
            with self.subTest(qualifier=qualifier):
                verdict = self.verify(snapshot, body=good + "\n\n" + qualifier)
                self.assertTrue(verdict["can_issue"], verdict)

    def test_report_rejects_unsupported_markdown_in_body_and_scope_note(self):
        snapshot = self.snapshot()
        good = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        other = "CN99000102A F01 膜片与回流阀隔离。"
        examples = (
            "<!--注-->", "-->", "<div\nhidden>普通说明</div>", "    - " + other, "\t普通说明",
            f">     - {other}", other + "\n===", other + "\n---",
            other + "\n继续说明阀芯\n===", f"> {other}\n> 继续说明阀芯\n> ---",
        )
        for addition in examples:
            with self.subTest(addition=addition):
                verdict = self.verify(snapshot, body=good + "\n\n" + addition)
                self.assertEqual(verdict["exit_code"], 1, verdict)
                self.assertIn("unsupported_markdown_structure", verdict["blocking_issues"])
                self.assertEqual(verdict["dimensions"]["body_vs_appendix"]["body_covered_tech"], ["p-hk99000101a"])
        for line in ("    主控回查 0。", "主控<!--注-->回查 0。", "<div\n隐藏>主控回查 0。"):
            with self.subTest(line=line):
                note = "本地逐件精读 2 件。\n图件未核，无宿主隔离凭证。\n自查 0，独立复核 0。\nformal_ready: false\n" + line
                result = self.verify(snapshot, note=note)
                self.assertEqual(result["exit_code"], 1)
                self.assertIn("unsupported_markdown_structure", result["blocking_issues"])
        valid = self.verify(snapshot, body=good + "\n\n---\n\n| 指标 |\n| --- |\n| 流量 |")
        self.assertTrue(valid["can_issue"], valid)

    def test_report_rejects_code_inside_lists_and_pipe_prefixed_setext(self):
        snapshot = self.snapshot()
        good = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        other = "CN99000102A F01 膜片与回流阀隔离。"
        for line in ("-     " + other, "*     " + other, "+     " + other, "1.     " + other,
                     "> -     " + other, "| " + other + "\n===", "| " + other + "\n---",
                     "| 指标 |\n| ---\\\\|\n| " + other + " |\n===",
                     "| 指标 |\n> | --- |\n| " + other + " |\n==="):
            with self.subTest(line=line):
                verdict = self.verify(snapshot, body=good + "\n\n" + line)
                self.assertEqual(verdict["exit_code"], 1, verdict)
                self.assertIn("unsupported_markdown_structure", verdict["blocking_issues"])
                self.assertEqual(verdict["dimensions"]["body_vs_appendix"]["body_covered_tech"], ["p-hk99000101a"])
        for table in ("| 指标 |\n| --- |\n| 流量 |", "指标 | 工况\n--- | :---:\n流量 | 恒压",
                      "| 指标 |\n| --- |\n流量", "- | 指标 |\n  | --- |\n  | 流量 |"):
            with self.subTest(table=table):
                verdict = self.verify(snapshot, body=good + "\n\n" + table + "\n===")
                self.assertTrue(verdict["can_issue"], verdict)

    def test_report_rejects_html_entities_and_unicode_format_chars_in_body_and_note(self):
        snapshot = self.snapshot()
        good = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        for separator in ("&#8203;", "&#x200b;", "&zwj;", "&zwnj;", "&nbsp;", "\u200b", "\u200f", "\u2060", "\ufeff"):
            for in_note in (False, True):
                with self.subTest(separator=separator, in_note=in_note):
                    assertion = f"已完成独立{separator}盲核"
                    result = (self.verify(snapshot, note=self.local_note() + "\n" + assertion) if in_note
                              else self.verify(snapshot, body=good + "\n\n" + assertion))
                    self.assertEqual(result["exit_code"], 1, result)
                    self.assertIn("unsupported_markdown_structure", result["blocking_issues"])
                    self.assertIn("false_verification_claim", result["blocking_issues"])
        for entity in ("&#65;", "&#x41;", "&amp;"):
            result = self.verify(snapshot, body=good + "\n\n附记 " + entity)
            self.assertIn("unsupported_markdown_structure", result["blocking_issues"])

    def test_report_scope_note_must_affirm_local_only_status(self):
        snapshot = self.snapshot()
        note = self.local_note().rsplit("\n", 1)[0]
        for body in (None, "HK99000101A F01 膜片与回流阀隔离。\n\nformal_ready: false"):
            result = self.verify(snapshot, body=body, note=note)
            self.assertEqual(result["exit_code"], 1, result)
            self.assertIn("missing_formal_ready_false", result["blocking_issues"])
        result = self.verify(snapshot, note=note + "\n非 formal_ready: false")
        self.assertIn("missing_formal_ready_false", result["blocking_issues"])
        self.assertTrue(self.verify(snapshot, note=note + "\nformal_ready=false")["can_issue"])

    def test_report_audits_visible_headings_without_awarding_coverage(self):
        snapshot = self.snapshot()
        good = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        for heading, issue in (
            ("## HK99000101A 权利要求99", "unknown_claim_reference [p-hk99000101a/权利要求99]"),
            ("> ### CN99000102A F99", "unknown_fact_id [p-cn99000102a/F99]"),
            ("## 正文：100%", "false_body_full_coverage"),
            ("## 已通过宿主正式验收", "false_verification_claim"),
        ):
            with self.subTest(heading=heading):
                result = self.verify(snapshot, body=good + "\n\n" + heading)
                self.assertIn(issue, result["blocking_issues"])
        result = self.verify(snapshot, body=good + "\n\n## CN99000102A 权1 膜片与回流阀隔离。")
        self.assertTrue(result["can_issue"], result)
        self.assertEqual(result["dimensions"]["claims_and_quotes"]["checked_claim_refs"], 1)
        self.assertEqual(result["dimensions"]["body_vs_appendix"]["body_covered_tech"], ["p-hk99000101a"])

    def test_report_checks_every_coordinated_claim_in_headings_and_body(self):
        snapshot = self.snapshot()
        analysis = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        for heading in ("", "## "):
            for citation, invalid in (
                ("权利要求1与99的区别", "权利要求1与99"),
                ("权利要求1与99", "权利要求1与99"),
                ("权1以及99", "权1以及99"),
                ("权1、2与99", "权1、2与99"),
                ("权利要求1与2", ""),
                ("权1与2", ""),
                ("权1以及2", ""),
            ):
                with self.subTest(heading=bool(heading), citation=citation):
                    result = self.verify(snapshot, body=f"{heading}HK99000101A {citation}\n\n{analysis}")
                    self.assertEqual(result["can_issue"], not invalid, result)
                    self.assertEqual(result["exit_code"], int(bool(invalid)), result)
                    if invalid:
                        issue = f"unknown_claim_reference [p-hk99000101a/{invalid}]"
                        self.assertIn(issue, result["blocking_issues"])
                    else:
                        self.assertEqual(result["dimensions"]["claims_and_quotes"]["checked_claim_refs"], 2)

    def test_report_projects_split_words_for_assertions_but_never_accepts_comments(self):
        snapshot = self.snapshot()
        good = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        variants = (
            ("正文全覆<!--注-->盖", "false_body_full_coverage", True),
            ("正文全覆<!--\n跨行注释\n-->盖", "false_body_full_coverage", True),
            ("已通过宿主<!--注-->正式验收", "false_verification_claim", True),
            ("~~正 文全\n覆盖~~", "false_body_full_coverage", False),
            ("已完成独立 盲核", "false_verification_claim", False),
            ("已通过 宿主\n正式验收", "false_verification_claim", False),
            ("100%", "false_body_full_coverage", False),
        )
        for assertion, issue, has_comment in variants:
            with self.subTest(assertion=assertion):
                verdict = self.verify(snapshot, body=good + "\n\n" + assertion)
                self.assertEqual(verdict["exit_code"], 1)
                self.assertIn(issue, verdict["blocking_issues"])
                self.assertEqual("unsupported_markdown_structure" in verdict["blocking_issues"], has_comment)
        result = self.verify(snapshot, body="HK99000101A 权利<!--注-->要求99 膜片与回流阀隔离。")
        self.assertIn("unsupported_markdown_structure", result["blocking_issues"])
        self.assertTrue(any(issue.startswith("unknown_claim_reference") for issue in result["blocking_issues"]))

    def test_report_rejects_machine_verified_claim_in_body_or_note(self):
        snapshot = self.snapshot()
        good = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        note = self.local_note()
        for assertion in ("formal_ready: true", "formal_ready=true", "`host_verified： true`",
                          "_formal_ready_: true", "__formal_ready__: true", "*formal_ready*: true"):
            with self.subTest(assertion=assertion):
                self.assertIn("false_verification_claim", self.verify(
                    snapshot, body=good + "\n\n" + assertion,
                )["blocking_issues"])
                self.assertIn("false_verification_claim", self.verify(
                    snapshot, note=note + "\n" + assertion,
                )["blocking_issues"])
        for qualifier in ("非 formal_ready: true", "formal_ready: false", "未通过 宿主\n正式验收",
                          "非独立 盲核", "未实现 正文全覆盖"):
            with self.subTest(qualifier=qualifier):
                result = self.verify(snapshot, body=good + "\n\n" + qualifier)
                self.assertTrue(result["can_issue"], result)

    def test_report_hidden_and_nested_heading_text_earns_no_credit(self):
        snapshot = self.snapshot()
        good = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        other = "CN99000102A F01 膜片与回流阀隔离。"
        for container in ("> # {}", ">> ## {}", "> - ### {}", "- ## {}", "> {}\n> ---"):
            with self.subTest(container=container):
                verdict = self.verify(snapshot, body=good + "\n\n" + container.format(other))
                self.assertEqual(verdict["dimensions"]["body_vs_appendix"]["body_covered_tech"], ["p-hk99000101a"])
        for container in ("<div hidden>\n{}\n</div>", "<div\n style='display:none'><span>\n{}",
                          "<div><div hidden>\n{}\n</div>"):
            with self.subTest(container=container):
                verdict = self.verify(snapshot, body=good + "\n\n" + container.format(other))
                self.assertIn("unsupported_body_markup", verdict["blocking_issues"])
                self.assertEqual(verdict["dimensions"]["body_vs_appendix"]["body_covered_tech"], ["p-hk99000101a"])
        hidden = self.verify(snapshot, body=good + "\n\n<!--\n> ```\n" + other + "\n-->")
        self.assertIn("hidden_publication", hidden["blocking_issues"])
        self.assertNotIn("unsupported_body_markup", hidden["blocking_issues"])

    def test_report_rejects_preceding_unbound_or_ambiguous_references(self):
        snapshot = self.snapshot()
        good = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        for reference, code in (
            ("权利要求1", "unbound_claim_reference"), ("权2", "unbound_claim_reference"),
            ("“膜片不连接回流阀”", "unbound_quote"),
        ):
            with self.subTest(reference=reference):
                verdict = self.verify(snapshot, body=f"{reference}，{good}")
                self.assertIn(code, verdict["blocking_issues"])
        ambiguous = self.verify(snapshot, body=good + "\n\nHK99000101A、CN99000102A 权1 膜片与回流阀隔离。")
        self.assertIn("ambiguous_claim_reference", ambiguous["blocking_issues"])

    def test_report_host_claims_scan_visible_emphasis_and_negation(self):
        snapshot = self.snapshot()
        good = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        for assertion in ("已通过**宿主正式验收**", "已完成__独立盲核__", "已完成_独立盲核_"):
            with self.subTest(assertion=assertion):
                verdict = self.verify(snapshot, body=good + "\n\n" + assertion)
                self.assertIn("false_verification_claim", verdict["blocking_issues"])
        for statement in ("未通过**宿主正式验收**", "非__独立盲核__"):
            with self.subTest(statement=statement):
                verdict = self.verify(snapshot, body=good + "\n\n" + statement)
                self.assertTrue(verdict["can_issue"], verdict)
        hidden = self.verify(snapshot, body=good + "\n\n<!-- 已完成独立盲核 -->")
        self.assertIn("unsupported_markdown_structure", hidden["blocking_issues"])
        self.assertNotIn("false_verification_claim", hidden["blocking_issues"])

    def test_report_checks_explicit_identity_pairs_against_original_direction(self):
        snapshot = self.snapshot(identity_header=True)
        dispositions = []
        for task in snapshot["technical_tasks"]:
            risks = [risk["risk_id"] for risk in task["card_check"]["risk_signals"]]
            risks.extend(defect["id"] for defect in task["plan"]["all_defects"])
            for risk in risks:
                dispositions.append(
                    {"task_id": task["task_id"], "risk_id": risk, "record_sha256": task["record_sha256"],
                     "draft_sha256": task["draft_sha256"], "reviewer_role": "self_check",
                     "checked_loc": "说明书 S_IMPL#2", "outcome": "resolved", "limit_note": ""}
                )
        note = self.local_note(self_checks=len(dispositions))
        good = "HK99000101A F01 膜片与回流阀隔离以避免支路反向连通。"
        for description, expected in (
            ("表内公开号为 HK99000101A，说明书内嵌公开号为 CN99000101A。", True),
            ("内嵌公开号为 CN99000101A，表内公开号为 HK99000101A。", True),
            ("**表格公开号**为：（HK99000101A），**内嵌号**是＝ CN99000101A。", True),
            ("表内公开号为 CN99000101A，说明书内嵌公开号为 HK99000101A。", False),
            ("表内公开号为：CN99000101A，内嵌公开号为：HK99000101A。", False),
            ("## 表内公开号为CN99000101A，内嵌公开号为HK99000101A", False),
            ("表内公开号为 CN99000102A，说明书内嵌公开号为 CN99000101A。", False),
        ):
            with self.subTest(description=description):
                report = self.report(snapshot, body=good + "\n\n" + description, note=note)
                verified = wf.verify_batch_report(snapshot=snapshot, report_bytes=report, dispositions=dispositions)
                self.assertEqual(verified["can_issue"], expected, verified)
                self.assertEqual("identity_direction_mismatch" in verified["blocking_issues"], not expected)
        for description in ("表内公开号 CN99000101A 或 HK99000101A，内嵌号 HK99000101A。",
                            "表内与正文提到 CN99000101A 和 HK99000101A。", "HK99000101A 的内嵌公开号另见资料。",
                            "表内和内嵌公开号如下。CN99000101A、HK99000101A",
                            "表内与内嵌公开号按顺序列出。\nCN99000101A、HK99000101A",
                            "> 表内和内嵌公开号如下。\n> CN99000101A、HK99000101A"):
            with self.subTest(description=description):
                report = self.report(snapshot, body=good + "\n\n" + description, note=note)
                verified = wf.verify_batch_report(snapshot=snapshot, report_bytes=report, dispositions=dispositions)
                self.assertIn("ambiguous_identity_direction", verified["blocking_issues"])
        report = self.report(snapshot, body=good + "\n\nHK99000101A 的正文身份见附录 ID01。", note=note)
        result = wf.verify_batch_report(snapshot=snapshot, report_bytes=report, dispositions=dispositions)
        self.assertTrue(result["can_issue"], result)
        explicit = "表内和内嵌公开号如下。表内公开号 HK99000101A，内嵌公开号 CN99000101A。"
        result = wf.verify_batch_report(snapshot=snapshot, report_bytes=self.report(snapshot, body=good + "\n\n" + explicit,
                                                                                    note=note),
                                        dispositions=dispositions)
        self.assertTrue(result["can_issue"], result)

    def test_report_actual_claims_and_short_quotes(self):
        snapshot = self.snapshot()
        body = "HK99000101A 权利要求1至2 膜片与回流阀隔离。"
        self.assertEqual(self.verify(snapshot, body=body)["dimensions"]["claims_and_quotes"]["checked_claim_refs"], 2)
        body = "HK99000101A F01 “膜片 不连接回流阀”，膜片与回流阀隔离。"
        expected = self.verify(snapshot, body=body)
        self.assertTrue(expected["can_issue"], expected)
        self.assertEqual(expected["dimensions"]["claims_and_quotes"]["checked_quotes"], 1)
        body = "HK99000101A 权1 “柔性膜片，膜片不连接回流阀”，膜片与回流阀隔离。"
        expected = self.verify(snapshot, body=body)
        self.assertTrue(expected["can_issue"], expected)
        self.assertEqual(expected["dimensions"]["claims_and_quotes"]["checked_quotes"], 1)
        for ref in ("权利要求1至3", "权利要求1或3"):
            result = self.verify(snapshot, body=f"HK99000101A {ref} 膜片与回流阀隔离。")
            self.assertFalse(result["dimensions"]["claims_and_quotes"]["passed"])
        for locator, quote in (("F01", "连接回流阀"), ("权利要求1", "连接回流阀"),
                               ("权利要求1至2", "膜片不连接回流阀只连接旁通孔")):
            result = self.verify(snapshot, body=f"HK99000101A {locator} “{quote}”，膜片与回流阀隔离。")
            self.assertFalse(result["dimensions"]["claims_and_quotes"]["passed"], result)
        task = snapshot["technical_tasks"][0]
        task["record"] = self.record(claims=task["record"]["claims"].replace("\r\n2.", "\r\n3."))
        task["plan"] = wf.card_reading_plan(task["record"])
        self.assertIn("unknown_claim_reference [p-hk99000101a/权利要求1至3]", self.verify(
            snapshot, body="HK99000101A 权利要求1至3 膜片与回流阀隔离。",
        )["blocking_issues"])

    def test_report_identity_row_footnote_and_unmapped_group(self):
        snapshot = self.snapshot()
        task = snapshot["technical_tasks"][0]
        task["plan"]["identity_facts"] = [self.identity()]
        task["draft"]["identity_notes"] = self.card(task["record"], task["plan"])["identity_notes"]
        task["draft_sha256"] = wf.fingerprint(task["draft"])
        appendix = wf.render_batch_appendix(snapshot)
        self.assertTrue(self.verify(snapshot)["can_issue"])
        tampered = appendix.replace("ID01 | HK99000101A | A | CN99000101A",
                                    "ID01 | CN99000101A | A | HK99000101A")
        self.assertNotEqual(tampered, appendix)
        self.assertIn("appendix_mismatch", self.verify(snapshot, appendix=tampered)["blocking_issues"])
        note = ("本地逐件实读 2 件。\n图件未核，无宿主隔离凭证，未通过宿主验收。\n"
                "自查 0，主控回查 0，盲核 0。\nformal_ready: false\n")
        self.assertTrue(self.verify(snapshot, note=note)["can_issue"])
        self.assertIn("false_verification_claim", self.verify(snapshot, note=note + "已完成独立盲核。")["blocking_issues"])
        self.assertIn("false_verification_claim", self.verify(snapshot, note=note + "已独立盲核。")["blocking_issues"])
        snapshot["source_issues"] = [{"path": "source.xlsx", "sheet": "未知", "row": 0,
                                      "code": "invalid_source_row", "detail": "未映射"}]
        result = self.verify(snapshot)
        stats = result["dimensions"]["denominator"]["stats"]
        self.assertEqual(stats["candidate_count"], 3)
        self.assertEqual(stats["source_error_row_count"], 0)
        self.assertEqual(stats["unmapped_group_count"], 1)
        self.assertFalse(result["can_issue"])
        snapshot["sources_verified"] = False
        self.assertEqual(self.verify(snapshot)["exit_code"], 2)


if __name__ == "__main__":
    unittest.main()
