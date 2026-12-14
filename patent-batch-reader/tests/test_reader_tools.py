"""Synthetic record regression tests; not a patent comprehension benchmark."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reader_tools.py"
spec = importlib.util.spec_from_file_location("reader_tools", SCRIPT)
reader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reader)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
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


if __name__ == "__main__":
    unittest.main()
