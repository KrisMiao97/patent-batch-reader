from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import ExitStack, contextmanager
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
from build_handoff import build
from workflow_v2 import fingerprint


# Transport lines stay separate from the actual CLI output and input streams.
CLI_BATCH_PROGRAM = r"""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import sys

script = Path(sys.argv[1])
skill_modules = {path.stem for path in script.parent.glob("*.py")}
worker_cwd = os.getcwd()
worker_argv = sys.argv
worker_path = sys.path[:]
worker_bytecode = sys.dont_write_bytecode
transport_in, transport_out = sys.stdin, sys.stdout

for line in transport_in:
    cwd, args = json.loads(line)
    with io.BytesIO() as stdout_bytes, io.BytesIO() as stderr_bytes, \
         io.TextIOWrapper(stdout_bytes, encoding="utf-8") as stdout, \
         io.TextIOWrapper(stderr_bytes, encoding="utf-8") as stderr, \
         io.StringIO() as stdin:
        try:
            os.chdir(cwd)
            sys.argv = [str(script), *args]
            sys.path[:] = [str(script.parent), *worker_path]
            sys.stdin = stdin
            with redirect_stdout(stdout), redirect_stderr(stderr):
                try:
                    runpy.run_path(str(script), run_name="__main__")
                except SystemExit as exit_:
                    status = exit_.code
                    if status is None:
                        status = 0
                    elif not isinstance(status, int):
                        print(status, file=sys.stderr)
                        status = 1
                else:
                    status = 0
            stdout.flush()
            stderr.flush()
            reply = [status, stdout_bytes.getvalue().decode("utf-8"),
                     stderr_bytes.getvalue().decode("utf-8")]
        finally:
            os.chdir(worker_cwd)
            sys.argv = worker_argv
            sys.path[:] = worker_path
            sys.stdin = transport_in
            sys.dont_write_bytecode = worker_bytecode
            for name in skill_modules:
                sys.modules.pop(name, None)
    print(json.dumps(reply), file=transport_out, flush=True)
"""


@contextmanager
def cli_batch(script):
    """Run one test's CLI cases in a fresh interpreter over a private JSON pipe."""
    python = [sys.executable, "-B", "-X", "utf8"]
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as errors, subprocess.Popen(
        [*python, "-c", CLI_BATCH_PROGRAM, str(script)], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=errors, encoding="utf-8",
    ) as worker, ThreadPoolExecutor(max_workers=1) as reads:
        def run(*args, text=True, timeout=None):
            argv = list(map(str, args))
            command = [*python, str(script), *argv]
            worker.stdin.write(json.dumps([str(Path.cwd()), argv]) + "\n")
            worker.stdin.flush()
            try:
                reply = reads.submit(worker.stdout.readline).result(timeout=timeout)
            except FutureTimeoutError:
                worker.kill()
                raise subprocess.TimeoutExpired(command, timeout) from None
            if not reply:
                errors.seek(0)
                raise RuntimeError(f"CLI batch worker exited before reporting {script.name}: {errors.read()}")
            status, stdout, stderr = json.loads(reply)
            if text:
                stdout = stdout.replace("\r\n", "\n").replace("\r", "\n")
                stderr = stderr.replace("\r\n", "\n").replace("\r", "\n")
            else:
                stdout, stderr = stdout.encode("utf-8"), stderr.encode("utf-8")
            return subprocess.CompletedProcess(command, status, stdout, stderr)

        try:
            yield run
        finally:
            worker.stdin.close()


def run_cli_in_batch(test, script, *args, **kwargs):
    if not hasattr(test, "_cli_batch_runner"):
        stack = ExitStack()
        test.addCleanup(stack.close)
        test._cli_batch_runner = stack.enter_context(cli_batch(script))
    return test._cli_batch_runner(*args, **kwargs)


class HandoffCoverageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)
        self.source = self.root / "source.txt"
        text = "[1] 风机运行时气体经过过滤件。\n[2] 申请人声称减少烟雾。\n"
        self.source.write_bytes(text.encode("utf8"))
        sha = hashlib.sha256(self.source.read_bytes()).hexdigest()
        analysis = self.root / "analysis.md"
        analysis.write_text(
            "| 事实 ID | 对象 | 比较字段 | 事实值 | 适用范围 | 证据 ID |\n"
            "| --- | --- | --- | --- | --- | --- |\n"
            "| F01 | 气体 | 工作过程 | 风机运行时通过过滤件 | 实施例1 | E01 |\n"
            "| F02 | 烟雾 | 效果 | 申请人声称减少烟雾 | 实施例1 | E02 |\n\n"
            "附图未取得，检测数据未核查。\n", encoding="utf8")
        context = {"question": "解释原理", "scope": "所给文字", "instructions_version": "test"}
        lines = text.splitlines()
        entries = []
        catalog_entries = []
        for index, quote in enumerate(lines, 1):
            eid = f"E0{index}"
            offset = text.index(quote)
            entries.append({"evidence_id": eid, "source_id": "source", "source_sha256": sha,
                            "quote": quote, "start": offset, "end": offset + len(quote)})
            catalog_entries.append({"id": eid, "source_id": "source", "locations": [f"[{index}]"],
                                    "kind": "disclosure" if index == 1 else "claimed_effect",
                                    "statement": quote, "conditions": {"state": "stated",
                                    "values": ["风机运行时"]}})
        record = {"schema_version": 2, "task_id": "demo", "inclusion": "included",
                  "author": "reader", "context": context, "dependencies_complete": True,
                  "sources": [{"source_id": "source", "path": "source.txt", "sha256": sha}],
                  "evidence": entries, "required_materials": [], "blockers": [], "reviews": [],
                  "progress": {"text": "complete", "analysis": "complete", "figures": "not_required",
                               "self_review": "pending", "independent_review": "pending"},
                  "figures_not_required_reason": "仅提供教学文字",
                  "analysis": {"path": "analysis.md", "sha256": hashlib.sha256(analysis.read_bytes()).hexdigest(),
                               "context_sha256": fingerprint(context), "source_sha256": {"source": sha}}}
        self.manifest = self.root / "manifest.jsonl"
        self.manifest.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf8")
        self.catalog = self.root / "catalog.json"
        self.packet = {"schema_version": 1, "sources": [{"id": "source", "publication": None,
                       "publication_note": "虚构材料", "version": "第1版", "path": "source.txt", "sha256": sha}],
                       "evidence": catalog_entries}
        self.save_catalog()

    def save_catalog(self):
        self.catalog.write_text(json.dumps(self.packet, ensure_ascii=False), encoding="utf8")

    def test_all_facts_preserve_conditions_and_unchecked_gaps(self):
        packet = build(self.manifest, "demo", self.catalog, self.root, None)
        self.assertEqual([item["id"] for item in packet["evidence"]], ["E01", "E02"])
        self.assertEqual(packet["evidence"][0]["conditions"]["values"], ["风机运行时"])
        self.assertEqual(packet["evidence"][1]["kind"], "claimed_effect")
        self.assertIn("附图未取得，检测数据未核查", packet["reading_context"]["analysis_text"])

    def test_partial_catalog_is_rejected(self):
        self.packet["evidence"].pop()
        self.save_catalog()
        with self.assertRaisesRegex(ValueError, "E02"):
            build(self.manifest, "demo", self.catalog, self.root, None)

    def test_explicit_subset_reports_omitted_fact(self):
        packet = build(self.manifest, "demo", self.catalog, self.root, ["F01"])
        self.assertEqual([item["id"] for item in packet["evidence"]], ["E01"])
        self.assertEqual(packet["reading_context"]["unselected_fact_ids"], ["F02"])

    def test_summary_is_preserved_but_mismatched_source_quote_is_rejected(self):
        self.packet["evidence"][0]["statement"] = "气体经过过滤件"
        self.save_catalog()
        packet = build(self.manifest, "demo", self.catalog, self.root, None)
        self.assertEqual(packet["evidence"][0]["statement"], "气体经过过滤件")
        self.assertIn("风机运行时", packet["evidence"][0]["source_quote"])
        self.packet["evidence"][0]["source_quote"] = "不存在的引文"
        self.save_catalog()
        with self.assertRaisesRegex(ValueError, "连续引文不一致"):
            build(self.manifest, "demo", self.catalog, self.root, None)
        self.source.write_text("不同的来源", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "v2 来源"):
            build(self.manifest, "demo", self.catalog, self.root, None)

    def test_multiple_tables_and_non_ascii_evidence_ids(self):
        from build_handoff import fact_table
        header = "| 事实 ID | 对象 | 比较字段 | 事实值 | 适用范围 | 证据 ID |\n| --- | --- | --- | --- | --- | --- |\n"
        first = "| F1 | 滤网 | 位置 | 风道内 | 第二实施例 | 证据甲 |\n"
        second = "| F2 | 流体 | 条件 | 风机启动 | 第二实施例 | 证据乙、证据甲 |\n"
        result = fact_table(header + first + "\n## 其他事实\n\n" + header + second, {"证据甲", "证据乙"})
        self.assertEqual(result["F2"]["evidence_ids"], ["证据乙", "证据甲"])
        with self.assertRaisesRegex(ValueError, "重复事实"):
            fact_table(header + first + "\n" + header + first, {"证据甲"})

    def test_fact_table_unescapes_pipes_without_splitting_cells(self):
        from build_handoff import fact_table
        header = "| 事实 ID | 对象 | 比较字段 | 事实值 | 适用范围 | 证据 ID |\n| --- | --- | --- | --- | --- | --- |\n"
        first = r"| F1 | 滤网 | 位置 | 路径 A\|B | 实施例 | E\|1 |"
        second = r"| F2 | 滤网 | 路径 | C:\\ | 实施例 | 证\|"
        facts = fact_table(header + first + "\n" + second, {"E|1", "证|"})
        self.assertEqual(facts["F1"]["value"], "路径 A|B")
        self.assertEqual(facts["F1"]["evidence_ids"], ["E|1"])
        self.assertEqual(facts["F2"]["value"], r"C:\\")

    def test_air_fryer_example_checks_and_builds_without_overwriting(self):
        example = SKILL / "examples" / "air-fryer"
        manifest = example / "manifest.jsonl"
        catalog = example / "catalog.json"
        output = self.root / "teaching-handoff.json"
        before = {path.name: path.read_bytes() for path in example.iterdir()}
        check_command = [sys.executable, "-X", "utf8", str(SKILL / "scripts/reader_tools.py")]
        checked = subprocess.run(check_command + ["check", str(manifest)],
                                 capture_output=True, encoding="utf-8")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(json.loads(checked.stdout)["issues"], [])
        row = json.loads(manifest.read_bytes())
        self.assertTrue(row["fictional"])
        self.assertTrue(json.loads(catalog.read_bytes())["fictional"])
        self.assertEqual([review["kind"] for review in row["reviews"]], ["self"])

        command = [sys.executable, "-X", "utf8", str(SKILL / "scripts/build_handoff.py"),
                   "--manifest", str(manifest), "--task-id", row["task_id"], "--catalog", str(catalog),
                   "--source-root", str(example), "--output", str(output)]
        built = subprocess.run(command, capture_output=True, encoding="utf-8")
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        payload = output.read_bytes()
        packet = json.loads(payload)
        context = packet["reading_context"]
        self.assertEqual(len(context["facts"]), 9)
        self.assertIn("虚构教学文本", context["scope"])
        self.assertEqual(context["progress"]["independent_review"], "pending")
        self.assertEqual(len(packet["evidence"]), 8)
        source_text = (example / "source.txt").read_bytes().decode("utf-8-sig")
        for evidence in row["evidence"]:
            with self.subTest(evidence=evidence["evidence_id"]):
                quote = evidence["quote"]
                start = source_text.find(quote)
                self.assertEqual((start, start + len(quote)), (evidence["start"], evidence["end"]))
                self.assertEqual(source_text.find(quote, start + 1), -1)
        retry = subprocess.run(command, capture_output=True, encoding="utf-8")
        self.assertEqual(retry.returncode, 2, retry.stdout + retry.stderr)
        self.assertEqual(output.read_bytes(), payload)
        self.assertEqual({path.name: path.read_bytes() for path in example.iterdir()}, before)

    def test_id_with_separator_is_unambiguous(self):
        from build_handoff import fact_table
        header = "| 事实 ID | 对象 | 比较字段 | 事实值 | 适用范围 | 证据 ID |\n| --- | --- | --- | --- | --- | --- |\n"
        row = "| F1 | 滤网 | 位置 | 风道内 | 实施例 | 中文,证据 |\n"
        self.assertEqual(fact_table(header + row, {"中文,证据"})["F1"]["evidence_ids"], ["中文,证据"])
        with self.assertRaisesRegex(ValueError, "分隔歧义"):
            fact_table(header + row, {"中文,证据", "中文", "证据"})

    def add_image(self, record, number, checked):
        source_id = f"figure{number}"
        evidence_id = f"图证{number}"
        image = self.root / f"{source_id}.png"
        image.write_bytes(f"synthetic image placeholder {number}".encode("ascii"))
        image_sha = hashlib.sha256(image.read_bytes()).hexdigest()
        record["sources"].append({"source_id": source_id, "path": image.name, "sha256": image_sha})
        record["evidence"].append({"evidence_id": evidence_id, "source_id": source_id, "source_sha256": image_sha})
        record["required_materials"].append({"id": f"图{number}", "source_id": source_id, "checked": checked})
        record["analysis"]["source_sha256"][source_id] = image_sha
        analysis = self.root / "analysis.md"
        text = analysis.read_text(encoding="utf8").replace(
            "| F02 |", f"| FIG{number} | 滤网 | 位置 | 风道内 | 实施例1 | {evidence_id} |\n| F02 |")
        analysis.write_text(text, encoding="utf8")
        record["analysis"]["sha256"] = hashlib.sha256(analysis.read_bytes()).hexdigest()
        self.packet["sources"].append({"id": source_id, "publication": None, "publication_note": "教学图片",
                                       "version": "第1版", "path": image.name, "sha256": image_sha})
        self.packet["evidence"].append({"id": evidence_id, "source_id": source_id, "locations": [f"图{number}"],
             "kind": "disclosure", "statement": "滤网位于风道内", "media_kind": "image",
             "conditions": {"state": "not_applicable", "values": [], "reason": "静态关系"},
             "visual_review": {"checked": True, "reviewer": "研究者", "observation": "图中滤网位于风道内"}})

    def save_manifest(self, record):
        self.manifest.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf8")

    def test_image_requires_explicit_review_and_v2_checked_material(self):
        record = json.loads(self.manifest.read_text(encoding="utf8"))
        record.pop("figures_not_required_reason")
        record["progress"]["figures"] = "complete"
        self.add_image(record, 1, checked=True)
        self.save_manifest(record)
        self.save_catalog()
        packet = build(self.manifest, "demo", self.catalog, self.root, None)
        image_evidence = next(item for item in packet["evidence"] if item["id"] == "图证1")
        self.assertEqual(image_evidence["visual_review"]["reviewer"], "研究者")
        self.assertNotIn("source_quote", image_evidence)
        self.packet["evidence"][-1]["visual_review"]["checked"] = False
        self.save_catalog()
        with self.assertRaisesRegex(ValueError, "实际观察者"):
            build(self.manifest, "demo", self.catalog, self.root, None)


    def test_partial_figures_handoff_accepts_only_checked_unambiguous_image(self):
        record = json.loads(self.manifest.read_text(encoding="utf8"))
        record.pop("figures_not_required_reason")
        record["progress"]["figures"] = "partial"
        record["blockers"] = ["图2原版待核"]
        self.add_image(record, 1, checked=True)
        self.add_image(record, 2, checked=False)
        self.save_manifest(record)
        self.save_catalog()

        packet = build(self.manifest, "demo", self.catalog, self.root, ["FIG1"])
        self.assertEqual([item["id"] for item in packet["evidence"]], ["图证1"])
        self.assertEqual(packet["reading_context"]["progress"], record["progress"])
        self.assertEqual(packet["reading_context"]["required_materials"], record["required_materials"])
        self.assertEqual(packet["reading_context"]["blockers"], record["blockers"])
        with self.assertRaisesRegex(ValueError, "已核图件记录：图证2"):
            build(self.manifest, "demo", self.catalog, self.root, ["FIG2"])

        review = self.packet["evidence"][-2]["visual_review"]
        observation = review.pop("observation")
        self.save_catalog()
        with self.assertRaisesRegex(ValueError, "实际观察者"):
            build(self.manifest, "demo", self.catalog, self.root, ["FIG1"])
        review["observation"] = observation
        self.save_catalog()

        record["progress"]["figures"] = "pending"
        self.save_manifest(record)
        with self.assertRaisesRegex(ValueError, "已核图件记录"):
            build(self.manifest, "demo", self.catalog, self.root, ["FIG1"])

        record["progress"]["figures"] = "partial"
        record["required_materials"].append({"id": "图1另一视图", "source_id": "figure1", "checked": True})
        self.save_manifest(record)
        with self.assertRaisesRegex(ValueError, "唯一对应"):
            build(self.manifest, "demo", self.catalog, self.root, ["FIG1"])


    def test_fact_table_fences_indentation_exact_ids_and_invalid_divider(self):
        from build_handoff import fact_table
        tick = chr(96)
        header = "  | **事实   ID** | 对象 | 比较字段 | 事实值 | 适用范围 | 证据  ID |\n"
        separator = "  | :--- | ---: | --- | :---: | --- | --- |\n"
        code = tick * 3 + "md\n" + header + separator + "  | FAKE | 对象 | 位置 | 值 | 范围 | X |\n" + tick * 3 + "\n"
        text = code + header + separator + f"  | F1 | 甲 | 位置 | A | 图1 | {tick}E01{tick}； {tick}E02{tick}、E01-E03 |\n"
        self.assertEqual(fact_table(text, {"E01", "E02", "E01-E03"})["F1"]["evidence_ids"],
                         ["E01", "E02", "E01-E03"])
        self.assertNotIn("FAKE", fact_table(text, {"E01", "E02", "E01-E03"}))
        quoted = text.replace(f"{tick}E01{tick}；", f"{tick}E,01{tick}；")
        self.assertEqual(fact_table(quoted, {"E,01", "E02", "E01-E03"})["F1"]["evidence_ids"],
                         ["E,01", "E02", "E01-E03"])
        with self.assertRaisesRegex(ValueError, "疑似证据编号区间"):
            fact_table(text, {"E01", "E02", "E03"})
        with self.assertRaisesRegex(ValueError, "Markdown 分隔行"):
            fact_table(text.replace(":---:", "broken"), {"E01", "E02", "E01-E03"})

    def test_pdf_carriers_bind_original_bytes_and_change_is_rejected(self):
        from materials import preflight, render_pages
        from test_workflow_v2 import fixed_pdf
        pdf = self.root / "actual.pdf"
        pdf.write_bytes(fixed_pdf(1, b"BT /F1 10 Tf 5 20 Td (Valve opens under load) Tj ET"))
        raw_sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
        cache = preflight(pdf, self.root / "cache")
        text_path = Path(cache["text_path"])
        locator = Path(cache["locator_path"])
        text = text_path.read_bytes().decode("utf8")
        row = json.loads(self.manifest.read_text(encoding="utf8"))
        row["publication"] = "CN123456789A"
        row["sources"] = [{"source_id": "pdf", "path": pdf.name, "sha256": raw_sha, "derived_from": None},
                          {"source_id": "source", "path": str(text_path), "sha256": cache["text_sha256"],
                           "derived_from": "pdf"}]
        row["analysis"]["source_sha256"] = {"pdf": raw_sha, "source": cache["text_sha256"]}
        for eid, quote in [("E01", "Valve opens"), ("E02", "under load")]:
            evidence = next(v for v in row["evidence"] if v["evidence_id"] == eid)
            offset = text.index(quote)
            evidence.update(quote=quote, start=offset, end=offset + len(quote),
                            source_sha256=cache["text_sha256"],
                            locator={"map": {"path": str(locator), "sha256": cache["locator_sha256"]}, "entry_id": "page:1"})
        self.save_manifest(row)
        for item in self.packet["evidence"]:
            item.update(source_id="pdf", locations=["PDF 物理页 1"])
        self.packet["sources"] = [{"id": "pdf", "publication": row["publication"], "version": "A",
                                    "path": pdf.name, "sha256": raw_sha}]
        row["progress"]["figures"] = "partial"
        row.pop("figures_not_required_reason")
        self.add_image(row, 1, checked=True)
        rendered = render_pages(pdf, "1", self.root / "render", dpi=72)
        image = Path(rendered["cache_directory"]) / rendered["pages"][0]["path"]
        manifest_path = Path(rendered["manifest_path"])
        row["sources"][-1].update(path=str(image), sha256=rendered["pages"][0]["sha256"],
                                  derived_from="pdf", render_manifest={"path": str(manifest_path),
                                      "sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest()})
        row["evidence"][-1]["source_sha256"] = rendered["pages"][0]["sha256"]
        row["analysis"]["source_sha256"]["figure1"] = rendered["pages"][0]["sha256"]
        self.packet["evidence"][-1].update(source_id="pdf", locations=["PDF 物理页 1 图1"])
        self.packet["sources"].pop()
        self.save_manifest(row)
        self.save_catalog()
        packed = build(self.manifest, "demo", self.catalog, self.root, None)
        self.assertEqual(packed["sources"][0]["sha256"], raw_sha)
        self.assertEqual(packed["sources"][0]["path"], pdf.name)
        self.assertTrue(all(e["source_id"] == "pdf" for e in packed["evidence"]))
        self.assertEqual(packed["evidence"][0]["source_quote"], "Valve opens")
        self.assertIn("FIG1", {fact["id"] for fact in packed["reading_context"]["facts"]})
        original_carrier = text_path.read_bytes()
        original_image = image.read_bytes()
        pdf.write_bytes(pdf.read_bytes().replace(b"opens", b"shuts"))
        with self.assertRaisesRegex(ValueError, "fingerprint_changed"):
            build(self.manifest, "demo", self.catalog, self.root, None)
        self.assertEqual(text_path.read_bytes(), original_carrier)
        self.assertEqual(image.read_bytes(), original_image)

    def cli_build(self, *fact_ids, batch=False):
        output = self.root / "cli-handoff.json"
        script = SKILL / "scripts/build_handoff.py"
        args = ["--manifest", str(self.manifest), "--task-id", "demo", "--catalog",
                str(self.catalog), "--source-root", str(self.root), "--output", str(output)]
        for fid in fact_ids:
            args.extend(("--fact-id", fid))
        if batch:
            return run_cli_in_batch(self, script, *args), output
        command = [sys.executable, "-B", "-X", "utf8", str(script), *args]
        return subprocess.run(command, capture_output=True, encoding="utf-8"), output

    def test_rework_refreshed_pdf_with_deleted_rendered_page_fails_closed(self):
        from materials import render_pages
        from test_workflow_v2 import fixed_pdf
        pdf = self.root / "original.pdf"
        pdf.write_bytes(fixed_pdf(2, b"BT /F1 10 Tf 5 25 Td (Figure source) Tj ET"))
        original_sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
        rendered = render_pages(pdf, "2", self.root / "render", dpi=72)
        manifest_path = Path(rendered["manifest_path"])
        image = manifest_path.parent / rendered["pages"][0]["path"]
        image_sha = hashlib.sha256(image.read_bytes()).hexdigest()
        row = json.loads(self.manifest.read_bytes())
        row["progress"]["figures"] = "partial"
        row.pop("figures_not_required_reason")
        self.add_image(row, 1, checked=True)
        row["sources"].append({"source_id": "pdf", "path": pdf.name, "sha256": original_sha})
        row["sources"][1].update(path=str(image), sha256=image_sha, derived_from="pdf",
                                 render_manifest={"path": str(manifest_path),
                                                  "sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest()})
        row["evidence"][-1]["source_sha256"] = image_sha
        row["analysis"]["source_sha256"].update(pdf=original_sha, figure1=image_sha)
        self.packet["sources"][-1] = {"id": "pdf", "publication": "CN123456789A",
                                      "path": pdf.name, "sha256": original_sha, "version": "A"}
        self.packet["evidence"][-1].update(source_id="pdf", locations=["PDF物理页 2，图1"])
        self.save_manifest(row)
        self.save_catalog()
        self.assertEqual(build(self.manifest, "demo", self.catalog, self.root, ["FIG1"])["sources"][0]["sha256"],
                         original_sha)
        frozen_sha = row["sources"][1]["render_manifest"]["sha256"]
        row["sources"][1]["render_manifest"]["sha256"] = "0" * 64
        self.save_manifest(row)
        with self.assertRaisesRegex(ValueError, "render_manifest 字节不符"):
            build(self.manifest, "demo", self.catalog, self.root, ["FIG1"])
        row["sources"][1]["render_manifest"]["sha256"] = frozen_sha
        # A consistent registry refresh must not relabel the unchanged old observation.
        pdf.write_bytes(fixed_pdf(1, b"BT /F1 10 Tf 5 25 Td (Figure source) Tj ET"))
        refreshed = hashlib.sha256(pdf.read_bytes()).hexdigest()
        row["sources"][-1]["sha256"] = refreshed
        row["analysis"]["source_sha256"]["pdf"] = refreshed
        self.packet["sources"][-1]["sha256"] = refreshed
        self.save_manifest(row)
        self.save_catalog()
        run, output = self.cli_build("FIG1")
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertRegex(json.loads(run.stdout)["error"], "父.*图证1")
        self.assertFalse(output.exists())
        del row["sources"][1]["render_manifest"]
        self.save_manifest(row)
        run, _ = self.cli_build("FIG1")
        self.assertEqual(run.returncode, 2)
        self.assertRegex(json.loads(run.stdout)["error"], "render_manifest.*图证1")
        self.assertEqual(hashlib.sha256(image.read_bytes()).hexdigest(), image_sha)

    def test_rework_container_fences_never_replace_formal_facts(self):
        row = json.loads(self.manifest.read_bytes())
        analysis = self.root / "analysis.md"
        formal = analysis.read_text(encoding="utf-8")
        lines = formal.splitlines()[:3]
        lines[2] = lines[2].replace("F01", "EXAMPLE")
        tick = chr(96) * 3
        cases = [("", "", tick), ("- ", "  ", tick), ("1. ", "   ", "~~~"),
                 ("* ", "  ", tick), ("+ ", "  ", "~~~"), ("> ", "> ", tick),
                 ("> - ", ">   ", tick), ("- outer\n  1. ", "     ", "~~~")]
        for lead, continuation, fence in cases:
            with self.subTest(lead=lead, fence=fence):
                example = [lead + fence + "markdown", *(continuation + line for line in lines),
                           continuation + fence]
                analysis.write_text("\n".join(example) + "\n\n" + formal, encoding="utf-8")
                row["analysis"]["sha256"] = hashlib.sha256(analysis.read_bytes()).hexdigest()
                self.save_manifest(row)
                result = build(self.manifest, "demo", self.catalog, self.root, None)
                self.assertEqual([v["id"] for v in result["reading_context"]["facts"]], ["F01", "F02"])
                self.assertEqual([v["id"] for v in result["evidence"]], ["E01", "E02"])
                self.assertNotIn("EXAMPLE", {v["id"] for v in result["reading_context"]["facts"]})

    def test_rework_image_cannot_carry_catalog_source_quote(self):
        row = json.loads(self.manifest.read_bytes())
        row["progress"]["figures"] = "partial"
        row.pop("figures_not_required_reason")
        self.add_image(row, 1, checked=True)
        self.save_manifest(row)
        self.packet["evidence"][-1]["source_quote"] = "没有 v2 原句但目录留了这段"
        self.save_catalog()
        run, output = self.cli_build("FIG1")
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertRegex(json.loads(run.stdout)["error"], "source_quote.*图证1")
        self.assertFalse(output.exists())
        self.packet["evidence"][-1]["source_quote"] = " "
        self.save_catalog()
        packet = build(self.manifest, "demo", self.catalog, self.root, ["FIG1"])
        self.assertNotIn("source_quote", packet["evidence"][0])

    def test_rework_catalog_version_conflict_and_matching_detailed_label(self):
        row = json.loads(self.manifest.read_bytes())
        row["version"] = "A 公开原中文 2025-07-18"
        self.save_manifest(row)
        source = self.packet["sources"][0]
        source["version"] = "A"
        self.save_catalog()
        self.assertTrue(build(self.manifest, "demo", self.catalog, self.root, None)["evidence"])
        source["version"] = "B 授权中文"
        self.save_catalog()
        run, output = self.cli_build()
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertRegex(json.loads(run.stdout)["error"], "版次.*E01")
        self.assertFalse(output.exists())

    def test_rework_catalog_physical_page_conflicts_single_and_multi(self):
        from workflow_v2 import canonical
        row = json.loads(self.manifest.read_bytes())
        first = row["evidence"][0]
        source_sha = first["source_sha256"]
        content = self.source.read_bytes().decode("utf-8").replace("\n", "\f\n", 1)
        self.source.write_bytes(content.encode("utf-8"))
        source_sha = hashlib.sha256(self.source.read_bytes()).hexdigest()
        row["sources"][0]["sha256"] = source_sha
        row["analysis"]["source_sha256"]["source"] = source_sha
        self.packet["sources"][0]["sha256"] = source_sha
        self.packet["evidence"][0]["locations"] = ["PDF物理页 2", "说明书段号[1]"]
        for entry in row["evidence"]:
            entry["source_sha256"] = source_sha
            entry["start"] = content.index(entry["quote"])
            entry["end"] = entry["start"] + len(entry["quote"])
        map_path = self.root / "locator.json"
        map_path.write_bytes(canonical({"source_sha256": source_sha, "text_sha256": source_sha, "entries": [
            {"kind": "page", "id": "p1", "page": 1, "start": 0, "end": content.index("\f")},
            {"kind": "page", "id": "p2", "page": 2, "start": content.index("\f") + 2, "end": len(content)}]}))
        ref = {"path": map_path.name, "sha256": hashlib.sha256(map_path.read_bytes()).hexdigest()}
        first["locator"] = {"map": ref, "entry_id": "p1", "page": 1}
        self.save_manifest(row)
        self.save_catalog()
        for locations in (["PDF物理页 2", "[1]"], ["第2物理页"], ["page 2"]):
            self.packet["evidence"][0]["locations"] = locations
            self.save_catalog()
            with self.subTest(locations=locations), self.assertRaisesRegex(ValueError, "物理页.*E01"):
                build(self.manifest, "demo", self.catalog, self.root, ["F01"])
        start, end = content.index("\f") - 2, content.index("\f") + 4
        first.update(start=start, end=end, quote=content[start:end],
                     locator={"map": ref, "entry_ids": ["p1", "p2"]})
        self.save_manifest(row)
        for locations, accepted in [(["PDF physical pages 1-2 (printed page 25)", "图7", "[1]"], True),
                                    (["PDF物理页：2", "图18，印刷页26"], True),
                                    (["PDF物理页 1–3"], False), (["图3、[24]及权项6"], True)]:
            self.packet["evidence"][0]["locations"] = locations
            self.save_catalog()
            with self.subTest(locations=locations):
                if accepted:
                    result = build(self.manifest, "demo", self.catalog, self.root, ["F01"])
                    self.assertEqual(result["evidence"][0]["locations"], locations)
                else:
                    with self.assertRaisesRegex(ValueError, "物理页.*E01"):
                        build(self.manifest, "demo", self.catalog, self.root, ["F01"])

    def test_final_boundary_list_continuation_fences_preserve_both_formal_tables(self):
        row = json.loads(self.manifest.read_bytes())
        analysis = self.root / "analysis.md"
        header, divider, first, second = analysis.read_text(encoding="utf-8").splitlines()[:4]
        example = first.replace("F01", "EXAMPLE")
        tick = chr(96) * 3
        variants = [
            ("- 单位说明：", 2, 2, 2, tick),  # exact list content column
            ("- 单位说明：", 2, 4, 2, tick),  # extra opener indentation, closer at the content column
            ("1. 单位说明：", 3, 6, 3, "~~~"),  # maximum relative opener indentation
            ("> 1. 单位说明：", 3, 5, 4, tick),  # quotation wrapping a list
            ("- 单位说明：", 2, 2, None, "~~~"),  # implicit end when the list ends
            ("-   ", 2, 2, 5, tick),  # blank item has one padding column, not three
            ("1.   ", 3, 3, 6, "~~~"),
        ]
        for marker, body_indent, opener, closer, fence in variants:
            with self.subTest(marker=marker, opener=opener, closer=closer):
                quote_prefix = "> " if marker.startswith(">") else ""
                middle = [marker, quote_prefix + " " * opener + fence + "markdown",
                          *(quote_prefix + " " * body_indent + line for line in (header, divider, example))]
                if closer is not None:
                    middle.append(quote_prefix + " " * closer + fence)
                analysis.write_text("\n".join([header, divider, first, "", *middle, "", header,
                                               divider, second, ""]), encoding="utf-8")
                row["analysis"]["sha256"] = hashlib.sha256(analysis.read_bytes()).hexdigest()
                self.save_manifest(row)
                run, output = self.cli_build(batch=True)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                packet = json.loads(output.read_bytes())
                output.unlink()
                self.assertEqual(packet["reading_context"]["selection"], "all_recorded_facts")
                self.assertEqual([f["id"] for f in packet["reading_context"]["facts"]], ["F01", "F02"])
                self.assertNotIn("EXAMPLE", {f["id"] for f in packet["reading_context"]["facts"]})

    def test_final_boundary_location_connectors_and_ambiguous_page_fragments(self):
        from build_handoff import explicit_location_ranges
        from workflow_v2 import canonical
        row = json.loads(self.manifest.read_bytes())
        source_sha = row["sources"][0]["sha256"]
        text = self.source.read_bytes().decode("utf-8")
        map_file = self.root / "map.json"
        map_file.write_bytes(canonical({"source_sha256": source_sha, "text_sha256": source_sha,
                                        "entries": [{"kind": "page", "id": "p1", "page": 1, "start": 0,
                                                     "end": len(text)}]}))
        row["evidence"][0]["locator"] = {
            "entry_id": "p1", "page": 1,
            "map": {"path": map_file.name, "sha256": hashlib.sha256(map_file.read_bytes()).hexdigest()}}
        self.save_manifest(row)
        for connector in (",", "，", "、", " 和 ", "与", "及", " and ", "&", "-", "–", "—", "~", "～", "至", "到"):
            label = ("PDF physical pages " if connector == " and " else "PDF物理页 ") + f"1{connector}3"
            with self.subTest(label=label):
                expected = [(1, 3)] if connector in "-–—~～至到" else [(1, 1), (3, 3)]
                self.assertEqual(list(explicit_location_ranges([label])), expected)
                self.packet["evidence"][0]["locations"] = [label]
                self.save_catalog()
                with self.assertRaisesRegex(ValueError, "物理页.*E01"):
                    build(self.manifest, "demo", self.catalog, self.root, ["F01"])
        for label in ("第1物理页及3", "第1物理页到第3物理页", "physical page 1 to page 3"):
            with self.subTest(label=label):
                self.packet["evidence"][0]["locations"] = [label]
                self.save_catalog()
                with self.assertRaisesRegex(ValueError, "物理页与 v2.*E01"):
                    build(self.manifest, "demo", self.catalog, self.root, ["F01"])
        for label in ("PDF物理页 1 和 三", "PDF physical pages 1/3", "物理页1～", "physical pages x3",
                      "物理页1～，图7", "PDF physical pages 1 to (Fig. 7)", "物理页1A"):
            with self.subTest(label=label):
                self.packet["evidence"][0]["locations"] = [label]
                self.save_catalog()
                run, output = self.cli_build("F01", batch=True)
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertRegex(json.loads(run.stdout)["error"], "物理页.*待核.*E01")
                self.assertFalse(output.exists())
        self.packet["evidence"][0]["locations"] = [
            "PDF physical page 1 (printed page 26), Fig. 12", "PDF物理页 1，图12及[0013]", "物理页1，图7", "段号[0020]"]
        self.save_catalog()
        packet = build(self.manifest, "demo", self.catalog, self.root, ["F01"])
        self.assertEqual(packet["evidence"][0]["locations"], self.packet["evidence"][0]["locations"])

    def test_final_boundary_version_editions_normalized_and_partial_labels_rejected(self):
        row = json.loads(self.manifest.read_bytes())
        row["version"] = "A 第2版"
        self.save_manifest(row)
        for label in ("A 第三版", "A v3", "A 第三次修订版", "A v2beta", "A 第2版/第三版", "A 第十一版",
                      "A 第3", "A 第版", "A v", "A 第2版 / 第3", "A v2 / v"):
            self.packet["sources"][0]["version"] = label
            self.save_catalog()
            with self.subTest(label=label):
                run, output = self.cli_build(batch=True)
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertRegex(json.loads(run.stdout)["error"], "版次.*E01")
                self.assertFalse(output.exists())
        for label in ("A 第二版", "A v2", "A 第２版"):
            self.packet["sources"][0]["version"] = label
            self.save_catalog()
            with self.subTest(label=label):
                self.assertTrue(build(self.manifest, "demo", self.catalog, self.root, None)["evidence"])

    def test_build_cli_refuses_output_in_skill(self):
        output = SKILL / "must-not-be-created" / "handoff.json"
        run = subprocess.run([sys.executable, "-B", "-X", "utf8", str(SKILL / "scripts/build_handoff.py"),
                              "--manifest", str(self.manifest), "--task-id", "demo", "--catalog",
                              str(self.catalog), "--source-root", str(self.root), "--output", str(output)],
                             capture_output=True, encoding="utf-8")
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("outside the skill", json.loads(run.stdout)["error"])
        self.assertFalse(output.parent.exists())


if __name__ == "__main__":
    unittest.main()
