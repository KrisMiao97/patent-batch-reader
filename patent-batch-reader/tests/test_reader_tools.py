"""Synthetic record regression tests; not a patent comprehension benchmark."""
import csv
import hashlib
import importlib
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reader_tools.py"
spec = importlib.util.spec_from_file_location("reader_tools", SCRIPT)
reader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reader)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.manifest = self.root / "清单.jsonl"
        self.source = self.root / "原文.txt"
        self.source.write_bytes(b"\xef\xbb\xbf" + "甲\r\n乙😀丙".encode("utf-8"))
        self.analysis = self.root / "解释.md"
        self.analysis.write_text("教学分析，仅供测试", encoding="utf-8")
        self.review = self.root / "复核.md"
        self.review.write_text("教学复核记录", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def ref(self, path):
        return {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    def row(self, task_id="T1", status="read"):
        return {"schema_version": 1, "task_id": task_id, "status": status,
                "sources": [{"source_id": "text", **self.ref(self.source)}],
                "analysis": self.ref(self.analysis),
                "evidence": [{"source_id": "text", "start": 3, "end": 5, "quote": "乙😀"}]}

    def save(self, rows):
        self.manifest.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8-sig")

    def codes(self, result):
        return {item["code"] for item in result["issues"]}

    def test_unicode_bom_crlf_and_read_only(self):
        self.save([self.row()])
        before = {p: p.read_bytes() for p in self.root.iterdir()}
        self.assertEqual(reader.check(self.manifest)["issues"], [])
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.iterdir()})

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                              capture_output=True, encoding="utf-8")

    def test_calc_meta_matches_actual_bytes_and_v2_fingerprints(self):
        from workflow_v2 import fingerprint

        context = {"scope": "权利要求1", "question": "过滤位置", "instructions_version": "test"}
        identity = {"document_id": "教学-1", "version": "中文第1版", "language": "zh"}
        draft = self.root / "draft.json"
        record = {"context": context, **identity, "task_id": "not-an-identity-field"}
        draft.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8-sig")
        before = {path.name: path.read_bytes() for path in self.root.iterdir()}

        result = self.run_cli("calc-meta", self.source, "--record", draft)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "sha256": self.ref(self.source)["sha256"],
            "context_sha256": fingerprint(context),
            "identity_sha256": fingerprint(identity),
        })
        basic = self.run_cli("calc-meta", self.source)
        self.assertEqual(basic.returncode, 0, basic.stderr)
        self.assertEqual(json.loads(basic.stdout), {"sha256": self.ref(self.source)["sha256"]})
        self.assertEqual({path.name: path.read_bytes() for path in self.root.iterdir()}, before)

        draft.write_text(json.dumps({"context": context}), encoding="utf-8")
        no_identity = self.run_cli("calc-meta", self.source, "--record", draft)
        self.assertEqual(no_identity.returncode, 0, no_identity.stderr)
        self.assertEqual(json.loads(no_identity.stdout), {
            "sha256": self.ref(self.source)["sha256"], "context_sha256": fingerprint(context),
        })

    def test_locate_quote_returns_unique_unicode_span(self):
        self.source.write_bytes("😀壳体与滤网\n第二行".encode("utf-8"))
        result = self.run_cli("locate-quote", self.source, "--quote", "壳体与滤网")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"start": 1, "end": 6})

    def test_locate_quote_rejects_repeated_and_overlapping_matches(self):
        for text, quote in (("重复 再重复", "重复"), ("aaa", "aa")):
            with self.subTest(text=text):
                self.source.write_bytes(text.encode("utf-8"))
                result = self.run_cli("locate-quote", self.source, "--quote", quote)
                self.assertEqual(result.returncode, 2)
                self.assertIn("匹配多处", json.loads(result.stderr)["error"])

    def test_locate_quote_rejects_no_match_or_blank_quote(self):
        for quote, message in (("不存在", "匹配 0 处"), ("", "nonempty"), ("甲\n乙", "CRLF/LF")):
            with self.subTest(quote=quote):
                result = self.run_cli("locate-quote", self.source, "--quote", quote)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, json.loads(result.stderr)["error"])
                self.assertEqual(result.stdout, "")

    def test_locate_quote_keeps_crlf_and_excludes_utf8_bom(self):
        quote_file = self.root / "引文.txt"
        quote_file.write_bytes(b"\xef\xbb\xbf" + "\r\n乙😀".encode("utf-8"))
        before = {path.name: path.read_bytes() for path in self.root.iterdir()}
        result = self.run_cli("locate-quote", self.source, "--quote-file", quote_file)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"start": 1, "end": 5})
        self.assertEqual({path.name: path.read_bytes() for path in self.root.iterdir()}, before)

    def test_duplicate_files_not_tasks(self):
        (self.root / "副本.txt").write_bytes(self.source.read_bytes())
        (self.root / "ignored.xyz").write_text("x")
        result = reader.inventory(self.root)
        self.assertEqual(len(result["byte_identical_groups"]), 1)
        self.assertEqual(set(result["byte_identical_groups"][0]), {"原文.txt", "副本.txt"})
        self.assertIn("ignored.xyz", result["skipped"])
        self.assertNotIn("tasks", result)

    def test_shared_sources_hashed_once_and_text_cached(self):
        self.save([self.row(f"T{i}") for i in range(100)])
        result = reader.check(self.manifest)
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["io"], {"unique_files_hashed": 2, "text_reads": 1})

    def test_same_size_timestamp_change_detected_next_run(self):
        self.save([self.row()])
        self.assertEqual(reader.check(self.manifest)["issues"], [])
        stamp = self.source.stat()
        self.source.write_bytes(self.source.read_bytes().replace("甲".encode(), "丁".encode()))
        os.utime(self.source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertIn("fingerprint_changed", self.codes(reader.check(self.manifest)))

    def test_missing_file_and_quote_unchecked(self):
        self.save([self.row()])
        self.source.unlink()
        self.assertEqual(self.codes(reader.check(self.manifest)), {"file_unavailable", "quote_unchecked"})

    def test_quote_offsets_not_substring_search(self):
        row = self.row()
        row["evidence"][0]["start"] = 2
        self.save([row])
        self.assertIn("quote_mismatch", self.codes(reader.check(self.manifest)))

    def test_text_limit_does_not_truncate_or_pass(self):
        self.save([self.row()])
        self.assertIn("quote_unchecked", self.codes(reader.check(self.manifest, max_text_bytes=5)))

    def test_unknown_source_and_invalid_encoding(self):
        row = self.row()
        row["evidence"][0]["source_id"] = "unknown"
        self.save([row])
        self.assertIn("unknown_source", self.codes(reader.check(self.manifest)))
        self.source.write_bytes(b"\xff\xfe\x00")
        self.save([self.row()])
        self.assertIn("quote_unchecked", self.codes(reader.check(self.manifest)))

    def test_duplicate_task_id_and_invalid_rows_keep_line(self):
        self.save([self.row(), self.row()])
        with self.manifest.open("a", encoding="utf-8") as out:
            out.write("\nnot-json\n[]")
        result = reader.check(self.manifest)
        self.assertIn("duplicate_task_id", self.codes(result))
        self.assertEqual([x["line"] for x in result["issues"] if x["code"] == "invalid_record"], [3, 4])

    def test_complete_without_analysis_or_materials_is_flagged(self):
        row = self.row()
        del row["analysis"]
        row["required_materials"] = [{"id": "图1", "checked": False}]
        self.save([row])
        self.assertEqual(self.codes(reader.check(self.manifest)), {"missing_analysis", "incomplete_material"})

    def reviewed(self):
        row = self.row(status="independently_reviewed")
        row["author"] = "author-a"
        row["review"] = {**self.ref(self.review), "kind": "independent", "reviewer": "reviewer-b",
                         "scope": "教学用全部文本", "analysis_sha256": self.ref(self.analysis)["sha256"],
                         "source_sha256": {"text": self.ref(self.source)["sha256"]}}
        return row

    def test_review_bindings_and_same_reviewer(self):
        row = self.reviewed()
        self.save([row])
        self.assertEqual(reader.check(self.manifest)["issues"], [])
        row["review"]["reviewer"] = "author-a"
        row["review"]["analysis_sha256"] = "0" * 64
        row["review"]["source_sha256"] = {}
        self.save([row])
        self.assertEqual(self.codes(reader.check(self.manifest)), {"same_reviewer", "stale_review"})

    def test_edited_analysis_invalidates_review_even_if_record_ref_updated(self):
        row = self.reviewed()
        self.analysis.write_text("changed analysis", encoding="utf-8")
        row["analysis"] = self.ref(self.analysis)
        self.save([row])
        self.assertIn("stale_review", self.codes(reader.check(self.manifest)))

    def test_plan_keeps_blocked_and_resume_but_omits_unchanged_done(self):
        rows = [self.row("done"), self.row("active", "reading"), self.row("wait", "blocked"),
                self.row("new", "pending"), self.row("fix", "needs_revision")]
        rows[1]["resume"] = "实施例2，需继续核对图3"
        self.save(rows)
        result = reader.plan(reader.check(self.manifest))
        self.assertEqual(result["queues"]["resume"][0]["resume"], rows[1]["resume"])
        self.assertEqual([x["task_id"] for x in result["queues"]["blocked"]], ["wait"])
        self.assertEqual(sum(map(len, result["queues"].values())), 4)
        self.analysis.write_text("changed", encoding="utf-8")
        result = reader.plan(reader.check(self.manifest))
        self.assertEqual(len(result["queues"]["repair_records"]), 5)

    def test_no_implicit_legacy_schema_or_empty_pass(self):
        row = self.row()
        del row["schema_version"]
        self.save([row])
        self.assertIn("invalid_record", self.codes(reader.check(self.manifest)))
        self.save([])
        self.assertIn("empty_manifest", self.codes(reader.check(self.manifest)))

    def test_invalid_field_types_report_errors_not_crash(self):
        for field, value in [("sources", {}), ("evidence", [None]), ("task_id", []),
                             ("status", []), ("required_materials", [False])]:
            with self.subTest(field=field):
                row = self.row()
                row[field] = value
                self.save([row])
                self.assertIn("invalid_record", self.codes(reader.check(self.manifest)))

    def test_legacy_check_accepts_v1_extensions_in_first_and_later_pending_rows(self):
        pending = {"schema_version": 1, "task_id": "legacy-v1", "status": "pending"}
        extended = dict(pending, run_id="legacy-run", record_sha256="a" * 64)
        for leading in ([], [self.row()]):
            with self.subTest(leading=bool(leading)):
                self.save([*leading, pending])
                expected = reader.check(self.manifest)
                self.save([*leading, extended])
                actual = reader.check(self.manifest)
                self.assertEqual(actual, expected)
                self.assertEqual(actual["issues"], [])
                self.assertEqual(actual["tasks"][-1]["status"], "pending")

    def test_legacy_check_accepts_shared_fields_on_v1_and_v2_skeletons(self):
        workflow = importlib.import_module("workflow_v2")
        v1 = {"schema_version": 1, "task_id": "pending-v1", "status": "pending"}
        v2 = {"schema_version": 2, "task_id": "pending-v2", "inclusion": "included",
              "progress": dict.fromkeys(workflow.DIMENSIONS, "pending"), "dependencies_complete": False,
              "context": {"question": "核对夹具", "scope": "权利要求", "instructions_version": "test"}}
        extensions = {"generation": 1, "source_sha256": "c" * 64}
        cases = (
            extensions,
            {"claims": [], "sections": []},
            {**extensions, "run_id": "legacy-run", "record_sha256": "b" * 64},
            {**extensions, "claims": "历史权项说明", "sections": ["历史段落索引"]},
        )
        for legacy in (v1, v2):
            self.save([legacy])
            expected = reader.check(self.manifest)
            self.assertEqual(expected["issues"], [])
            for shared in cases:
                with self.subTest(schema=legacy["schema_version"], fields=shared.keys()):
                    self.save([{**legacy, **shared}])
                    self.assertEqual(reader.check(self.manifest), expected)

    def test_legacy_check_rejects_batch_artifacts_with_removed_fields_and_v1_metadata(self):
        legacy = {"schema_version": 1, "task_id": "p-fixture", "status": "pending"}
        binding = {"run_id": "synthetic-batch", "generation": 1, "record_sha256": "b" * 64}
        draft = {**binding, "claims": [], "sections": []}
        record = {**binding, "publication": "CN999999001A", "row": 2, "sheet": "CSV", "columns": {},
                  "source_sha256": "c" * 64, "claims": "1. 虚构夹具", "description": "测试片段。"}
        ledger = {"schema": reader.BATCH_SCHEMA, "run_id": binding["run_id"], "candidate_count": 1, "tasks": []}
        ledger_entry = {key: record[key] for key in ("generation", "record_sha256", "publication", "row", "sheet",
                                                     "source_sha256")}
        ledger_entry.update(source="fixture.csv", content_sha256="d" * 64)
        for artifact, removed in ((draft, ("generation", "record_sha256", "claims", "sections", "run_id")),
                                  (record, ("generation", "record_sha256", "claims", "source_sha256", "sheet")),
                                  (ledger, ("schema",)), (ledger_entry, ("source_sha256",))):
            for key in removed:
                with self.subTest(key=key, shape=artifact.keys()):
                    downgraded = {**legacy, **artifact}
                    del downgraded[key]
                    self.save([downgraded])
                    with self.assertRaisesRegex(ValueError, "batch-check"):
                        reader.check(self.manifest)

    def test_legacy_check_accepts_v2_extensions_and_rejects_batch_or_mixed_rows(self):
        workflow = importlib.import_module("workflow_v2")
        legacy = {"schema_version": 2, "task_id": "legacy-v2", "inclusion": "excluded",
                  "exclusion_reason": "虚构排除项", "progress": dict.fromkeys(workflow.DIMENSIONS, "unknown"),
                  "context": {"question": "核对夹具", "scope": "权利要求", "instructions_version": "test"},
                  "dependencies_complete": False, "run_id": "legacy-run", "record_sha256": "a" * 64}
        self.save([legacy])
        report = reader.check(self.manifest)
        self.assertEqual(report["kind"], "v2_record_check")
        self.assertEqual(report["issues"], [])
        batch_draft = {key: legacy[key] for key in ("task_id", "run_id", "record_sha256")}
        batch_draft.update(generation=1, claims=[], sections=[])
        v1 = self.row()
        downgraded = {**legacy, **batch_draft}
        del downgraded["record_sha256"]
        for rows in ([legacy, v1], [v1, legacy], [legacy, batch_draft], [v1, batch_draft],
                     [downgraded], [{**legacy, **batch_draft}], [{**legacy, "schema": reader.BATCH_SCHEMA}]):
            with self.subTest(rows=rows):
                self.save(rows)
                with self.assertRaises(ValueError):
                    reader.check(self.manifest)

    def test_cli_exit_codes_and_utf8(self):
        self.save([self.row()])
        def run(path):
            return subprocess.run([sys.executable, str(SCRIPT), "check", str(path)], capture_output=True)
        good = run(self.manifest)
        self.assertEqual(good.returncode, 0)
        self.assertEqual(json.loads(good.stdout.decode("utf-8"))["issues"], [])
        self.source.unlink()
        self.assertEqual(run(self.manifest).returncode, 1)
        self.assertEqual(run(self.root / "不存在.jsonl").returncode, 2)


class BatchReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.input = self.root / "incoming"
        self.input.mkdir()
        self.source = self.input / "示例.XLSX"
        self.source.write_bytes(b"fixture 1")
        self.run_dir = self.root / "round-one"
        self.rows = [self.row(1), self.row(3), self.row(4, kind="design")]
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        self.parse = mocks.enter_context(patch("materials.batch_records", side_effect=self.parse_rows, create=True))
        mocks.enter_context(patch("materials.BATCH_EXTENSIONS", {".xlsx"}, create=True))
        mocks.enter_context(patch("workflow_v2.check_reading", side_effect=self.assessment, create=True))
        self.packet = mocks.enter_context(patch("dispatch_prompt.batch_packet", side_effect=self.packet_data, create=True))
        self.assess = mocks.enter_context(patch("dispatch_prompt.assess_batch", return_value={
            "formal_ready": False, "issues": ["宿主待核"],
        }, create=True))
        self.export = mocks.enter_context(patch("dispatch_prompt.export_batch", side_effect=ValueError("宿主待核"),
                                               create=True))

    @staticmethod
    def row(index, *, kind="technical"):
        version = "S" if kind == "design" else "A"
        return {"publication": f"CN999999{index:03d}{version}", "title": "同名夹具", "sheet": "第一页",
                "row": index + 1, "kind": kind, "version": version, "columns": {"claims": "L"},
                "warnings": [], "claims": f"1. 第{index}件测试权项\r\n2. 后续权项😀",
                "description": f"第{index}件描述\r\n另一个自然段。"}

    def parse_rows(self, path, *, preview=False):
        if path != self.source:
            raise ValueError("无法识别表头")
        return [{key: value for key, value in row.items()
                 if not preview or key not in {"claims", "description"}} for row in self.rows]

    @staticmethod
    def assessment(record, draft=None):
        complete = draft is not None and all(draft.get(key) == record[key] for key in (
            "task_id", "run_id", "generation", "record_sha256"))
        return {"text_complete": complete, "issues": [] if complete else ["缺权项"],
                "missing_claims": [] if complete else [2], "missing_sections": [], "figures": "pending",
                "next_entry": None if complete else {"number": 2, "start": 8, "end": 12}}

    @staticmethod
    def packet_data(record, next_entry=None):
        return {"record": record, "next_entry": next_entry}

    def cli(self, *args, code=0):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            actual = reader.main([str(arg) for arg in args])
        self.assertEqual(actual, code, stderr.getvalue() or stdout.getvalue())
        return json.loads(stderr.getvalue() if code == 2 else stdout.getvalue())

    def init_batch(self):
        return self.cli("batch-init", self.input, "--output", self.run_dir, "--question", "结构特征", "--confirmed")

    def records(self):
        return sorted((self.run_dir / "records").glob("*.json"), key=lambda path: self.read(path)["row"])

    @staticmethod
    def read(path):
        return json.loads(path.read_bytes())

    def test_preview_counts_physical_rows_before_probing_pdf_and_reports_unknown(self):
        self.rows += [self.row(index) for index in range(6, 14)]
        (self.input / "unclear.xyz").touch()
        (self.input / "CN999999100A.pdf").touch()
        with patch("materials.probe_pdf_page_count", side_effect=AssertionError("must count rows first")):
            result = self.cli("scope-preview", self.input)
        self.assertEqual(result["candidate_count"], 12)
        self.assertTrue(result["requires_confirmation"])
        self.assertEqual([item["row"] for item in result["candidates"] if "row" in item],
                         [row["row"] for row in self.rows])
        self.assertNotIn("后续权项", json.dumps(result, ensure_ascii=False))
        self.assertTrue(any("unclear.xyz" in item["path"] for item in result["notices"]))
        self.parse.assert_called_once_with(self.source, preview=True)

    def test_cli_builds_isolated_bound_records_and_rebuilds_before_dispatch(self):
        self.init_batch()
        first, second = (self.read(path) for path in self.records())
        self.assertEqual(first["claims"], self.rows[0]["claims"])
        self.assertNotEqual(first["task_id"], second["task_id"])
        self.assertEqual(len(list((self.run_dir / "design").glob("*.json"))), 1)
        report = self.cli("batch-next", self.run_dir, "--task", first["task_id"])
        self.assertEqual(report["next_entry"]["number"], 2)
        packet = self.cli("batch-packet", self.run_dir, "--task", 1)
        self.assertEqual(packet["record"]["record_sha256"], first["record_sha256"])
        data = json.dumps(packet, ensure_ascii=False)
        self.assertNotIn(str(self.source), data)
        self.assertNotIn(second["description"], data)
        self.parse.assert_called_with(self.source, preview=False)
        (self.run_dir / "drafts" / (first["task_id"] + ".json")).write_text(json.dumps(first), encoding="utf-8")
        resumed = self.cli("batch-next", self.run_dir, "--task", 1)
        self.assertIsNone(resumed["next_entry"])

    def test_record_tampering_missing_rows_and_old_export_are_blocked(self):
        self.init_batch()
        first, second = self.records()
        original = first.read_bytes()
        forged = json.loads(original)
        forged["description"] = "手填正文"
        from workflow_v2 import fingerprint  # pyright: ignore[reportMissingImports]
        forged["record_sha256"] = fingerprint({k: v for k, v in forged.items() if k != "record_sha256"})
        first.write_text(json.dumps(forged), encoding="utf-8")
        status = self.cli("batch-check", self.run_dir, code=1)
        self.assertFalse(status["formal_ready"])
        self.cli("batch-packet", self.run_dir, "--task", 1, code=2)
        first.write_bytes(original)
        second.unlink()
        target = self.root / "stage.json"
        self.cli("batch-export", self.run_dir, "--output", target, "--stage")
        self.assertEqual(self.read(target)["candidate_count"], 3)
        self.assertFalse(self.read(target)["formal_ready"])
        self.cli("batch-export", self.run_dir, "--output", self.root / "formal.json", code=2)
        self.export.assert_not_called()
        self.cli("check", self.run_dir / "batch.json", code=2)

    def test_source_changes_preserve_impact_and_require_a_new_confirmed_generation(self):
        self.init_batch()
        first, second = (self.read(path) for path in self.records())
        self.source.write_bytes(b"fixture 2")
        self.rows[1]["claims"] += "修改"
        report = self.cli("batch-check", self.run_dir, code=1)
        self.assertEqual(report["impact"]["changed"], [second["task_id"]])
        self.assertIn(first["task_id"], report["impact"]["source_only"])
        next_run = self.root / "round-two"
        self.cli("batch-init", self.input, "--output", next_run, "--previous", self.run_dir,
                 "--question", "结构特征", code=2)
        self.cli("batch-init", self.input, "--output", next_run, "--previous", self.run_dir,
                 "--question", "结构特征", "--previous-no-additions", "--confirmed")
        replacement = self.read(next_run / "records" / (second["task_id"] + ".json"))
        self.assertEqual(replacement["generation"], second["generation"] + 1)
        self.assertNotEqual(replacement["run_id"], second["run_id"])
        self.assertEqual(self.read(self.records()[1]), second)

    def test_invalid_identity_and_failed_write_cannot_publish_a_run(self):
        self.rows[1] = {**self.rows[0], "row": self.rows[1]["row"]}
        self.cli("batch-init", self.input, "--output", self.run_dir, "--question", "结构", "--confirmed", code=2)
        self.assertFalse(self.run_dir.exists())
        self.rows[1] = self.row(3)
        with patch("workflow_v2.write_new", side_effect=OSError("模拟中断")):
            self.cli("batch-init", self.input, "--output", self.run_dir, "--question", "结构", "--confirmed", code=2)
        self.assertFalse(self.run_dir.exists())
        self.init_batch()
        (self.run_dir / "complete.json").unlink()
        self.cli("batch-next", self.run_dir, code=2)
        self.cli("batch-export", self.run_dir, "--output", self.root / "result.json", "--stage", code=2)

    def test_clean_run_delegates_formal_export_without_a_host_and_refuses_links(self):
        self.init_batch()
        export = self.root / "formal.json"
        self.cli("batch-export", self.run_dir, "--output", export, code=2)
        self.assertIsNone(self.export.call_args.kwargs["host"])
        self.assertFalse(export.exists())
        record = self.records()[0]
        unrelated = self.root / "unrelated.json"
        record.rename(unrelated)
        record.symlink_to(unrelated)
        self.cli("batch-packet", self.run_dir, "--task", 1, code=2)

    def test_traditional_text_reuses_preflight_and_reports_unconverted_doc(self):
        text = self.input / "传统原件.txt"
        claims = "1. 虚构夹具包括外壳。\r\n2. 虚构夹具还包括底座。\r\n"
        text.write_bytes(("公开编号示例\r\n(10)申请公布号 CN999999808A\r\n权利要求书\r\n" + claims
                          + "说明书\r\n[0001] 本说明书描述夹具。\r\n").encode())
        (self.input / "待转.doc").write_bytes(b"synthetic old Word")
        self.init_batch()
        traditional = self.read(self.run_dir / "records" / "p-cn999999808a.json")
        self.assertTrue(traditional["claims"].endswith(claims))
        self.assertIn("[0001]", traditional["description"])
        check = self.cli("batch-check", self.run_dir, code=1)
        self.assertEqual(check["candidate_count"], 5)
        self.assertTrue(any("旧 DOC" in issue["detail"] for issue in check["issues"]))

    def test_rebuild_does_not_allow_deleted_scope_or_older_draft_to_pass(self):
        self.init_batch()
        before = self.read(self.records()[0])
        self.source.write_bytes(b"fixture with one changed position")
        self.rows[0]["row"] += 10
        other = self.root / "new-round"
        self.cli("batch-init", self.input, "--output", other, "--previous", self.run_dir,
                 "--question", "结构特征", "--previous-no-additions", "--confirmed")
        old_draft = self.root / "old-draft.json"
        old_draft.write_text(json.dumps(before), encoding="utf-8")
        checked = self.cli("batch-check", other, "--draft", old_draft)
        self.assertFalse(checked["tasks"][0]["assessment"]["text_complete"])
        self.source.unlink()
        checked = self.cli("batch-check", other, code=1)
        self.assertEqual(checked["candidate_count"], 3)
        self.assertEqual(len(checked["impact"]["removed"]), 3)
        self.cli("batch-export", other, "--output", self.root / "formal.json", "--draft", old_draft, code=2)


class BatchRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "patents.csv"
        self.run_dir = self.root / "first"
        self.workflow = importlib.import_module("workflow_v2")
        self.materials = importlib.import_module("materials")
        self.header = "publication,title,claims,description\r\n"
        self.valve = ('CN999999001A,虚构导流阀,"1. 一种导流阀，包含开有导孔的阀体，导孔接通进水腔。\r\n'
                      '2. 根据权利要求1所述的导流阀，其导孔内设有可更换的滤片。",'
                      '"技术领域\r\n本装置适用于小型供水回路。\r\n'
                      '具体实施方式\r\n滤片置于入口凹槽中，取下压环后可更换滤片。"\r\n')
        self.bracket = "CN999999002A,虚构支架,1. 一种支架，所述支架包含底座。,支架以底座支承。\r\n"
        self.source.write_bytes((self.header + self.valve + self.bracket).encode())

    def init_batch(self, output, *, previous=None, question="结构特征"):
        return reader.batch_init([self.source], output, previous=previous, question=question, confirmed=True,
                                 previous_no_additions=previous is not None)

    def test_successor_cannot_create_subdirectories_inside_previous_run(self):
        self.init_batch(self.run_dir)
        for child in (self.run_dir / "records" / "child", self.run_dir / "new" / "child"):
            with self.subTest(child=child):
                with self.assertRaisesRegex(ValueError, "旧运行"):
                    self.init_batch(child, previous=self.run_dir)
                self.assertFalse(child.exists())
        self.assertFalse((self.run_dir / "new").exists())

    def test_batch_writes_respect_physical_paths_with_missing_parents(self):
        originals = self.root / "originals"
        originals.mkdir()
        source = originals / self.source.name
        self.source.rename(source)
        paths = [originals]
        old = self.root / "old"
        aliases = [(self.root / "OLD", old), (self.root / "ORIGINALS", originals)]

        def initialize(output, *, previous=None):
            return reader.batch_init(paths, output, question="结构特征", confirmed=True, previous=previous,
                                     previous_no_additions=previous is not None)

        initialize(old)
        old_bytes = {path.relative_to(old): path.read_bytes() for path in old.rglob("*") if path.is_file()}
        old_paths = sorted(path.relative_to(old) for path in old.rglob("*"))
        source_bytes = source.read_bytes()
        with ExitStack() as stack:
            if aliases[0][0].exists():
                for alias, actual in aliases:
                    self.assertTrue(alias.samefile(actual))
            else:
                real_stat = Path.stat

                def alias_stat(path, **kwargs):
                    for alias, actual in aliases:
                        if path.parts[:len(alias.parts)] == alias.parts:
                            path = actual.joinpath(*path.parts[len(alias.parts):])
                            break
                    return real_stat(path, **kwargs)

                stack.enter_context(patch.object(Path, "stat", alias_stat))
            old_alias, originals_alias = (alias for alias, _ in aliases)
            for destination in (old_alias / "records" / "child", old_alias / "new" / "child"):
                with self.subTest(initialize=destination):
                    with self.assertRaisesRegex(ValueError, "旧运行"):
                        initialize(destination, previous=old)
                    self.assertFalse(destination.exists())
            with self.assertRaisesRegex(ValueError, "输入目录"):
                initialize(originals_alias / "new" / "child", previous=old)
            for destination in (old_alias / "records" / "out.json", old_alias / "design" / "new" / "out.json",
                                old_alias / "drafts" / "new" / "out.json", originals_alias / "new" / "out.json"):
                with self.subTest(export=destination):
                    with self.assertRaisesRegex(ValueError, "导出文件"):
                        reader.batch_export(old, destination, stage=True)
                    self.assertFalse(destination.exists())
            (old / "drafts").rmdir()
            with self.assertRaisesRegex(ValueError, "导出文件"):
                reader.batch_export(old, old_alias / "drafts" / "new" / "out.json", stage=True)
            self.assertFalse((old / "drafts").exists())
            (old / "drafts").mkdir()
        self.assertEqual(sorted(path.relative_to(old) for path in old.rglob("*")), old_paths)
        self.assertEqual({path: (old / path).read_bytes() for path in old_bytes}, old_bytes)
        self.assertEqual(list(originals.iterdir()), [source])
        self.assertEqual(source.read_bytes(), source_bytes)

        sibling = self.root / "next"
        if not old_alias.exists():
            old_alias.mkdir()
            self.assertFalse(old_alias.samefile(old))
            sibling = old_alias / "next"
        initialize(sibling, previous=old)
        self.assertTrue((sibling / "complete.json").is_file())
        stage = sibling.parent / "results" / "stage.json"
        reader.batch_export(old, stage, stage=True)
        self.assertEqual(json.loads(stage.read_bytes())["kind"], "batch_stage")

    def test_stage_export_preserves_batch_with_missing_reserved_folder(self):
        cases = (("drafts", Path("DRAFTS")), ("design", Path("reports/pending/stage.json")),
                 ("records", Path("stage.json")))
        for folder, relative_output in cases:
            with self.subTest(folder=folder):
                old = self.root / folder / "old"
                self.init_batch(old)
                (old / folder).rename(old.parent / "removed-folder")
                old_alias = old.with_name("OLD")
                if not old_alias.exists():
                    old_alias = old
                self.assertTrue(old_alias.samefile(old))
                destination = old_alias / relative_output
                before = {path: path.read_bytes() if path.is_file() else None for path in old.rglob("*")}
                source = self.source.read_bytes()

                stdout, stderr = StringIO(), StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    status = reader.main(["batch-export", str(old), "--stage", "--output", str(destination)])
                self.assertEqual(status, 2, stdout.getvalue())
                self.assertIn("批次目录之外", json.loads(stderr.getvalue())["error"])

                stdout = StringIO()
                with redirect_stdout(stdout):
                    self.assertEqual(reader.main(["batch-check", str(old)]), 1)
                check = json.loads(stdout.getvalue())
                self.assertIn({"code": "run_folder_missing", "detail": f"运行目录缺少 {folder} 文件夹"},
                              check["issues"])
                external = old.parent / "stage.json"
                reader.batch_export(old, external, stage=True)
                stage = json.loads(external.read_bytes())
                self.assertEqual(stage["kind"], "batch_stage")
                self.assertEqual(stage["issues"], check["issues"])
                self.assertFalse(destination.exists())
                self.assertEqual({path: path.read_bytes() if path.is_file() else None for path in old.rglob("*")},
                                 before)
                self.assertEqual(self.source.read_bytes(), source)

    def test_batch_output_refuses_internal_path_when_reserved_folder_is_a_file(self):
        self.init_batch(self.run_dir)
        _, ledger = reader.load_batch(self.run_dir)
        invalid_folder = self.run_dir / "design"
        invalid_folder.rmdir()
        invalid_folder.write_bytes(b"fixture")
        with self.assertRaisesRegex(ValueError, "批次目录之外"):
            reader.validate_batch_output(self.run_dir, self.run_dir / "stage.json", ledger)

    def test_complete_batch_allows_stage_export_inside_run_outside_reserved_folders(self):
        self.init_batch(self.run_dir)
        destination = self.run_dir / "reports" / "stage.json"
        reader.batch_export(self.run_dir, destination, stage=True)
        stage = json.loads(destination.read_bytes())
        self.assertEqual(stage["kind"], "batch_stage")
        self.assertEqual(stage["issues"], [])
        self.assertEqual(reader.batch_state(self.run_dir)[0]["issues"], [])

    def test_review_mode_cli_validates_registration_and_never_repicks_or_downgrades(self):
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            for args in (
                    ["--require-review", "unknown", "疑点"],
                    ["--require-review", "CN999999001A", " "],
                    ["--require-review", "CN999999001A", "核心件", "--require-review", "p-cn999999001a", "疑点"],
            ):
                self.assertEqual(reader.main(["batch-init", str(self.source), "--output", str(self.run_dir),
                                              "--question", "比较结构", "--confirmed", *args]), 2)
                self.assertFalse(self.run_dir.exists())
        init = reader.batch_init([self.source], self.run_dir, question="比较结构", confirmed=True, review_mode="economy",
                                 require_review=[("CN999999001A", "核心件")])
        self.assertEqual(init["review_plan"]["planned_count"], 1)
        initial = reader.batch_state(self.run_dir)[0]
        self.assertEqual(initial["review_plan"]["verified_count"], 0)
        self.assertEqual(initial["review_plan"], reader.batch_state(self.run_dir)[0]["review_plan"])
        output = StringIO()
        command = ["batch-review-plan", str(self.run_dir), "--require-review", "CN999999002A", "补查"]
        with redirect_stdout(output):
            self.assertEqual(reader.main(command), 0)
        preview = json.loads(output.getvalue())
        self.assertFalse(preview["review_preview"]["effective"])
        self.assertEqual(preview["review_preview"]["planned_count"], 2)
        self.assertEqual(preview["review_plan"]["planned_count"], 1)
        with self.assertRaisesRegex(ValueError, "--previous-registrations"):
            reader.batch_init([self.source], self.root / "new", question="比较结构", confirmed=True, previous=self.run_dir)
        self.source.unlink()
        unavailable = reader.batch_state(self.run_dir)[0]
        self.assertEqual(unavailable["candidate_count"], 2)
        self.assertIsNone(unavailable["review_plan"]["planned_count"])
        self.assertFalse(unavailable["review_plan"]["complete"])
        _, ledger = reader.load_batch(self.run_dir)
        del ledger["review_policy"]
        (self.run_dir / "batch.json").write_bytes(self.workflow.canonical(ledger))
        (self.run_dir / "complete.json").write_bytes(self.workflow.canonical(reader.batch_completion(ledger)))
        with self.assertRaisesRegex(ValueError, "复核策略"):
            reader.batch_state(self.run_dir)

    def draft_for_valve(self):
        record, record_path, draft, draft_path = self.save_valve_claim()
        _, _, selected, _ = reader.batch_state(self.run_dir, task=record["task_id"])
        self.assertIsNotNone(selected)
        self.assertEqual(selected["assessment"]["issues"], [])
        self.assertEqual(selected["assessment"]["missing_claims"], [2])
        return record, record_path, draft, draft_path

    def save_valve_claim(self):
        self.init_batch(self.run_dir)
        task_id = "p-cn999999001a"
        record_path = self.run_dir / "records" / (task_id + ".json")
        record = json.loads(record_path.read_bytes())
        draft = {key: record[key] for key in ("task_id", "run_id", "generation", "record_sha256")}
        draft.update(claims=[{"number": 1, "kind": "independent", "subject": "导流阀",
                              "features": "带导孔的阀体和进水腔", "relation": "阀体的孔与进水腔连通",
                              "quote": "导孔接通进水腔"}], sections=[])
        draft_path = self.run_dir / "drafts" / record_path.name
        draft_path.write_bytes(self.workflow.canonical(draft))
        return record, record_path, draft, draft_path

    def test_publication_formats_and_unknown_rows_share_preview_and_batch_identity(self):
        bracket = self.bracket
        sample = (
            bracket.replace("CN999999002A", "WO 2099/123456 A1")
            + bracket.replace("CN999999002A", "")
            + bracket.replace("CN999999002A", "XX999999002A")
            + bracket
        )
        self.source.write_bytes((self.header + sample).encode())
        preview = reader.scope_preview([self.source])
        self.assertEqual(preview["candidate_count"], 4)
        self.assertEqual([r["row"] for r in preview["candidates"]], [2, 5])
        self.assertEqual([r["row"] for r in preview["notices"]], [3, 4])
        self.assertTrue(preview["requires_confirmation"])
        result = self.init_batch(self.run_dir)
        self.assertEqual(result["candidate_count"], 4)
        self.assertTrue(result["count_known"])
        self.assertEqual(result["technical_count"], 2)
        self.assertEqual([(r["sheet"], r["row"], r["code"]) for r in result["source_issues"]],
                         [("CSV", 3, "invalid_source_row"), ("CSV", 4, "invalid_source_row")])
        report, _, selected, _ = reader.batch_state(self.run_dir, task="p-wo2099123456a1")
        self.assertEqual(selected["record"]["publication"], "WO2099123456A1")
        self.assertEqual(report["denominator"], 4)
        self.assertFalse(report["formal_ready"])
        self.source.write_bytes((self.header + sample + bracket.replace("CN999999002A", "wo2099123456a1")).encode())
        with self.assertRaisesRegex(ValueError, "重复公开号"):
            self.init_batch(self.root / "duplicate")

    def test_first_gap_uses_workbook_order_and_does_not_count_sheet_errors_as_rows(self):
        row = {**self.materials.batch_records(self.source)[0], "sheet": "B", "row": 2}
        cases = (([("Z", 99, True), ("A", 2, True)], 3, True),
                 ([("A", 2, True), ("Z", 0, False)], 2, False),
                 ([("A", 2, True)], 2, True))
        for index, (details, count, known) in enumerate(cases):
            with self.subTest(details=details):
                problems = [self.materials.BatchRowProblem(sheet, number, "虚构解析缺口", counted)
                            for sheet, number, counted in details]
                error = self.materials.BatchRowsError([row], problems)
                error.sheet_order = ["Z", "B", "A"]
                with patch("materials.batch_records", side_effect=error):
                    output = self.root / f"run-{index}"
                    initialized = self.init_batch(output)
                    self.assertEqual(initialized["candidate_count"], count)
                    self.assertEqual(initialized["count_known"], known)
                    report, _, _, _ = reader.batch_state(output)
                if len(details) > 1:
                    self.assertIsNone(report["first_gap"]["task_id"])
                    self.assertEqual(report["first_gap"]["issue"]["sheet"], "Z")
                else:
                    self.assertEqual(report["first_gap"]["task_id"], "p-cn999999001a")

    def test_bad_second_csv_row_preserves_first_and_stage_points_to_source(self):
        bad = "CN999999003A,坏行,权项,说明书,多出一列\r\n"
        self.source.write_bytes((self.header + self.bracket + bad).encode())
        preview = reader.scope_preview([self.source])
        self.assertEqual(preview["candidate_count"], 2)
        self.assertTrue(preview["count_known"])
        self.assertEqual([item["row"] for item in preview["candidates"]], [2])
        self.assertEqual(preview["notices"][0]["row"], 3)
        self.init_batch(self.run_dir)
        report, _, selected, _ = reader.batch_state(self.run_dir, task="p-cn999999002a")
        self.assertEqual(report["denominator"], 2)
        self.assertIsNotNone(selected)
        self.assertFalse(report["formal_ready"])
        # Make the only valid technical row text-complete with a real, evidence-bound draft.
        record = selected["record"]
        plan = self.workflow.reading_plan(record)
        draft = {key: record[key] for key in ("task_id", "run_id", "generation", "record_sha256")}
        draft.update(claims=[{"number": 1, "kind": "independent", "subject": "支架",
                              "features": "底座属于支架", "relation": "支架包含用于支承的底座",
                              "quote": "支架包含底座"}],
                     sections=[{"id": plan["sections"][0]["id"], "finding": "底座承担支架支承作用",
                                "quote": "支架以底座支承"}])
        (self.run_dir / "drafts" / (record["task_id"] + ".json")).write_bytes(self.workflow.canonical(draft))
        output = self.root / "stage.json"
        reader.batch_export(self.run_dir, output, stage=True)
        stage = json.loads(output.read_bytes())
        self.assertEqual(stage["text_complete_count"], 1)
        self.assertEqual(stage["denominator"], 2)
        self.assertEqual(stage["first_gap"]["issue"]["path"], str(self.source))
        self.assertEqual(stage["first_gap"]["issue"]["row"], 3)

    def test_unknown_total_keeps_known_lower_bound_and_skips_pdf_probe(self):
        row = self.materials.batch_records(self.source)[0]

        class InterruptedTable(ValueError):
            def __init__(self):
                super().__init__("余行未定")
                self.partial_rows = [row]
                self.row_issues = [{"sheet": "CSV", "row": 4, "detail": "解析中断"}]
                self.count_known = False

        with patch("materials.batch_records", side_effect=InterruptedTable()), patch(
                "materials.probe_pdf_page_count", side_effect=AssertionError("总数未定不能探页")):
            pdf = self.root / "synthetic.pdf"
            pdf.touch()
            preview = reader.scope_preview([self.source, pdf])
            self.assertFalse(preview["count_known"])
            self.assertEqual(preview["candidate_count_lower_bound"], 3)
            self.assertFalse(preview["page_probe"])
            self.assertTrue(preview["requires_confirmation"])
            initialized = self.init_batch(self.run_dir)
            self.assertFalse(initialized["count_known"])
            output = self.root / "stage.json"
            reader.batch_export(self.run_dir, output, stage=True)
        stage = json.loads(output.read_bytes())
        self.assertIsNone(stage["denominator"])
        self.assertEqual(stage["candidate_count_lower_bound"], 2)
        self.assertEqual(stage["technical_count"], 1)
        self.assertFalse(stage["formal_ready"])

    def test_unmapped_structured_container_stops_pdf_probe_even_without_known_rows(self):
        pdf = self.root / "synthetic.pdf"
        pdf.touch()
        for suffix in (".json", ".xml"):
            with self.subTest(suffix=suffix):
                source = self.root / ("unmapped" + suffix)
                source.touch()
                with patch("materials.batch_records", side_effect=ValueError("多件容器需要明确映射")), patch(
                        "materials.probe_pdf_page_count", side_effect=AssertionError("总数未定不能探页")):
                    preview = reader.scope_preview([source, pdf])
                self.assertFalse(preview["count_known"])
                self.assertFalse(preview["page_probe"])
                self.assertEqual(preview["candidate_count_lower_bound"], 1)
                self.assertEqual(preview["unknown_file_count"], 1)
                self.assertTrue(preview["requires_confirmation"])

    def test_confirmed_continuation_rebinds_real_partial_draft_and_retains_breakpoint(self):
        old, _, draft, draft_path = self.draft_for_valve()
        before, _, _, _ = reader.batch_state(self.run_dir, task=old["task_id"])
        self.source.write_bytes((self.header + self.valve + self.bracket.replace("底座", "托臂")).encode())
        new_run = self.root / "second"
        self.init_batch(new_run, previous=self.run_dir)
        after, _, selected, ledger = reader.batch_state(new_run, task=old["task_id"])
        self.assertIsNotNone(selected)
        new, carried = selected["record"], selected["draft"]
        self.assertEqual(new["generation"], old["generation"])
        self.assertNotEqual(new["source_sha256"], old["source_sha256"])
        self.assertNotEqual(new["record_sha256"], old["record_sha256"])
        self.assertEqual(ledger["question"], "结构特征")
        self.assertEqual(carried, {**draft, "run_id": new["run_id"], "record_sha256": new["record_sha256"]})
        self.assertEqual(before["first_gap"], after["first_gap"])
        self.assertEqual(json.loads(draft_path.read_bytes()), draft)
        manifest = json.loads((new_run / "batch.json").read_bytes())
        self.assertEqual(manifest["previous_run_id"], old["run_id"])
        self.assertEqual(manifest["carried_drafts"][old["task_id"]], {
            "record_sha256": old["record_sha256"], "draft_sha256": self.workflow.fingerprint(draft),
        })
        self.assertEqual({file.name for file in new_run.iterdir()}, {"batch.json", "complete.json", "records", "design", "drafts"})
        self.assertFalse(after["formal_ready"])
        _, _, rejected, _ = reader.batch_state(new_run, draft_path=draft_path)
        self.assertIsNotNone(rejected)
        self.assertEqual(rejected["assessment"]["missing_claims"], [1, 2])
        self.assertTrue(rejected["assessment"]["issues"])

    def test_continuation_refuses_tampered_record_draft_binding_and_changed_dependencies(self):
        old, record_path, draft, draft_path = self.draft_for_valve()
        for label, source, question, record_change, draft_change, generation_delta in (
            ("record", self.valve, "结构特征", {"row": 99}, {}, 0),
            ("binding", self.valve, "结构特征", {}, {"run_id": "wrong"}, 0),
            ("receipt", self.valve, "结构特征", {}, {"receipt": {"accepted": True}}, 0),
            ("position", self.bracket.replace("002A", "009A") + self.valve, "结构特征", {}, {}, 1),
            ("content", self.valve.replace("取下压环", "卸下压环"), "结构特征", {}, {}, 1),
            ("question", self.valve, "材料特征", {}, {}, 1),
        ):
            with self.subTest(label=label):
                self.source.write_bytes((self.header + source + self.bracket).encode())
                record_path.write_bytes(self.workflow.canonical({**old, **record_change}))
                draft_path.write_bytes(self.workflow.canonical({**draft, **draft_change}))
                output = self.root / label
                self.init_batch(output, previous=self.run_dir, question=question)
                self.assertFalse((output / "drafts" / draft_path.name).exists())
                new = json.loads((output / "records" / record_path.name).read_bytes())
                self.assertEqual(new["generation"], old["generation"] + generation_delta)

    def test_continuation_keeps_valid_claim_with_source_warning_or_pending_reference(self):
        cases = {
            "warning": self.valve.replace("后可更换滤片。", "后可更换滤片"),
            "reference": self.valve.replace("其导孔内设有可更换的滤片。", "其滤片也适用权利要求1所述的阀体。"),
        }
        for label, valve in cases.items():
            with self.subTest(label=label):
                self.run_dir = self.root / label
                self.source.write_bytes((self.header + valve + self.bracket).encode())
                old, _, draft, draft_path = self.save_valve_claim()
                before, _, selected, _ = reader.batch_state(self.run_dir, task=old["task_id"])
                old_issues = selected["assessment"]["issues"]
                if label == "warning":
                    self.assertTrue(any("说明书末尾不是中英文句号" in warning for warning in old["warnings"]))
                else:
                    self.assertTrue(any("被引项待核" in issue for issue in old_issues))
                self.source.write_bytes((self.header + valve + self.bracket.replace("底座", "托臂")).encode())
                output = self.root / f"{label}-next"
                self.init_batch(output, previous=self.run_dir)
                after, _, selected, _ = reader.batch_state(output, task=old["task_id"])
                self.assertEqual(after["first_gap"], before["first_gap"])
                self.assertEqual(selected["assessment"]["missing_claims"], [2])
                self.assertEqual(selected["assessment"]["issues"], old_issues)
                self.assertEqual(selected["record"]["warnings"], old["warnings"])
                for variant, change in (("quote", {"quote": "他篇支架包含底座"}),
                                        ("publication", {"features": "CN999999002A 带导孔的阀体和进水腔"})):
                    forged = {**draft, "claims": [{**draft["claims"][0], **change}]}
                    draft_path.write_bytes(self.workflow.canonical(forged))
                    rejected = self.root / f"{label}-{variant}"
                    self.init_batch(rejected, previous=self.run_dir)
                    self.assertFalse((rejected / "drafts" / draft_path.name).exists())

    def test_failed_initialization_does_not_remove_racing_files(self):
        foreign = self.run_dir / "independent.txt"

        def rival_write(*_):
            foreign.write_bytes(b"keep this")
            raise OSError("synthetic failure")

        with patch("workflow_v2.write_new", side_effect=rival_write), self.assertRaises(OSError):
            self.init_batch(self.run_dir)
        self.assertEqual(foreign.read_bytes(), b"keep this")
        self.assertFalse((self.run_dir / "complete.json").exists())

    def test_formal_export_passes_validated_run_directory_and_host(self):
        self.init_batch(self.run_dir)
        output = self.root / "formal.json"
        host = object()
        with patch("dispatch_prompt.export_batch", return_value={"kind": "test"}) as export:
            self.assertEqual(reader.batch_export(self.run_dir, output, host=host), {"kind": "test"})
            export.assert_called_once_with(self.run_dir, output, host=host)
            with self.assertRaises(ValueError):
                reader.batch_export(self.run_dir, self.run_dir / "drafts" / "formal.json", host=host)


class CardBatchIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.run_dir = self.root / "run"
        self.source = self.root / "input.csv"
        self.workflow = importlib.import_module("workflow_v2")
        self.materials = importlib.import_module("materials")
        self.dispatch = importlib.import_module("dispatch_prompt")
        self.fixture = importlib.import_module("test_workflow_v2").CardWorkflowTests()
        original = self.fixture.record()
        self.header = ["publication", "title", "claims", "description", "申请日"]
        claims = original["claims"].replace("\r\n3. ", "\r\n2. ")
        self.text = ["CN99000101A", original["title"], claims, original["description"], "2026-04-28"]
        self.save_csv([self.text])

    def save_csv(self, rows):
        with self.source.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows([self.header, *rows])

    def init_card(self, **kwargs):
        return reader.batch_init([self.source], self.run_dir, question="旁通孔机理", confirmed=True,
                                 **{"draft_mode": "card", **kwargs})

    @contextmanager
    def windows_files(self, *, birthtime_ns: int | None = 100):
        """Keep fixture I/O native while giving the reader Windows stat results."""
        creation_ns = 100 if birthtime_ns is None else birthtime_ns
        lstat_native = Path.lstat
        root = self.root

        def windows_stat(info, mode, ctime_ns):
            result = SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino, st_mode=mode,
                                     st_nlink=info.st_nlink, st_size=info.st_size, st_mtime_ns=info.st_mtime_ns,
                                     st_ctime_ns=ctime_ns, st_file_attributes=getattr(info, "st_file_attributes", 0))
            if birthtime_ns is not None:
                result.st_birthtime_ns = birthtime_ns
            return result

        def lstat(path, *args, **kwargs):
            info = lstat_native(path, *args, **kwargs)
            if path.is_relative_to(root) and stat.S_ISREG(info.st_mode):
                return windows_stat(info, info.st_mode | 0o111, creation_ns)
            return info

        class ReaderOS:
            name = "nt"

            def __getattr__(self, attribute):
                return getattr(os, attribute)

            def fstat(self, fd):
                info = os.fstat(fd)
                change_ns = creation_ns if birthtime_ns is None else 200
                return windows_stat(info, info.st_mode & ~0o111, change_ns)

        proxy = ReaderOS()
        msvcrt = SimpleNamespace(LK_LOCK=1, LK_UNLCK=0, locking=Mock())
        with (patch.object(reader, "os", proxy), patch.object(Path, "lstat", lstat),
              patch.dict(sys.modules, {"msvcrt": msvcrt})):
            yield proxy, msvcrt

    def test_windows_card_init_and_source_verification(self):
        with self.windows_files():
            with patch.object(reader, "verify_batch_sources", wraps=reader.verify_batch_sources) as verify:
                result = self.init_card()
            verify.assert_called_once()
            source_state = verify.call_args.kwargs["source_state"]
            self.assertEqual(set(source_state), {self.source})
            directory, ledger = reader.load_batch(self.run_dir)
            self.assertEqual(directory, self.run_dir)
            self.assertEqual(ledger["run_id"], result["run_id"])
            self.assertEqual(ledger["draft_mode"], "card")
            self.assertEqual([task["publication"] for task in ledger["tasks"]], [self.text[0]])
            reader.verify_batch_sources(ledger, source_state=source_state)

    def test_windows_default_slice_init_and_load(self):
        with self.windows_files():
            result = reader.batch_init([self.source], self.run_dir, question="旁通孔机理", confirmed=True)
            directory, ledger = reader.load_batch(self.run_dir)
            self.assertEqual(directory, self.run_dir)
            self.assertEqual(ledger["run_id"], result["run_id"])
            self.assertEqual(reader._batch_draft_mode(ledger), "slice")
            self.assertEqual([task["publication"] for task in ledger["tasks"]], [self.text[0]])

    def test_windows_read_rejects_identity_changes_before_read(self):
        with self.windows_files() as (proxy, _):
            with self.source.open("rb") as stream:
                opened = proxy.fstat(stream.fileno())
            changes = (
                ("inode", {"st_ino": opened.st_ino + 1}),
                ("creation time", {"st_birthtime_ns": opened.st_birthtime_ns + 1}),
                ("file type", {"st_mode": stat.S_IFDIR | stat.S_IMODE(opened.st_mode)}),
                ("write bits", {"st_mode": opened.st_mode ^ 0o222}),
                ("link count", {"st_nlink": opened.st_nlink + 1}),
            )
            for label, fields in changes:
                changed = SimpleNamespace(**(vars(opened) | fields))
                with (self.subTest(label=label), patch.object(proxy, "fstat", return_value=changed),
                      self.assertRaisesRegex(ValueError, "文件身份在读取前变化")):
                    reader._read_regular(self.source, self.materials.MAX_BATCH_BYTES)

    def test_windows_read_rejects_handle_changes_during_read(self):
        with self.windows_files() as (proxy, _):
            with self.source.open("rb") as stream:
                opened = proxy.fstat(stream.fileno())
            for field in ("st_ctime_ns", "st_mtime_ns", "st_size"):
                after = SimpleNamespace(**vars(opened))
                setattr(after, field, getattr(opened, field) + 1)
                with (self.subTest(field=field), patch.object(proxy, "fstat", side_effect=[opened, after]),
                      self.assertRaisesRegex(ValueError, "文件在读取过程中变化")):
                    reader._read_regular(self.source, self.materials.MAX_BATCH_BYTES)

    def test_windows_read_rejects_path_replacement_at_final_check(self):
        with self.windows_files() as (proxy, _), patch.object(proxy, "fstat", wraps=proxy.fstat) as fstat:
            lstat = Path.lstat

            def replaced(path, *args, **kwargs):
                info = lstat(path, *args, **kwargs)
                if path == self.source and fstat.call_count == 2:
                    return SimpleNamespace(**(vars(info) | {"st_ino": info.st_ino + 1}))
                return info

            with (patch.object(Path, "lstat", replaced),
                  self.assertRaisesRegex(ValueError, "文件在读取过程中变化")):
                reader._read_regular(self.source, self.materials.MAX_BATCH_BYTES)

    def test_windows_card_publish_rejects_csv_rewritten_with_same_stamp(self):
        original = self.source.read_bytes()
        rewritten = original.replace(b"CN99000101A", b"CN99000102A", 1)
        self.assertNotEqual(rewritten, original)
        self.assertEqual(len(rewritten), len(original))
        verify = reader.verify_batch_sources

        def rewrite_then_verify(ledger, *, source_state):
            original_digest, stamp = source_state[self.source]
            self.assertEqual(original_digest, hashlib.sha256(original).hexdigest())
            info = self.source.stat()
            self.source.write_bytes(rewritten)
            os.utime(self.source, ns=(info.st_atime_ns, info.st_mtime_ns))
            self.assertEqual(reader._regular_stamp(self.source), stamp)
            return verify(ledger, source_state=source_state)

        with (self.windows_files(), patch.object(reader, "verify_batch_sources", side_effect=rewrite_then_verify),
              self.assertRaisesRegex(ValueError, "批次原件在发布前变化")):
            self.init_card()
        self.assertFalse((self.run_dir / "complete.json").exists())

    def test_windows_lock_acquires_and_releases_existing_file(self):
        (self.root / ".reader-batch.lock").touch()
        with self.windows_files() as (_, msvcrt):
            with reader._batch_lock(self.run_dir):
                fd, _, _ = msvcrt.locking.call_args.args
                msvcrt.locking.assert_called_once_with(fd, msvcrt.LK_LOCK, 1)
            self.assertEqual(msvcrt.locking.call_args_list,
                             [call(fd, msvcrt.LK_LOCK, 1), call(fd, msvcrt.LK_UNLCK, 1)])

    def test_windows_lock_rejects_replacement_between_precheck_and_open(self):
        lock_path = self.root / ".reader-batch.lock"
        replacement = self.root / "replacement.lock"
        lock_path.write_bytes(b"A")
        replacement.write_bytes(b"B")
        info = lock_path.stat()
        os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
        native_open = Path.open

        def replace_then_open(path, *args, **kwargs):
            if path == lock_path:
                replacement.replace(path)
            return native_open(path, *args, **kwargs)

        with self.windows_files() as (_, msvcrt), patch.object(Path, "open", replace_then_open):
            with self.assertRaisesRegex(ValueError, "锁文件身份已变化"), reader._batch_lock(self.run_dir):
                self.fail("replacement lock was acquired")
            msvcrt.locking.assert_not_called()
        self.assertEqual(lock_path.read_bytes(), b"B")

    def test_windows_lock_rejects_handle_and_path_identity_mismatch(self):
        lock_path = self.root / ".reader-batch.lock"
        with self.windows_files() as (proxy, msvcrt):
            fstat = proxy.fstat

            def mismatched(fd):
                info = fstat(fd)
                info.st_ino += 1
                return info

            with (patch.object(proxy, "fstat", side_effect=mismatched),
                  self.assertRaisesRegex(ValueError, "锁文件身份已变化"), reader._batch_lock(self.run_dir)):
                self.fail("mismatched lock was acquired")
            msvcrt.locking.assert_not_called()
        self.assertTrue(lock_path.is_file())

    def test_windows_read_falls_back_to_ctime_without_birthtime(self):
        original = self.source.read_bytes()
        with self.windows_files(birthtime_ns=None) as (proxy, _):
            raw, stamp = reader._read_regular(self.source, self.materials.MAX_BATCH_BYTES)
            path_info = self.source.lstat()
            self.assertFalse(hasattr(path_info, "st_birthtime_ns"))
            self.assertEqual(raw, original)
            self.assertEqual(stamp[-1], path_info.st_ctime_ns)
            with self.source.open("rb") as stream:
                opened = proxy.fstat(stream.fileno())
            opened.st_ctime_ns += 1
            with (patch.object(proxy, "fstat", return_value=opened),
                  self.assertRaisesRegex(ValueError, "文件身份在读取前变化")):
                reader._read_regular(self.source, self.materials.MAX_BATCH_BYTES)

    def test_windows_read_preserves_zero_birthtime(self):
        original = self.source.read_bytes()
        with self.windows_files(birthtime_ns=0):
            raw, stamp = reader._read_regular(self.source, self.materials.MAX_BATCH_BYTES)
            self.assertEqual(raw, original)
            self.assertEqual(stamp[-1], 0)

    def test_posix_stamp_preserves_ctime_and_execute_bits(self):
        with self.windows_files() as (proxy, _), patch.object(proxy, "name", "posix"):
            info = self.source.lstat()
            expected = (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
                        info.st_mtime_ns, info.st_ctime_ns)
            self.assertEqual(reader._file_stamp(info), expected)
            for field, changed_value in (("st_ctime_ns", info.st_ctime_ns + 1), ("st_mode", info.st_mode ^ 0o111)):
                with self.subTest(field=field):
                    changed = SimpleNamespace(**(vars(info) | {field: changed_value}))
                    self.assertNotEqual(reader._file_stamp(changed), expected)

    def cmd(self, command, *args, source=True, **kwargs):
        suffix = ["--source", self.source] if source else []
        return subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPT), command, str(self.run_dir),
                               *map(str, (*args, *suffix))], capture_output=True, text=True, timeout=30,
                              check=False, **kwargs)

    def card(self, task_id="p-cn99000101a"):
        record = self.workflow.read_json(self.run_dir / "records" / (task_id + ".json"))
        plan = self.workflow.card_reading_plan(record)
        draft = self.fixture.card(record, plan)
        for section in draft["section_notes"]:
            if section["section_id"] == "S_IMPL#1":
                section["summary"] = "导流槽由涡旋座约束"
            elif section["section_id"] == "S_IMPL#2":
                section["summary"] = "入口压力保持时出口压降随阀体状态改变"
        draft["embodiments_and_tail"]["summary"] = "末段记录入口压力和出口压降的测量条件"
        return draft

    def competing_commands(self, left, right):
        barrier = self.root / "process-barrier"
        barrier.mkdir()
        worker = dedent("""
            import sys
            import time
            from contextlib import contextmanager
            from pathlib import Path

            scripts, root, slot, *arguments = sys.argv[1:]
            sys.path.insert(0, scripts)
            import reader_tools

            barrier = Path(root)
            lock = reader_tools._batch_lock

            @contextmanager
            def synchronized(directory):
                (barrier / ("ready-" + slot)).touch(exist_ok=False)
                deadline = time.monotonic() + 10
                while not (barrier / "go").exists():
                    if time.monotonic() >= deadline:
                        raise RuntimeError("timed out at the process barrier")
                    time.sleep(0.005)
                (barrier / ("attempt-" + slot)).touch(exist_ok=False)
                with lock(directory):
                    yield

            reader_tools._batch_lock = synchronized
            sys.exit(reader_tools.main(arguments))
        """)
        base = [sys.executable, "-B", "-X", "utf8", "-c", worker, str(SCRIPT.parent), str(barrier)]

        def wait_for_pair(prefix):
            deadline = time.monotonic() + 10
            while not all((barrier / (prefix + slot)).exists() for slot in ("0", "1")):
                self.assertLess(time.monotonic(), deadline, f"both children must reach the {prefix} barrier")
                time.sleep(0.005)

        with ExitStack() as children:
            with reader._batch_lock(self.run_dir):
                processes = [
                    children.enter_context(subprocess.Popen([*base, str(slot), *map(str, args)],
                                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE))
                    for slot, args in enumerate((left, right))
                ]
                wait_for_pair("ready-")
                (barrier / "go").touch(exist_ok=False)
                wait_for_pair("attempt-")
                self.assertTrue(all(process.poll() is None for process in processes))
            outputs = [process.communicate(timeout=15) for process in processes]
            results = [process.returncode for process in processes]
            self.assertEqual(sorted(results), [0, 2], outputs)
            return results.index(0)

    def report_files(self, item, saved, appendix):
        external_codes = {"verify_evidence_claim", "verify_empty_claim_stub", "selected_review_item"}
        roles = {
            risk["risk_id"]: "coordinator_backcheck" if risk["code"] in external_codes else "self_check"
            for risk in saved["risk_signals"]
        }
        roles.update({row["id"]: "self_check" for row in item["source_defects"]})
        status, _, _, _ = reader.batch_state(self.run_dir, sources=[self.source])
        task_id = item["task_id"]
        if status["review_plan"]["tasks"][task_id]["selected"] is True:
            roles[f"RS-{task_id}-selected_review_item"] = "coordinator_backcheck"
        dispositions = self.root / "dispositions.json"
        dispositions.write_bytes(self.workflow.canonical([
            {"task_id": task_id, "risk_id": risk, "record_sha256": item["draft"]["record_sha256"],
             "draft_sha256": saved["draft_sha256"], "reviewer_role": role, "checked_loc": "说明书 S_IMPL#2",
             "outcome": "resolved", "limit_note": ""}
            for risk, role in roles.items()
        ]))
        report = self.root / "report.md"
        report.write_text("CN99000101A F01 柔性膜片推动节流滑块关闭旁通孔。\n\n"
                          + appendix.rstrip("\n") + "\n\n## 《核查范围附注》\n本地逐件精读 1 件。\n图件未核，无宿主隔离凭证。\n"
                          + f"自查 {list(roles.values()).count('self_check')}，"
                          + f"主控回查 {list(roles.values()).count('coordinator_backcheck')}，独立复核 0。\nformal_ready: false\n",
                          encoding="utf-8")
        return report, dispositions

    def test_slice_bytes_match_baseline_with_nonempty_filing_date(self):
        self.source.write_bytes(("publication,title,claims,description,申请日\n"
                                 "CN99000101A,折叠机构,1. 一种机构,机构包含支架。,2026-04-28\n").encode())
        for schema, record_hash, byte_hash, packet_hash in (
            (reader.LEGACY_BATCH_SCHEMA, "e4ed052668cc36f4d0ae0ecb3c59e047a572ec75e83016e81cade29063a34edb",
             "3ff88c42b871941b09b2a5102f3f17990686812347969689f319313f74978f83",
             "5dc68d37598a9a5e4a080548d7947c9adcf9bbc76c02bffd3f7d3dd45da7f4c4"),
            (reader.BATCH_SCHEMA, "8a6382bf66fb2024dcae9313ba04a4811f775b756856de070817f17840c6553d",
             "b20f85b39fb4d0e1668479d288786d14961785543969c3d1cc98aecf2f02ad39",
             "01a99f20e91762bcbcd2daa8588147f3ec76e0b52526fed3406b477e98f5cb41"),
        ):
            with self.subTest(schema=schema):
                ledger, records = reader.build_batch([self.source], "c" * 32, schema=schema)
                task, = ledger["tasks"]
                record, = records.values()
                self.assertNotIn("biblio", record)
                self.assertEqual(task["content_sha256"],
                                 "966b446565a14e7742e556c1adf9b401b4c223334fd047670b973a3359eb39a3")
                self.assertEqual(task["record_sha256"], record_hash)
                self.assertEqual(hashlib.sha256(self.workflow.canonical(record) + b"\n").hexdigest(), byte_hash)
                packet = self.dispatch.batch_packet(record)
                self.assertEqual(hashlib.sha256(self.workflow.canonical(packet) + b"\n").hexdigest(), packet_hash)

    def test_xlsx_resume_after_fifty_and_batched_sync(self):
        fixture = importlib.import_module("test_render_pages").BatchRecordsTests()
        fixture.root = self.root
        rows = [[f"CN9900{number:04d}A", *self.text[1:]] for number in range(1, 201)]
        self.source = fixture.card_xlsx([("虚构清单", [self.header, *rows])])
        writer = self.workflow.write_new
        before = {}

        def interrupted(path, raw, **options):
            writer(path, raw, **options)
            if path.parent.name == "records":
                self.assertEqual(options, {"sync": False})
                before[path] = path.read_bytes()
                if len(before) == 50:
                    raise OSError("模拟进程中断")
            else:
                self.assertEqual(options, {})

        with patch.object(self.workflow, "write_new", side_effect=interrupted), self.assertRaises(OSError):
            self.init_card()
        self.assertEqual(len(before), 50)
        self.assertFalse((self.run_dir / "complete.json").exists())
        with self.assertRaises(ValueError):
            self.init_card()
        with (patch.object(self.materials, "batch_records_extended",
                           wraps=self.materials.batch_records_extended) as parse,
              patch("os.fsync", wraps=os.fsync) as sync):
            result = self.init_card(resume_init=True)
        self.assertEqual(parse.call_count, 1)
        self.assertEqual(sync.call_count, 4 if os.name == "posix" else 1)
        self.assertEqual(result["technical_count"], 200)
        self.assertEqual({path.name for path in self.run_dir.iterdir()},
                         {"batch.json", "complete.json", "records", "design", "drafts"})
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertEqual(len(list((self.run_dir / "records").iterdir())), 200)
        with (patch.object(reader, "_read_regular", wraps=reader._read_regular) as reads,
              patch.object(self.materials, "batch_records_extended", wraps=self.materials.batch_records_extended) as parse,
              redirect_stdout(StringIO())):
            self.assertEqual(reader.main(["batch-packet", str(self.run_dir), "--task", "p-cn99000050a",
                                         "--source", str(self.source)]), 0)
        self.assertEqual(parse.call_count, 1)
        self.assertEqual([call.args[0].name for call in reads.call_args_list
                          if call.args[0].parent.name in {"records", "drafts"}], ["p-cn99000050a.json"])
        with self.assertRaises(ValueError):
            self.init_card(resume_init=True)

    def test_resume_refuses_unknown_corrupted_and_changed_inputs(self):
        writer = self.workflow.write_new

        def stop(path, raw, **options):
            if path.name == "complete.json":
                raise OSError("模拟提交前中断")
            writer(path, raw, **options)

        with patch.object(self.workflow, "write_new", side_effect=stop), self.assertRaises(OSError):
            self.init_card()
        record, = (self.run_dir / "records").iterdir()
        original = record.read_bytes()
        for path, data in ((self.run_dir / "drafts" / ".reader-detached", b"orphan"),
                           (record, original + b" "),
                           (self.source, self.source.read_bytes() + b"\r\n")):
            saved = path.read_bytes() if path.exists() else None
            with self.subTest(name=path.name):
                path.write_bytes(data)
                with self.assertRaises(ValueError):
                    self.init_card(resume_init=True)
                self.assertEqual(path.read_bytes(), data)
                self.assertFalse((self.run_dir / "complete.json").exists())
                if saved is None:
                    path.unlink()
                else:
                    path.write_bytes(saved)

    def test_two_initialization_resume_processes_commit_once(self):
        writer = self.workflow.write_new

        def interrupt(path, raw, **kwargs):
            if path.name == "complete.json":
                raise OSError("模拟中断")
            writer(path, raw, **kwargs)

        with patch.object(self.workflow, "write_new", side_effect=interrupt), self.assertRaises(OSError):
            self.init_card()
        before = self.workflow.read_json(self.run_dir / "batch.json")
        command = ("batch-init", self.source, "--output", self.run_dir, "--draft-mode", "card",
                   "--confirmed", "--question", "旁通孔机理", "--resume-init")
        self.competing_commands(command, command)
        _, after = reader.load_batch(self.run_dir)
        self.assertEqual(after, before)
        self.assertEqual({entry.name for entry in self.run_dir.iterdir()},
                         {"batch.json", "complete.json", "records", "design", "drafts"})

    def test_first_save_competing_different_cards_is_exclusive(self):
        self.init_card()
        draft = self.card()
        task = draft["task_id"]
        inputs = [self.root / "first.json", self.root / "second.json"]
        for path, problem in zip(inputs, ("入口压力使旁通孔泄漏", "旁通孔泄漏影响阀体进水稳定性")):
            path.write_bytes(self.workflow.canonical({**draft, "problem": problem}))
        base = ("batch-save", self.run_dir, "--source", self.source, "--task", task, "--input")
        winner = self.competing_commands((*base, inputs[0]), (*base, inputs[1]))
        self.assertEqual((self.run_dir / "drafts" / (task + ".json")).read_bytes(), inputs[winner].read_bytes() + b"\n")

    def test_saved_fact_retirement_survives_multiple_cli_revisions(self):
        self.init_card()
        original = self.card()
        task = original["task_id"]
        candidate = self.root / "revision.json"
        candidate.write_bytes(self.workflow.canonical(original))
        first = self.cmd("batch-save", "--task", task, "--input", candidate)
        self.assertEqual(first.returncode, 0, first.stderr)
        revision = self.card()
        revision["facts"][0]["fact_id"] = "F02"
        version = json.loads(first.stdout)["draft_sha256"]
        candidate.write_bytes(self.workflow.canonical(revision))
        result = self.cmd("batch-save", "--task", task, "--input", candidate, "--expected-draft-sha256", version)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        revision["retired_fact_ids"] = [
            {key: original["facts"][0][key] for key in ("fact_id", "loc", "quote_span")}
        ]
        candidate.write_bytes(self.workflow.canonical(revision))
        revised = self.cmd("batch-save", "--task", task, "--input", candidate, "--expected-draft-sha256", version)
        self.assertEqual(revised.returncode, 0, revised.stdout + revised.stderr)
        version = json.loads(revised.stdout)["draft_sha256"]
        saved = (self.run_dir / "drafts" / f"{task}.json").read_bytes()
        revision["facts"][0]["fact_id"] = "F01"
        candidate.write_bytes(self.workflow.canonical(revision))
        result = self.cmd("batch-save", "--task", task, "--input", candidate, "--expected-draft-sha256", version)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("退役", result.stdout)
        self.assertEqual((self.run_dir / "drafts" / f"{task}.json").read_bytes(), saved)

    def test_card_bibliography_suspects_project_values_without_coordinates(self):
        fixture = importlib.import_module("test_render_pages").BatchRecordsTests()
        fixture.root = self.root
        self.source = fixture.card_xlsx([("仅用于来源的表名", [self.header, [*self.text[:-1], ("n", "00061")]])])
        self.init_card()
        result = self.cmd("batch-packet", "--task", "p-cn99000101a")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        suspect, = payload["biblio_suspects"]
        self.assertEqual(set(suspect), {"field", "raw_value", "suspect_reason"})
        self.assertEqual((suspect["field"], suspect["raw_value"]), ("filing_date", "00061"))
        self.assertNotIn("仅用于来源的表名", result.stdout)
        self.assertNotIn(str(self.root), result.stdout)

    def test_card_initialization_lists_versionless_hk_wo_as_pending(self):
        self.save_csv([self.text, ["HK99000101", *self.text[1:]], ["WO2099000101", *self.text[1:]]])
        card = self.init_card()
        self.assertEqual((card["technical_count"], card["candidate_count"]), (1, 3))
        self.assertTrue(all("缺明确公开版次" in issue["detail"] for issue in card["source_issues"]))
        self.assertEqual(len(card["source_issues"]), 2)
        slice_result = reader.batch_init([self.source], self.root / "slice", question="旁通孔机理", confirmed=True)
        self.assertEqual(slice_result["technical_count"], 3)
        self.assertEqual(slice_result["source_issues"], [])

    def test_scope_and_packet_reuse(self):
        other = ["CN99000102A", *self.text[1:]]
        self.save_csv([self.text, other])
        initialized = self.init_card()
        task_id = "p-cn99000101a"
        wrong = self.cmd("batch-packet", "--task", task_id, "--anchor-sha256", "0" * 64, source=False)
        self.assertEqual(wrong.returncode, 2)
        self.assertEqual(self.cmd("batch-packet", "--task", task_id, source=False).returncode, 2)
        anchor = initialized["init_anchor_sha256"]
        packet = self.cmd("batch-packet", "--task", task_id, "--anchor-sha256", anchor, source=False)
        self.assertEqual(packet.returncode, 0, packet.stderr)
        payload = json.loads(packet.stdout)
        self.assertEqual(payload["record"]["biblio"]["filing_date"], "2026-04-28")
        for key in ("sheet", "row", "source", "biblio_meta"):
            self.assertNotIn(key, payload["record"])
        self.assertNotIn(other[0], packet.stdout)
        with (patch.object(self.materials, "batch_records_extended", wraps=self.materials.batch_records_extended) as parse,
              patch.object(reader, "_read_regular", wraps=reader._read_regular) as reads,
              redirect_stdout(StringIO())):
            self.assertEqual(reader.main(["batch-packet", str(self.run_dir), "--tasks",
                                         f"{task_id},p-cn99000102a", "--source", str(self.source)]), 0)
        self.assertEqual(parse.call_count, 1)
        records = [call.args[0] for call in reads.call_args_list if call.args[0].parent.name == "records"]
        self.assertEqual(len(records), 2)
        with (patch.object(self.materials, "batch_records_extended", side_effect=AssertionError("unexpected parse")),
              self.assertRaises(reader.CardRunError)):
            reader.batch_overview(self.run_dir, anchor_sha256="0" * 64)

        manifest = self.run_dir / "batch.json"
        completion = self.run_dir / "complete.json"
        path = self.run_dir / "records" / (task_id + ".json")
        saved = {file: file.read_bytes() for file in (manifest, completion, path)}
        ledger = self.workflow.read_json(manifest)
        alternate = self.workflow.read_json(path)
        alternate["title"] = "虚构备用标题"
        alternate.pop("record_sha256")
        alternate["record_sha256"] = self.workflow.fingerprint(alternate)
        ledger["tasks"][0]["record_sha256"] = alternate["record_sha256"]
        path.write_bytes(self.workflow.canonical(alternate) + b"\n")
        manifest.write_bytes(self.workflow.canonical(ledger) + b"\n")
        completion.write_bytes(self.workflow.canonical(reader.batch_completion(ledger)) + b"\n")
        self.assertEqual(self.cmd("batch-packet", "--task", task_id).returncode, 2)
        for file, raw in saved.items():
            file.write_bytes(raw)

        ledger = self.workflow.read_json(manifest)
        ledger["tasks"] = ledger["tasks"][:1]
        manifest.write_bytes(self.workflow.canonical(ledger) + b"\n")
        completion.write_bytes(self.workflow.canonical(reader.batch_completion(ledger)) + b"\n")
        (self.run_dir / "records/p-cn99000102a.json").unlink()
        result = self.cmd("batch-packet", "--task", task_id)
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("impact", json.loads(result.stderr))

    def test_overview_navigates_past_affected_seventeenth_item(self):
        rows = [[f"CN9900{number:04d}A", *self.text[1:]] for number in range(1, 19)]
        rows[16][2] = rows[16][2].replace("\r\n2. ", "\r\n3. ")
        self.save_csv(rows)
        self.init_card()
        for row in rows[:16]:
            task = "p-" + row[0].lower()
            draft = self.card(task)
            raw = self.workflow.canonical(draft) + b"\n"
            (self.run_dir / "drafts" / (task + ".json")).write_bytes(raw)
        report = reader.batch_overview(self.run_dir, sources=[self.source], offset=16, limit=1)
        self.assertEqual(report["candidate_count"], 18)
        self.assertEqual(report["first_gap"]["task_id"], "p-cn99000017a")
        self.assertEqual(report["next_actionable_task"], "p-cn99000018a")
        self.assertEqual(report["next_offset"], 17)
        self.assertEqual(report["rows"][0][1], "p-cn99000017a")
        done = self.card("p-cn99000017a")
        path = self.root / "affected-card.json"
        path.write_bytes(self.workflow.canonical(done))
        result = self.cmd("batch-save", "--task", done["task_id"], "--input", path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        updated = reader.batch_overview(self.run_dir, sources=[self.source], offset=16, limit=1)
        self.assertEqual(updated["rows"][0][6], "C")
        self.assertEqual(updated["first_gap"]["task_id"], "p-cn99000017a")
        self.assertEqual(updated["next_actionable_task"], "p-cn99000018a")

    def test_previous_card_rebinds_only_confirmed_unchanged_card(self):
        initialized = self.init_card()
        candidate = self.root / "draft.json"
        draft = self.card()
        candidate.write_bytes(self.workflow.canonical(draft))
        saved = self.cmd("batch-save", "--task", draft["task_id"], "--input", candidate)
        self.assertEqual(saved.returncode, 0, saved.stdout + saved.stderr)
        base = {"previous": self.run_dir, "question": "旁通孔机理", "confirmed": True}
        with self.assertRaisesRegex(ValueError, "--source"):
            reader.batch_init([self.source], self.root / "rejected", **base)
        self.assertFalse((self.root / "rejected").exists())
        next_dir = self.root / "same"
        reader.batch_init([self.source], next_dir, previous_anchor_sha256=initialized["init_anchor_sha256"], **base)
        ledger = self.workflow.read_json(next_dir / "batch.json")
        updated = self.workflow.read_json(next_dir / "drafts" / (draft["task_id"] + ".json"))
        self.assertEqual(ledger["draft_mode"], "card")
        self.assertEqual(updated["run_id"], ledger["run_id"])
        self.assertEqual(updated["generation"], draft["generation"])
        self.assertEqual(ledger["carried_drafts"][draft["task_id"]]["draft_sha256"], self.workflow.fingerprint(draft))
        self.assertNotEqual(updated["record_sha256"], draft["record_sha256"])
        self.assertEqual(updated["facts"], draft["facts"])
        cross_dir = self.root / "cross"
        reader.batch_init([self.source], cross_dir, draft_mode="slice", previous_sources=[self.source], **base)
        self.assertEqual(list((cross_dir / "drafts").iterdir()), [])
        self.assertNotIn("draft_mode", self.workflow.read_json(cross_dir / "batch.json"))

    def test_concurrent_save_uses_compare_and_replace_and_strict_json(self):
        self.init_card()
        draft = self.card()
        task = draft["task_id"]
        candidate = self.root / "draft.json"
        candidate.write_bytes(self.workflow.canonical(draft))
        first = self.cmd("batch-save", "--task", task, "--input", candidate)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        sha = json.loads(first.stdout)["draft_sha256"]
        second = self.cmd("batch-save", "--task", task, "--input", "-", input=candidate.read_text(encoding="utf-8"))
        self.assertTrue(json.loads(second.stdout)["idempotent"])
        candidates = [self.root / "a.json", self.root / "b.json"]
        for path, value in zip(candidates, ["入口压力使旁通孔泄漏", "旁通孔泄漏影响阀体进水稳定性"]):
            path.write_bytes(self.workflow.canonical({**draft, "problem": value}))
        base = [sys.executable, "-B", str(SCRIPT), "batch-save", str(self.run_dir), "--source", str(self.source),
                "--task", task, "--expected-draft-sha256", sha, "--input"]
        with (subprocess.Popen([*base, str(candidates[0])], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as left,
              subprocess.Popen([*base, str(candidates[1])], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as right):
            settled = [process.communicate(timeout=20) for process in (left, right)]
            self.assertEqual(sorted([left.returncode, right.returncode]), [0, 2], settled)
            winner = candidates[0] if left.returncode == 0 else candidates[1]
        stored = self.run_dir / "drafts" / (task + ".json")
        self.assertEqual(stored.read_bytes(), winner.read_bytes() + b"\n")
        for raw in (b"\xff", b'{"x":1,"x":2}', b'{"x":"\\ud800"}', b'{"x":"\\u0000"}', b'{"x":1e999}',
                    b"[" * 70 + b"0" + b"]" * 70):
            candidate.write_bytes(raw)
            self.assertEqual(self.cmd("batch-save", "--task", task, "--input", candidate).returncode, 2)
        self.assertEqual(stored.read_bytes(), winner.read_bytes() + b"\n")

    def test_fixed_sample_requires_review_even_when_card_has_no_risk(self):
        self.text[2] = ("1. 一种闭环阀，包括阀体和柔性膜片，膜片不连接回流阀。\r\n"
                        "2. 一种备用闭环阀，包括阀芯，只连接旁通孔。")
        self.save_csv([self.text])
        initialized = self.init_card()
        task = "p-cn99000101a"
        sampled = initialized["review_plan"]["tasks"][task]
        self.assertTrue(sampled["selected"])
        self.assertTrue(sampled["sampled"])
        self.assertFalse(sampled["mandatory"])
        card = self.card()
        card["embodiments_and_tail"]["summary"] = "末段记载出口压降随测试条件改变"
        card["claim_notes"][1].update(features="阀芯", relation="阀芯与旁通孔之间存在直接连接")
        card["facts"][0].update(loc="权利要求1", statement="膜片与回流阀隔离",
                                **self.fixture.entry_quote(self.text[2], "膜片不连接回流阀"))
        packet = self.root / "candidate.json"
        packet.write_bytes(self.workflow.canonical(card))
        stored = self.cmd("batch-save", "--task", task, "--input", packet)
        self.assertEqual(stored.returncode, 0, stored.stdout + stored.stderr)
        saved = json.loads(stored.stdout)
        self.assertEqual(saved["risk_signals"], [])
        appendix = self.cmd("batch-pack", "--emit-appendix")
        self.assertEqual(appendix.returncode, 0, appendix.stderr)
        report = self.root / "report.md"
        note = ("## 《核查范围附注》\n本地逐件精读 1 件。\n图件未核，无宿主隔离凭证。\n"
                "自查 0，主控回查 {backchecks}，独立复核 0。\nformal_ready: false\n")
        body = "CN99000101A F01 膜片与回流阀隔离以避免支路反向连通。\n\n" + appendix.stdout + "\n"
        report.write_text(body + note.format(backchecks=0), encoding="utf-8")
        receipt = self.root / "approved.json"
        args = ("--report", report, "--write-receipt", receipt)
        risk = f"RS-{task}-selected_review_item"
        missing = self.cmd("batch-verify-report", *args)
        self.assertEqual(missing.returncode, 1, missing.stdout + missing.stderr)
        self.assertTrue(any(risk in issue for issue in json.loads(missing.stdout)["blocking_issues"]))
        self.assertFalse(receipt.exists())
        dispositions = self.root / "dispositions.json"
        row = {"task_id": task, "risk_id": risk, "record_sha256": card["record_sha256"], "draft_sha256": saved["draft_sha256"],
               "reviewer_role": "self_check", "checked_loc": "权利要求1及正文", "outcome": "resolved", "limit_note": ""}
        dispositions.write_bytes(self.workflow.canonical([row]))
        alone = self.cmd("batch-verify-report", *args, "--dispositions", dispositions)
        self.assertEqual(alone.returncode, 1, alone.stdout + alone.stderr)
        self.assertIn(f"入选抽审须主控回查或独立复核 [{task}/{risk}]", json.loads(alone.stdout)["blocking_issues"])
        self.assertFalse(receipt.exists())
        dispositions.write_bytes(self.workflow.canonical([dict(row, reviewer_role="coordinator_backcheck")]))
        report.write_text(body + note.format(backchecks=1), encoding="utf-8")
        signed = self.cmd("batch-verify-report", *args, "--dispositions", dispositions)
        self.assertEqual(signed.returncode, 0, signed.stdout + signed.stderr)
        self.assertEqual(self.workflow.read_json(receipt)["role_counts"]["coordinator_backcheck"], 1)

    def test_mandatory_source_review_requires_its_own_disposition(self):
        self.text[2] += "\r\n3."
        self.save_csv([self.text])
        report, dispositions, options, _ = self.ready_receipt(review_mode="economy")
        task = "p-cn99000101a"
        status, _, _, _ = reader.batch_state(self.run_dir, sources=[self.source])
        selection = status["review_plan"]["tasks"][task]
        self.assertTrue(selection["mandatory"])
        self.assertTrue(selection["selected"])
        self.assertFalse(selection["sampled"])
        risk = f"RS-{task}-selected_review_item"
        rows = self.workflow.read_json(dispositions)
        self.assertEqual(sum(row["risk_id"] == risk for row in rows), 1)
        count = sum(row["reviewer_role"] == "coordinator_backcheck" for row in rows)
        report.write_text(report.read_text(encoding="utf-8").replace(f"主控回查 {count}", f"主控回查 {count - 1}"),
                          encoding="utf-8")
        dispositions.write_bytes(self.workflow.canonical([row for row in rows if row["risk_id"] != risk]))
        verdict = reader.batch_verify_report(self.run_dir, report, **options)
        self.assertEqual(verdict["exit_code"], 1, verdict)
        self.assertTrue(any(risk in issue for issue in verdict["blocking_issues"]))
        self.assertFalse(any("verify_empty_claim_stub" in issue for issue in verdict["blocking_issues"]))

    def test_local_report_receipt_and_stage_closure(self):
        self.save_csv([self.text, ["CN99000201S", "虚构外观", "", "", "2026-04-28"]])
        initialized = self.init_card()
        task = "p-cn99000101a"
        candidate = self.root / "draft.json"
        candidate.write_bytes(self.workflow.canonical(self.card()))
        saved = self.cmd("batch-save", "--task", task, "--input", candidate)
        self.assertEqual(saved.returncode, 0, saved.stdout + saved.stderr)
        stage_path = self.root / "stage.json"
        stage = self.cmd("batch-export", "--stage", "--output", stage_path)
        self.assertEqual(stage.returncode, 0, stage.stderr)
        stage_payload = self.workflow.read_json(stage_path)
        self.assertTrue(stage_payload["card_notes"][task]["section_notes"])
        self.assertEqual(stage_payload["unread_tasks"], [])
        pack = self.cmd("batch-pack", "--tasks", "p-cn99000201s," + task)
        self.assertEqual(pack.returncode, 0, pack.stderr)
        packed = json.loads(pack.stdout)
        self.assertEqual([row["task_id"] for row in packed["items"]], [task, "p-cn99000201s"])
        self.assertNotIn("description", packed["items"][0])
        self.assertEqual(packed["items"][0]["fact_ids"], ["F01"])
        appendix = self.cmd("batch-pack", "--emit-appendix")
        self.assertEqual(appendix.returncode, 0, appendix.stderr)
        report, dispositions = self.report_files(packed["items"][0], json.loads(saved.stdout), appendix.stdout)
        receipt = self.root / "receipt.json"
        args = ("--report", report, "--dispositions", dispositions)
        verify = self.cmd("batch-verify-report", *args, "--write-receipt", receipt, "--require-body-all-tech")
        self.assertEqual(verify.returncode, 0, verify.stdout + verify.stderr)
        self.assertEqual(self.workflow.read_json(receipt)["scope_anchor_status"], "current_sources_only")
        self.assertEqual(self.cmd("batch-verify-receipt", *args, "--receipt", receipt).returncode, 0)
        anchored = self.cmd("batch-verify-report", *args, "--anchor-sha256", initialized["init_anchor_sha256"])
        self.assertEqual(json.loads(anchored.stdout)["scope_anchor_status"], "externally_pinned")
        self.assertEqual(self.cmd("batch-verify-report", *args, "--write-receipt", self.run_dir / "receipt.json").returncode, 2)
        original = self.source.read_bytes()
        lock = reader._batch_lock

        @contextmanager
        def changed_at_lock(directory):
            with lock(directory):
                self.source.write_bytes(original + b"\r\n")
                yield

        second_receipt = self.root / "interrupted-receipt.json"
        with patch.object(reader, "_batch_lock", changed_at_lock), self.assertRaises(reader.CardRunError):
            reader.batch_verify_report(self.run_dir, report, sources=[self.source], dispositions=dispositions,
                                       write_receipt=second_receipt)
        self.assertFalse(second_receipt.exists())
        self.source.write_bytes(original)
        previous_bytes = dispositions.read_bytes()
        dispositions.write_bytes(previous_bytes + b"\n")
        self.assertEqual(self.cmd("batch-verify-receipt", *args, "--receipt", receipt).returncode, 1)
        dispositions.write_bytes(previous_bytes)
        with report.open("ab") as stream:
            stream.write(b"\n")
        self.assertEqual(self.cmd("batch-verify-receipt", *args, "--receipt", receipt).returncode, 1)
        for artifact in (packed, self.workflow.read_json(receipt), self.card(),
                         reader.batch_overview(self.run_dir, sources=[self.source])):
            self.assertTrue(reader._is_batch_artifact(artifact))
        self.assertFalse(reader._is_batch_artifact({"format": "card", "extension": "legacy"}))

    def ready_receipt(self, **init_options):
        self.init_card(**init_options)
        draft = self.card()
        path = self.root / "draft.json"
        path.write_bytes(self.workflow.canonical(draft))
        source_args = {"sources": [self.source]}
        task = draft["task_id"]
        saved = reader.batch_save(self.run_dir, task, path, **source_args)
        packed = reader.batch_pack(self.run_dir, tasks=task, **source_args)["items"][0]
        appendix = reader.batch_pack(self.run_dir, emit_appendix=True, **source_args)
        report, dispositions = self.report_files(packed, saved, appendix)
        options = {"dispositions": dispositions, **source_args}
        self.assertTrue(reader.batch_verify_report(self.run_dir, report, **options)["can_issue"])
        return report, dispositions, options, self.run_dir / "drafts" / f"{task}.json"

    def test_receipt_checks_source_at_publication_and_rechecks_after_commit(self):
        report, dispositions, options, _ = self.ready_receipt()
        original = self.source.read_bytes()
        sync = os.fsync

        def change_while_staging(fd):
            sync(fd)
            self.source.write_bytes(original + b"\r\n")

        receipt = self.root / "out" / "receipt.json"
        with patch("os.fsync", change_while_staging), self.assertRaisesRegex(reader.CardRunError, "原件"):
            reader.batch_verify_report(self.run_dir, report, write_receipt=receipt, **options)
        self.assertFalse(receipt.exists())
        self.source.write_bytes(original)
        writer = self.workflow.write_new

        def change_after_publication(target, raw, **kwargs):
            writer(target, raw, **kwargs)
            self.source.write_bytes(original + b"\r\n")

        with patch.object(self.workflow, "write_new", change_after_publication):
            verdict = reader.batch_verify_report(self.run_dir, report, write_receipt=receipt, **options)
        self.assertTrue(receipt.exists())
        self.assertTrue(verdict["committed_unverified_stale"])
        self.assertEqual(verdict["exit_code"], 2)
        self.assertFalse(verdict["can_issue"])
        self.assertIn("原件", verdict["blocking_issues"][-1])
        self.assertEqual(self.cmd("batch-verify-receipt", "--report", report, "--receipt", receipt,
                                  "--dispositions", dispositions).returncode, 2)

    def test_receipt_fences_late_interleaved_dependency_changes(self):
        report, dispositions, options, draft = self.ready_receipt()
        batch = self.run_dir / "batch.json"
        cases = (
            (False, dispositions, report),
            (True, dispositions, report),
            (True, report, draft),
            (True, report, batch),
        )
        capture = reader._capture_and_verify_receipt_deps
        read = reader._read_regular

        def check_interleave(after_write, trigger_path, edited_path, receipt):
            in_phase = False
            changed = False
            original = edited_path.read_bytes()

            def observe_phase(*args, **kwargs):
                nonlocal in_phase
                in_phase = (kwargs.get("committed") is not None) == after_write
                try:
                    return capture(*args, **kwargs)
                finally:
                    in_phase = False

            def interleave(path, limit):
                nonlocal changed
                if in_phase and not changed and path == trigger_path:
                    edited_path.write_bytes(original + b"\n")
                    changed = True
                return read(path, limit)

            with (patch.object(reader, "_capture_and_verify_receipt_deps", observe_phase),
                  patch.object(reader, "_read_regular", interleave)):
                if after_write:
                    result = reader.batch_verify_report(self.run_dir, report, write_receipt=receipt, **options)
                    self.assertEqual(result["exit_code"], 2, result)
                    self.assertTrue(result["committed_unverified_stale"])
                    self.assertIn(str(edited_path), result["changed_paths"])
                else:
                    with self.assertRaises(reader.ReceiptDependenciesChanged) as error:
                        reader.batch_verify_report(self.run_dir, report, write_receipt=receipt, **options)
                    self.assertIn(str(edited_path), error.exception.changed_paths)
            self.assertTrue(changed)
            self.assertEqual(receipt.exists(), after_write)
            edited_path.write_bytes(original)

        for index, (after_write, trigger_path, edited_path) in enumerate(cases):
            with self.subTest(after_write=after_write, trigger=trigger_path.name, changed=edited_path.name):
                check_interleave(after_write, trigger_path, edited_path, self.root / f"interleaved-{index}.json")


if __name__ == "__main__":
    unittest.main()
