"""One-task dispatch packets and the executable fictional evaluation fixture."""
import csv
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from importlib import import_module
from pathlib import Path
from unittest.mock import create_autospec, patch

SKILL = Path(__file__).resolve().parents[1]
READER = SKILL / "scripts/reader_tools.py"
EVAL = SKILL / "examples/eval-cases"
sys.path.insert(0, str(SKILL / "scripts"))
from dispatch_prompt import build_dispatch_prompt
from materials import preflight
from workflow_v2 import checkpoint, fingerprint

dispatch = import_module("dispatch_prompt")
reader = import_module("reader_tools")
workflow = import_module("workflow_v2")


class DispatchPromptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.manifest = self.root / "manifest.jsonl"
        self.source = self.root / "本篇.txt"
        self.source.write_bytes("虚构材料：本篇阀片。".encode())
        self.analysis = self.root / "analysis.md"
        self.analysis.write_bytes(b"private prior conclusion")
        source_sha = self.sha(self.source)
        context = {"question": "本篇问题", "scope": "给出的材料", "instructions_version": "test"}
        self.row = {
            "schema_version": 2, "task_id": "本篇", "inclusion": "included",
            "document_id": "教学-本篇", "context": context, "author": "synthetic-reader",
            "dependencies_complete": True, "progress": {"text": "partial", "figures": "pending",
                "analysis": "draft", "self_review": "pending", "independent_review": "pending"},
            "analysis": {"path": self.analysis.name, "sha256": self.sha(self.analysis),
                         "context_sha256": fingerprint(context), "source_sha256": {"s1": source_sha}},
            "sources": [{"source_id": "s1", "path": self.source.name, "sha256": source_sha}],
            "blockers": [{"id": "missing-fig", "reason": "图2未取得"}],
        }
        self.save()

    @staticmethod
    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def save(self, *neighbors):
        data = "\r\n".join(json.dumps(row, ensure_ascii=False) for row in (self.row, *neighbors))
        self.manifest.write_bytes(b"\xef\xbb\xbf" + (data + "\r\n").encode())

    def run_reader(self, *args):
        return subprocess.run([sys.executable, "-B", "-X", "utf8", str(READER), *map(str, args)],
                              check=False, capture_output=True, encoding="utf-8")

    def save_checkpoint(self):
        state = self.root / "state.json"
        state.write_text(json.dumps({
            "position": {"source_id": "s1", "locator": "段落1"},
            "next_entry": {"source_id": "s1", "locator": "段落2"},
            "read_ranges": [], "terms": ["旧分析结论不得传递"],
            "conditions": [], "claim_example_links": [], "conflicts": [], "open_questions": [],
        }, ensure_ascii=False), encoding="utf-8")
        return Path(checkpoint(self.manifest, self.row["task_id"], state, self.root / "cp")["path"])

    def test_multitask_packet_never_opens_or_exports_neighbor_and_old_analysis(self):
        neighbor = {"task_id": "另一篇", "publication_id": "NEIGHBOR-999",
                    "context": {"question": "相邻问题", "task_id": "本篇"},
                    "sources": [{"source_id": "neighbor", "path": "adjacent-private.pdf"}]}
        self.row["context"]["unrelated_notes"] = "discarded context extension"
        self.row["sources"][0]["legacy_summary"] = "discarded source extension"
        self.save(neighbor)
        topics = self.root / "topics.jsonl"
        topics.write_bytes(b"private topic")
        original_open = Path.open

        def guarded(file, *args, **kwargs):
            self.assertIn(file, (self.source, self.manifest))
            return original_open(file, *args, **kwargs)

        with patch.object(Path, "open", autospec=True, side_effect=guarded):
            output = build_dispatch_prompt(self.manifest, "本篇", "initial")
        encoded = json.dumps(output, ensure_ascii=False)
        for text in ("另一篇", "NEIGHBOR-999", "相邻问题", "adjacent-private.pdf", "private topic",
                     "private prior conclusion", self.analysis.name,
                     "discarded context extension", "discarded source extension"):
            self.assertNotIn(text, encoded)
        self.assertEqual(output["mode"], "initial")
        self.assertNotIn("spawn_agent", encoded)
        self.assertTrue(output["isolation_requirement"]["required"])
        self.assertIn("无历史", output["isolation_requirement"]["host_instruction"])
        self.assertIn("只读本篇，不再派发", output["prompt_text"])
        self.assertIn("图2未取得", output["prompt_text"])
        self.assertIn("SKILL.md", output["prompt_text"])
        self.assertNotIn("resume", output)

    def test_escaped_id_and_duplicate_or_ambiguous_id(self):
        target = json.dumps(self.row, ensure_ascii=False).replace('"task_id"', r'"task\u005fid"', 1)
        path = self.manifest
        untouched = '{"task_id":"陌生任务","context":{"task_id":"本篇","value":["a\\\\b","\\"task_id\\""]}}'
        # Non-target rows are not passed through a full JSON decoder.
        bad_other = '{"context":{not valid json},"task_id":"无需解码"}'
        path.write_text(untouched + "\n" + bad_other + "\n" + target + "\n", encoding="utf-8")
        self.assertEqual(build_dispatch_prompt(path, "本篇", "initial")["task_id"], "本篇")
        for listing in (target + "\n" + target, target[:-1] + ', "task_id": "其他"}'):
            path.write_text(listing, encoding="utf-8")
            outcome = build_dispatch_prompt(path, "本篇", "initial")
            self.assertIn("重复或有歧义", outcome["issues"][0]["detail"])

    def test_missing_or_excluded_task_has_structured_issue(self):
        self.row["inclusion"] = "excluded"
        self.save()
        for task, why in (("本篇", "included"), ("不存在", "没有目标")):
            with self.subTest(task=task):
                run = self.run_reader("dispatch-prompt", self.manifest, task)
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertEqual(run.stdout, "")
                packet = json.loads(run.stderr)
                self.assertIn(why, packet["issues"][0]["detail"])
                self.assertNotIn("prompt_text", packet)

    def test_source_changes_and_analysis_alias_are_rejected(self):
        self.source.write_bytes(b"altered")
        packet = build_dispatch_prompt(self.manifest, "本篇", "initial")
        self.assertIn("指纹有变", packet["issues"][0]["detail"])
        self.row["sources"][0]["path"] = self.analysis.name
        self.row["sources"][0]["sha256"] = self.sha(self.analysis)
        self.save()
        self.assertIn("旧分析", build_dispatch_prompt(self.manifest, "本篇", "initial")["issues"][0]["detail"])

    def test_legacy_dispatch_blocks_parent_table_and_unrelated_text_root(self):
        for name in ("parent.XLSX", "parent.ndjson", "unrelated.txt"):
            with self.subTest(name=name):
                parent = self.root / name
                parent.write_bytes(b"other records")
                self.row["sources"][1:] = [{"source_id": "other", "path": name, "sha256": self.sha(parent)}]
                self.save()
                packet = build_dispatch_prompt(self.manifest, "本篇", "initial")
                self.assertEqual(packet["kind"], "dispatch_prompt_error")
                self.assertNotIn(name, json.dumps(packet))

    def test_fresh_and_stale_resume_do_not_load_analysis_or_old_conclusions(self):
        saved = self.save_checkpoint()
        self.analysis.unlink()
        fresh = self.run_reader("dispatch-prompt", self.manifest, "本篇", "--mode", "resume", "--checkpoint", saved)
        self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
        packet = json.loads(fresh.stdout)
        self.assertFalse(packet["resume"]["stale"])
        self.assertFalse(packet["resume"]["analysis_bytes_checked"])
        self.assertIn("段落2", packet["prompt_text"])
        self.assertNotIn("旧分析结论不得传递", fresh.stdout)

        self.row["context"]["question"] = "范围改动后的问题"
        self.save()
        stale = self.run_reader("dispatch-prompt", self.manifest, "本篇", "--mode", "resume", "--checkpoint", saved)
        self.assertEqual(stale.returncode, 0, stale.stdout + stale.stderr)
        packet = json.loads(stale.stdout)
        self.assertTrue(packet["resume"]["stale"])
        self.assertEqual(packet["resume"]["changed_bindings"], ["context_sha256"])
        self.assertNotIn("段落2", stale.stdout)
        self.assertIn("先回核当前原文", packet["prompt_text"])

    def test_checkpoint_mode_and_identity_validation(self):
        saved = self.save_checkpoint()
        for mode, input_path in (("initial", saved), ("resume", None)):
            self.assertIn("--checkpoint", build_dispatch_prompt(self.manifest, "本篇", mode, input_path)["issues"][0]["detail"])
        tampered = saved.with_name("not-immutable.json")
        tampered.write_bytes(saved.read_bytes())
        packet = build_dispatch_prompt(self.manifest, "本篇", "resume", tampered)
        self.assertIn("content fingerprint", packet["issues"][0]["detail"])

        malformed = self.root / "malformed.json"
        malformed.write_text("[]", encoding="utf-8")
        packet = build_dispatch_prompt(self.manifest, "本篇", "resume", malformed)
        self.assertIn("JSON 对象", packet["issues"][0]["detail"])

        checkpoint_data = json.loads(saved.read_bytes())
        checkpoint_data["bindings"] = []
        bad_bindings = self.root / (fingerprint(checkpoint_data) + ".json")
        bad_bindings.write_text(json.dumps(checkpoint_data), encoding="utf-8")
        packet = build_dispatch_prompt(self.manifest, "本篇", "resume", bad_bindings)
        self.assertIn("checkpoint bindings", packet["issues"][0]["detail"])

    def test_preflight_binds_only_to_target_sources_and_detects_damaged_files(self):
        neighbor = self.root / "neighbor.txt"
        neighbor.write_bytes(b"unrelated teaching text")
        mine = Path(preflight(self.source, self.root / "cache")["cache_directory"])
        other = Path(preflight(neighbor, self.root / "cache")["cache_directory"])
        packet = build_dispatch_prompt(self.manifest, "本篇", "initial", preflight_dir=mine)
        self.assertEqual({Path(p).name for p in packet["allowed_inputs"]["preflight"]["files"]}, {"locator.json", "text.txt"})
        packet = build_dispatch_prompt(self.manifest, "本篇", "initial", preflight_dir=other)
        self.assertIn("须绑定本篇", packet["issues"][0]["detail"])
        (mine / "text.txt").write_bytes(b"not original cache")
        packet = build_dispatch_prompt(self.manifest, "本篇", "initial", preflight_dir=mine)
        self.assertIn("指纹有变", packet["issues"][0]["detail"])


    def test_task_type_initial_resume_and_specialty_binding(self):
        for kind, guideline in [("general", None), ("drafting", "drafting-study.md"),
                                ("design-invalidity", "design-invalidity-study.md")]:
            with self.subTest(kind=kind):
                result = batch_reader(self, "dispatch-prompt", self.manifest, "本篇", "--task-type", kind)
                self.assertEqual(result.returncode, 0, result.stderr)
                packet = json.loads(result.stdout)
                self.assertEqual(packet["task_type"], kind)
                paths = {Path(path).name for path in packet["allowed_inputs"]["guidelines"]}
                self.assertTrue({"SKILL.md", "reading-method.md", "records.md"}.issubset(paths))
                if guideline:
                    self.assertIn(guideline, paths)
                if kind == "design-invalidity":
                    self.assertIn("不套技术权项或六类技术事实", packet["prompt_text"])
        saved = self.save_checkpoint()
        design = batch_reader(self, "dispatch-prompt", self.manifest, "本篇", "--mode", "resume",
                                 "--checkpoint", saved, "--task-type", "design-invalidity")
        self.assertEqual(design.returncode, 0, design.stderr)
        self.assertEqual(json.loads(design.stdout)["resume"]["changed_bindings"], ["specialty"])
        guide = SKILL / "references/design-invalidity-study.md"
        with patch.object(Path, "read_bytes", autospec=True) as read:
            original = guide.read_text(encoding="utf-8").encode()
            read.side_effect = lambda path: original if path == guide else self.fail("unexpected content read")
            from workflow_v2 import specialty_binding
            first = specialty_binding("design-invalidity")
            original += b"\nnew instructions"
            self.assertNotEqual(first, specialty_binding("design-invalidity"))

    def test_bad_cli_missing_inputs_and_explicit_null_parents(self):
        for args in [(self.root / "absent.jsonl", "本篇"), (self.manifest, "本篇", "--task-type", "bogus"),
                     (self.manifest, "本篇", "--mode", "resume"),
                     (self.manifest, "本篇", "--mode", "resume", "--checkpoint", self.root / "missing.json")]:
            with self.subTest(args=args):
                result = batch_reader(self, "dispatch-prompt", *args)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertTrue(json.loads(result.stderr))
                self.assertEqual(result.stdout, "")
        self.row["sources"][0]["derived_from"] = None
        self.save()
        result = batch_reader(self, "dispatch-prompt", self.manifest, "本篇")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("derived_from", json.loads(result.stdout)["allowed_inputs"]["sources"][0])


class BatchDispatchTests(unittest.TestCase):
    def setUp(self):
        self.record = {
            "task_id": "teaching-valve", "run_id": "teaching-run", "generation": 1,
            "source_sha256": fingerprint("table bytes"), "publication": "TEACHING-A1",
            "title": "阀片", "sheet": "samples", "row": 2, "version": "A1",
            "kind": "technical", "columns": {"claims": "L", "description": "M"},
            "warnings": ["长路径及另一篇 PRIVATE-NEIGHBOR"],
            "claims": "1. 一种装置，阀座连接阀片。", "description": "阀片翻转时打开出口。\r\n",
            "original_path": "/private/PRIVATE-WORKBOOK.xlsx",
        }
        self.record["record_sha256"] = fingerprint(self.record)
        self.binding = {key: self.record[key] for key in ("task_id", "run_id", "generation",
                                                        "source_sha256", "record_sha256")}
        self.claim = {"number": 1, "start": 0, "end": len(self.record["claims"])}
        self.section = {"id": "s1", "start": 0, "end": len(self.record["description"])}
        self.plan = {"claims": [self.claim], "sections": [self.section], "issues": ["PRIVATE-PLAN-ISSUE"]}
        self.assessment = {"text_complete": True, "issues": [], "missing_claims": [],
                           "missing_sections": [], "next_entry": None, "figures": "pending"}
        self.draft = {key: self.binding[key] for key in ("task_id", "run_id", "generation", "record_sha256")}
        self.draft.update(claims=[{"number": 1, "kind": "independent", "subject": "装置",
                                  "features": "阀座和阀片", "relation": "阀座连接阀片", "quote": "阀座连接阀片"}],
                          sections=[{"id": "s1", "finding": "阀片翻转打开出口", "quote": "阀片翻转时打开出口"}])
        self.items = [{"record": self.record, "draft": self.draft, "assessment": {"formal_ready": True}}]
        reading_check = patch.object(dispatch.workflow_v2, "check_reading", create=True, return_value=self.assessment)
        reading_plan = patch.object(dispatch.workflow_v2, "reading_plan", create=True, return_value=self.plan)
        self.check = reading_check.start()
        self.addCleanup(reading_check.stop)
        reading_plan.start()
        self.addCleanup(reading_plan.stop)

    @staticmethod
    def snapshot_for(record, draft, next_entry=None):
        binding = {key: record[key] for key in dispatch.BATCH_BINDING}
        task_id = binding["task_id"]
        reader_model = {"model": "teaching-reader", "effort": "high"}
        reviewer_model = {"model": "teaching-reviewer", "effort": "high"}
        controller_model = {"model": "teaching-controller", "effort": "xhigh"}
        isolation = {"no_history": True, "single_material": True, "tool_scope_verified": True,
                     "probe_sha256": fingerprint("observed synthetic denial")}
        draft_sha = fingerprint(draft)
        controller_session = "controller-session"
        packet_sha = fingerprint(dispatch.batch_packet(record))
        reader = {**binding, "draft_sha256": draft_sha, "session_id": f"reader-{task_id}",
                  "host_run_id": f"reader-run-{task_id}", "parent_session_id": controller_session,
                  "dispatch_id": f"reading-{task_id}", "runtime": {"source": "admitted", **reader_model},
                  "isolation": isolation, "next_entry": next_entry, "finished": 2,
                  "packet_sha256": fingerprint(dispatch.batch_packet(record, next_entry))}
        review = {**binding, "draft_sha256": draft_sha, "session_id": f"reviewer-{task_id}",
                  "host_run_id": f"reviewer-run-{task_id}", "parent_session_id": controller_session,
                  "dispatch_id": f"reviewing-{task_id}", "runtime": {"source": "admitted", **reviewer_model},
                  "isolation": isolation.copy(), "blind_finished": 1, "draft_opened": 3,
                  "finished": 4, "passed": True, "blind_sha256": fingerprint("original-first notes"),
                  "blind_packet_sha256": packet_sha, "result_sha256": fingerprint("review output")}
        controller = {"run_id": binding["run_id"], "session_id": controller_session,
                      "runtime": {"source": "admitted", **controller_model}, "finished": 5,
                      "checks": [{"task_id": task_id, "draft_sha256": draft_sha,
                                  "review_sha256": fingerprint(review), "finding": "连接关系与原文一致",
                                  "evidence": {"field": "claims", "start": 0, "end": len(record["claims"]),
                                               "quote": record["claims"]}}],
                      "comparisons": []}
        scope = {"run_id": binding["run_id"], "question": "虚构的阀片问题", "tasks": [binding], "excluded": [],
                 "roles": {"reader": reader_model, "reviewer": reviewer_model,
                           "controller": {**controller_model, "session_id": controller_session}},
                 "comparisons": []}
        controller["scope_sha256"] = fingerprint(scope)
        return {"protocol_version": 1, "scope": scope, "readers": [reader], "reviews": [review],
                "controller": controller, "published": False}

    def snapshot(self, record=None, draft=None):
        return self.snapshot_for(self.record if record is None else record, self.draft if draft is None else draft)

    def host(self, snapshot):
        host = create_autospec(dispatch.BatchHost, instance=True)
        host.verified_batch.return_value = snapshot
        return host

    def test_packet_projects_only_this_record_and_canonical_resume_span(self):
        entry = {"kind": "section", **self.section, "reason": "PRIVATE-NEIGHBOR"}
        packet = dispatch.batch_packet(self.record, entry)
        rendered = json.dumps(packet, ensure_ascii=False)
        for hidden in ("PRIVATE-", "samples", "original_path", "warnings"):
            self.assertNotIn(hidden, rendered)
        self.assertEqual(packet["record"]["description"], self.record["description"])
        self.assertEqual(packet["next_entry"], {"kind": "section", **self.section})
        with self.assertRaises(ValueError):
            dispatch.batch_packet(self.record, {**entry, "start": 999})

    def test_assessment_recomputes_coverage_and_requires_an_injected_host(self):
        fake_host = {"passed": True}
        for host in (None, fake_host):
            with self.subTest(host=host):
                self.assertFalse(dispatch.assess_batch(self.items, host=host)["formal_ready"])
        self.check.assert_called_with(self.record, self.draft)
        host = self.host(self.snapshot())
        self.check.return_value = {**self.assessment, "text_complete": False, "missing_sections": ["s1"],
                                   "next_entry": {"kind": "section", **self.section}}
        result = dispatch.assess_batch(self.items, host=host)
        self.assertFalse(result["formal_ready"])
        self.assertEqual(result["next_entry"]["id"], "s1")

    def test_host_snapshot_requires_current_bindings_and_distinct_verified_roles(self):
        mutations = (
            ("scope", "tasks", []),
            ("readers", "generation", True),
            ("readers", "generation", 2),
            ("readers", "packet_sha256", fingerprint("other input")),
            ("readers", "parent_session_id", "unrelated-controller"),
            ("readers", "host_run_id", f"reviewer-run-{self.binding['task_id']}"),
            ("readers", "isolation", {"no_history": True}),
            ("readers", "runtime", {"source": "configured", "model": "teaching-reader", "effort": "high"}),
            ("reviews", "session_id", f"reader-{self.binding['task_id']}"),
            ("reviews", "blind_finished", 3),
            ("reviews", "blind_packet_sha256", fingerprint("other blind input")),
            ("reviews", "draft_sha256", fingerprint("stale draft")),
            ("controller", "checks", []),
            ("controller", "session_id", f"reviewer-{self.binding['task_id']}"),
            ("controller", "scope_sha256", fingerprint("wrong scope")),
        )
        for group, key, value in mutations:
            with self.subTest(group=group, key=key, value=value):
                snapshot = self.snapshot()
                target = snapshot[group]
                (target[0] if isinstance(target, list) else target)[key] = value
                self.assertFalse(dispatch.assess_batch(self.items, host=self.host(snapshot))["formal_ready"])
        for key, value in (("reviews", []), ("published", True), ("protocol_version", True)):
            snapshot = self.snapshot()
            snapshot[key] = value
            self.assertFalse(dispatch.assess_batch(self.items, host=self.host(snapshot))["formal_ready"])
        self.assertFalse(dispatch.assess_batch([*self.items, *deepcopy(self.items)],
                                               host=self.host(self.snapshot()))["formal_ready"])

    def test_comparison_uses_the_correct_two_originals_and_distinct_reader_sessions(self):
        other = {**self.record, "task_id": "teaching-stop", "publication": "TEACHING-B1",
                 "claims": self.record["claims"].replace("连接", "靠近"), "row": 3}
        del other["record_sha256"]
        other["record_sha256"] = fingerprint(other)
        other_draft = {**self.draft, **{key: other[key] for key in dispatch.DRAFT_BINDING},
                       "claims": [dict(self.draft["claims"][0], relation="阀座靠近阀片", quote="阀座靠近阀片")]}
        items = [*self.items, {"record": other, "draft": other_draft}]
        snapshot, second = self.snapshot(), self.snapshot(other, other_draft)
        for key in ("readers", "reviews"):
            snapshot[key] += second[key]
        scope, controller = snapshot["scope"], snapshot["controller"]
        scope["tasks"] += second["scope"]["tasks"]
        controller["checks"] += second["controller"]["checks"]
        left, right = self.record["task_id"], other["task_id"]
        scope["comparisons"] = [[left, right]]
        controller["scope_sha256"] = fingerprint(scope)
        host = self.host(snapshot)
        self.assertFalse(dispatch.assess_batch(items, host=host)["formal_ready"])
        left_evidence, right_evidence = (check["evidence"] for check in controller["checks"])
        controller["comparisons"] = [{"left": left, "right": right, "finding": "区别是连接与靠近",
                                      "left_evidence": left_evidence, "right_evidence": left_evidence}]
        self.assertFalse(dispatch.assess_batch(items, host=host)["formal_ready"])
        controller["comparisons"][0]["right_evidence"] = right_evidence
        accepted = dispatch.assess_batch(items, host=host)
        self.assertTrue(accepted["formal_ready"], accepted)
        left_text, right_text = self.record["claims"], other["claims"]
        for entry, key, source in (
                (controller["checks"][0], "evidence", left_text),
                (controller["comparisons"][0], "left_evidence", left_text),
                (controller["comparisons"][0], "right_evidence", right_text)):
            valid = entry[key]
            for quote in ("。", "1."):
                with self.subTest(key=key, quote=quote):
                    start = source.index(quote)
                    entry[key] = {"field": "claims", "start": start, "end": start + len(quote), "quote": quote}
                    result = dispatch.assess_batch(items, host=host)
                    self.assertFalse(result["formal_ready"], result)
            entry[key] = valid
        snapshot["readers"][1]["session_id"] = snapshot["readers"][0]["session_id"]
        self.assertFalse(dispatch.assess_batch(items, host=host)["formal_ready"])


class MixedBatchIntegrationTests(unittest.TestCase):
    question = "虚构阀片打开出口的过程"
    technical = ("CN999999101A", "虚构阀片装置", "1. 一种开关，阀座连接阀片。", "阀片翻转时打开出口")
    design = ("CN999999102S", "虚构旋钮外观", "", "")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "fictional.csv"
        self.run_dir = self.root / "fictional-run"

    def cli(self, *args, code=0):
        run = subprocess.run([sys.executable, "-B", "-X", "utf8", str(READER), *map(str, args)],
                             cwd=self.root, capture_output=True, encoding="utf-8", check=False)
        self.assertEqual(run.returncode, code, run.stderr or run.stdout)
        return json.loads(run.stderr if code == 2 else run.stdout)

    def init_run(self, *rows, options=()):
        with self.source.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["publication", "title", "claims", "description"])
            writer.writerows(rows)
        self.cli("batch-init", self.source.name, "--output", self.run_dir.name, "--confirmed",
                 "--question", self.question, *options)

    def mixed_records(self):
        self.init_run(self.technical, self.design)
        record_paths = [next((self.run_dir / directory).glob("*.json")) for directory in ("records", "design")]
        return [json.loads(path.read_bytes()) for path in record_paths]

    def test_card_never_enters_host_protocols(self):
        self.init_run(("CN99000101A", *self.technical[1:]), options=("--draft-mode", "card"))
        directory, ledger = reader.load_batch(self.run_dir)
        record = json.loads(next((directory / "records").iterdir()).read_bytes())
        host = create_autospec(dispatch.ReviewBatchHost, instance=True)
        output = self.root / "report.json"
        for call in (
            lambda: reader.batch_state(directory, host=host),
            lambda: reader.batch_export(directory, output, host=host),
            lambda: reader.batch_export(directory, output, stage=True, host=host),
            lambda: dispatch.export_batch(directory, output, host=host),
            lambda: dispatch.propose_review_registration(directory, record["task_id"], "核对", host=host, ordered_at=3),
            lambda: dispatch.directory_review_snapshot(host, ledger, ledger["review_policy"]),
            lambda: dispatch._assess_directory([], host, ledger, {}, complete=True, allow_receipts=True),
            lambda: dispatch._verify_batch_snapshot({}, {record["task_id"]: {"record": record}}, ledger["run_id"]),
            lambda: dispatch.batch_packet(record),
        ):
            with self.subTest(call=call), self.assertRaisesRegex(ValueError, "card"):
                call()
        self.assertEqual(host.mock_calls, [])
        host.verified_batch.assert_not_called()
        self.assertFalse(output.exists())

    def write_draft(self, record, *, partial=False):
        draft = {key: record[key] for key in dispatch.DRAFT_BINDING}
        draft.update(claims=[{"number": 1, "kind": "independent", "subject": "开关组件",
                              "features": "阀座及可动阀片", "relation": "阀片保持在阀座处", "quote": "阀座连接阀片"}],
                     sections=[])
        if not partial:
            section_id = workflow.reading_plan(record)["sections"][0]["id"]
            draft["sections"].append({"id": section_id, "finding": "翻转阀片形成排出通道", "quote": "阀片翻转时打开出口"})
        path = self.run_dir / "drafts" / (record["task_id"] + ".json")
        path.write_text(json.dumps(draft), encoding="utf-8")
        return draft

    def approved(self, record, design, draft, next_entry):
        snapshot = BatchDispatchTests.snapshot_for(record, draft, next_entry)
        scope = snapshot["scope"]
        scope["question"] = self.question
        scope["excluded"] = [{**{key: design[key] for key in (*dispatch.BATCH_BINDING, "publication", "kind", "version")},
                              "reason": "虚构外观另列，技术批读不纳入"}]
        if record.get("review_protocol") == 2:
            self.add_protocol_two(snapshot, [record], [draft])
        snapshot["controller"]["scope_sha256"] = fingerprint(scope)
        return snapshot

    def add_protocol_two(self, snapshot, records, drafts):
        _, ledger = reader.load_batch(self.run_dir)
        snapshot["protocol_version"] = 2
        scope, controller = snapshot["scope"], snapshot["controller"]
        status, _, _, current = reader.batch_state(self.run_dir)
        self.assertEqual(current["tasks"], ledger["tasks"])
        plan = status["review_plan"]
        chosen = sorted(key for key, row in plan["tasks"].items() if row["selected"])
        scope["review"] = {"policy": ledger["review_policy"], "selected_task_ids": chosen,
                           "registrations": {"run_id": ledger["run_id"],
                                             "manifest_sha256": fingerprint(ledger), "revision": 0, "additions": []}}
        by_id = {draft["task_id"]: draft for draft in drafts}
        for row in scope["tasks"]:
            row["draft_sha256"] = fingerprint(by_id[row["task_id"]])
        reviews = {row["task_id"]: row for row in snapshot["reviews"] if row["task_id"] in chosen}
        checks = {row["task_id"]: row for row in controller["checks"]}
        for index, (record, receipt) in enumerate(zip(records, snapshot["readers"])):
            offset = index * 10
            task_id = record["task_id"]
            receipt.update(started=offset + 1, finished=offset + 2)
            receipt["isolation"]["no_tools"] = True
            check = checks[task_id]
            check.update(checked=offset + 7, reader_sha256=fingerprint(receipt))
            if task_id in reviews:
                review = reviews[task_id]
                review.update(started=offset + 3, blind_finished=offset + 4, draft_opened=offset + 5, finished=offset + 6)
                review["isolation"]["no_tools"] = True
                check["review_sha256"] = fingerprint(review)
            else:
                check.pop("review_sha256")
        snapshot["reviews"] = list(reviews.values())
        controller.update(finished=len(records) * 10, scope_sha256=fingerprint(scope))

    def economy_snapshot(self, count=3):
        return self.review_snapshot(count, options=("--review-mode", "economy"))

    def review_snapshot(self, count, *, options=()):
        clean = (*self.technical[1:-1], self.technical[-1] + "。")
        self.init_run(*((f"CN999999{100 + index:03d}A", *clean) for index in range(1, count + 1)), options=options)
        _, items, _, _ = reader.batch_state(self.run_dir)
        records = [item["record"] for item in items]
        drafts = [self.write_draft(record) for record in records]
        snapshot, *others = [BatchDispatchTests.snapshot_for(record, draft) for record, draft in zip(records, drafts)]
        snapshot["scope"]["question"] = self.question
        for other in others:
            for key in ("readers", "reviews"):
                snapshot[key].extend(other[key])
            snapshot["scope"]["tasks"].extend(other["scope"]["tasks"])
            snapshot["controller"]["checks"].extend(other["controller"]["checks"])
        self.add_protocol_two(snapshot, records, drafts)
        host = create_autospec(dispatch.ReviewBatchHost, instance=True)
        host.verified_batch.return_value = snapshot
        return host, snapshot, records

    def test_explicit_saved_draft_preserves_standard_sample_and_host_additions(self):
        host, snapshot, records = self.review_snapshot(11)
        baseline = reader.batch_state(self.run_dir, host=host)[0]
        self.assertTrue(baseline["formal_ready"], baseline["formal_issues"])
        plan = baseline["review_plan"]
        sampled = {task_id for task_id, row in plan["tasks"].items() if row["sampled"]}
        self.assertEqual(len(sampled), 2)
        self.assertEqual(plan["planned_count"], 2)

        draft_path = self.run_dir / "drafts" / f"{records[0]['task_id']}.json"

        def explicit_plan():
            result = reader.batch_state(self.run_dir, host=host, draft_path=draft_path)[0]
            shown = result["review_plan"]
            self.assertFalse(result["formal_ready"])
            self.assertEqual(shown["host_status"], "unverified")
            self.assertEqual((shown["initial_read_verified_count"], shown["verified_count"],
                              shown["controller_checked_count"]), (0, 0, 0))
            return shown

        def assert_plan(shown, count):
            self.assertTrue(shown["complete"])
            self.assertEqual(shown["planned_count"], count)
            self.assertEqual({task_id for task_id, row in shown["tasks"].items() if row["sampled"]}, sampled)

        assert_plan(explicit_plan(), 2)
        added = next(record["task_id"] for record in records if record["task_id"] not in sampled)
        proposal = dispatch.propose_review_registration(self.run_dir, added, "虚构冲突", host=host, ordered_at=112)
        snapshot["scope"]["review"].update(registrations=proposal["registrations"],
                                           selected_task_ids=proposal["selected_task_ids"])
        controller = snapshot["controller"]
        controller["checks"] = [check for check in controller["checks"] if check["task_id"] != added]
        controller.update(finished=120, scope_sha256=fingerprint(snapshot["scope"]))
        shown = explicit_plan()
        assert_plan(shown, 3)
        self.assertEqual(shown["revision"], 1)
        self.assertEqual(shown["tasks"][added]["added"], "虚构冲突")

        explicit = json.loads(draft_path.read_bytes())
        explicit["sections"][0]["finding"] = "虚构的另一次翻转描述"
        draft_path = self.root / "unapproved.json"
        draft_path.write_text(json.dumps(explicit), encoding="utf-8")
        assert_plan(explicit_plan(), 3)

        original = self.source.read_bytes()
        self.source.unlink()
        try:
            missing = reader.batch_state(self.run_dir, host=host, draft_path=draft_path)[0]["review_plan"]
            self.assertFalse(missing["complete"])
            self.assertIsNone(missing["planned_count"])
        finally:
            self.source.write_bytes(original)
        snapshot["scope"]["review"]["registrations"]["revision"] = 2
        invalid = reader.batch_state(self.run_dir, host=host, draft_path=draft_path)[0]["review_plan"]
        self.assertFalse(invalid["complete"])
        self.assertIsNone(invalid["planned_count"])
        self.assertEqual(invalid["registration_basis"], "invalid")

    def test_review_preview_retains_verified_chain_and_marks_gaps(self):
        host, snapshot, records = self.economy_snapshot()
        first, second, third = [record["task_id"] for record in records]
        review = snapshot["scope"]["review"]
        for task_id, point in ((first, 31), (second, 32)):
            proposal = dispatch.propose_review_registration(self.run_dir, task_id, "虚构冲突", host=host,
                                                            ordered_at=point)
            review.update(registrations=proposal["registrations"], selected_task_ids=proposal["selected_task_ids"])
            controller = snapshot["controller"]
            controller["checks"] = [check for check in controller["checks"] if check["task_id"] != task_id]
            controller["scope_sha256"] = fingerprint(snapshot["scope"])

        def preview(host=host):
            return reader.batch_state(self.run_dir, host=host, preview_review=[(third, "虚构追加")])[0]

        valid = preview()
        self.assertEqual(valid["review_plan"]["planned_count"], 2)
        self.assertEqual(valid["review_preview"]["planned_count"], 3)
        self.assertTrue(valid["review_preview"]["complete"])
        self.assertFalse(valid["review_preview"]["effective"])
        self.assertEqual(preview(None)["review_preview"]["basis"], "local")
        with self.assertRaisesRegex(ValueError, "已登记|重复"):
            reader.batch_state(self.run_dir, host=host, preview_review=[(second, "重复")])

        review["selected_task_ids"] = [first]
        invalid = preview()
        self.assertEqual(invalid["review_preview"]["basis"], "invalid")
        self.assertIsNone(invalid["review_preview"]["planned_count"])
        self.assertEqual(invalid["review_plan"]["revision"], 2)
        self.assertEqual(invalid["review_plan"]["tasks"][second]["added"], "虚构冲突")
        review["selected_task_ids"] = [first, second]
        review["registrations"]["revision"] = 2.0
        broken_chain = preview()
        self.assertIsNone(broken_chain["review_plan"]["revision"])
        self.assertIsNone(broken_chain["review_preview"]["planned_count"])
        review["registrations"]["revision"] = 2

        for path in (self.run_dir / "records" / f"{third}.json", self.source):
            with self.subTest(path=path.name):
                raw = path.read_bytes()
                path.unlink()
                try:
                    incomplete = preview()
                    self.assertFalse(incomplete["review_plan"]["complete"])
                    self.assertFalse(incomplete["review_preview"]["complete"])
                    self.assertIsNone(incomplete["review_preview"]["planned_count"])
                    self.assertEqual(incomplete["review_plan"]["revision"], 2)
                    self.assertEqual(incomplete["review_plan"]["tasks"][first]["added"], "虚构冲突")
                finally:
                    path.write_bytes(raw)

    def test_protocol_two_rejects_json_type_aliases_and_unselected_review_fields(self):
        host, valid, _ = self.economy_snapshot(1)
        self.assertTrue(reader.batch_state(self.run_dir, host=host)[0]["formal_ready"])
        for version in (True, 1.0):
            with self.subTest(version=version):
                audit = deepcopy(valid)
                audit["scope"]["review"]["policy"]["version"] = version
                audit["controller"]["scope_sha256"] = fingerprint(audit["scope"])
                host.verified_batch.return_value = audit
                self.assertFalse(reader.batch_state(self.run_dir, host=host)[0]["formal_ready"])
        for key, value in (("passed", True), ("blind_sha256", fingerprint("blind")),
                           ("result_sha256", fingerprint("result"))):
            with self.subTest(key=key):
                audit = deepcopy(valid)
                audit["controller"]["checks"][0][key] = value
                host.verified_batch.return_value = audit
                self.assertFalse(reader.batch_state(self.run_dir, host=host)[0]["formal_ready"])

    def test_protocol_two_requires_append_after_same_completed_read_and_unique_points(self):
        host, snapshot, records = self.economy_snapshot(2)
        task = records[1]["task_id"]
        with self.assertRaisesRegex(ValueError, "初读|序点"):
            dispatch.propose_review_registration(self.run_dir, task, "迟见冲突", host=host, ordered_at=5)
        unsafe = deepcopy(snapshot)
        unsafe["readers"].pop()
        unsafe["controller"]["checks"].pop()
        host.verified_batch.return_value = unsafe
        with self.assertRaisesRegex(ValueError, "初读|序点"):
            dispatch.propose_review_registration(self.run_dir, task, "尚未初读", host=host, ordered_at=21)

        host.verified_batch.return_value = snapshot
        proposal = dispatch.propose_review_registration(self.run_dir, task, "迟见冲突", host=host, ordered_at=21)
        for point in (5, 12, 17):
            with self.subTest(point=point):
                audit = deepcopy(snapshot)
                chain = deepcopy(proposal["registrations"])
                chain["additions"][0]["ordered_at"] = point
                audit["scope"]["review"].update(registrations=chain, selected_task_ids=[task])
                audit["controller"]["checks"].pop()
                audit["controller"]["scope_sha256"] = fingerprint(audit["scope"])
                if point == 17:
                    audit["controller"]["checks"][0]["checked"] = point
                host.verified_batch.return_value = audit
                result = reader.batch_state(self.run_dir, host=host)[0]
                self.assertEqual(result["review_plan"]["host_status"], "invalid")

    def test_non_callable_host_publication_is_never_ready(self):
        host, _, _ = self.economy_snapshot(1)
        host.publish_review_once = False
        output = self.root / "blocked.json"
        self.assertFalse(reader.batch_state(self.run_dir, host=host)[0]["formal_ready"])
        with self.assertRaises(ValueError):
            dispatch.export_batch(self.run_dir, output, host=host)
        self.assertFalse(output.exists())
        host = create_autospec(dispatch.ReviewBatchHost, instance=True)
        host.verified_batch = False
        self.assertFalse(reader.batch_state(self.run_dir, host=host)[0]["formal_ready"])
        host.publish_review_once.assert_not_called()

    def test_verified_export_is_new_bound_and_cannot_be_replayed(self):
        self.source = self.root / "PRIVATE-WORKBOOK.csv"
        record, design = self.mixed_records()
        draft = self.write_draft(record)
        first = workflow.check_reading(record)["next_entry"]
        snapshot = self.approved(record, design, draft, first)
        host = create_autospec(dispatch.ReviewBatchHost, instance=True)
        host.verified_batch.return_value = snapshot
        output = self.root / "report.json"
        with self.assertRaisesRegex(ValueError, "宿主凭证未核实"):
            dispatch.export_batch(self.run_dir, output)
        self.assertFalse(output.exists())

        def publish(run_id, snapshot_sha256, report_sha256, write):
            self.assertEqual(run_id, record["run_id"])
            self.assertEqual(snapshot_sha256, fingerprint(snapshot))
            calls = host.verified_batch.call_count
            write(snapshot)
            self.assertEqual(host.verified_batch.call_count, calls)
            snapshot["published"] = True
            self.assertEqual(report_sha256, hashlib.sha256(output.read_bytes()).hexdigest())

        host.publish_review_once.side_effect = publish
        ready = reader.batch_state(self.run_dir, host=host)[0]
        self.assertTrue(ready["formal_ready"], ready)
        report = dispatch.export_batch(self.run_dir, output, host=host)
        stored = json.loads(output.read_bytes())
        self.assertEqual(report, stored)
        self.assertEqual(stored["question"], self.question)
        self.assertEqual(stored["denominator"], 2)
        self.assertEqual(stored["items"][0]["figures"], "pending")
        self.assertEqual(stored["excluded"], snapshot["scope"]["excluded"])
        self.assertNotIn("PRIVATE-WORKBOOK", output.read_text(encoding="utf-8"))
        replay = self.root / "replay.json"
        with self.assertRaises(ValueError):
            dispatch.export_batch(self.run_dir, replay, host=host)
        self.assertFalse(replay.exists())
        host.publish_review_once.assert_called_once()

    def test_direct_export_requires_originals_and_protects_batch_paths(self):
        record, design = self.mixed_records()
        first = workflow.check_reading(record)["next_entry"]
        draft = self.write_draft(record)
        host = create_autospec(dispatch.ReviewBatchHost, instance=True)
        host.verified_batch.return_value = self.approved(record, design, draft, first)
        output = self.root / "formal.json"
        items = [{"record": record, "draft": draft}]
        with self.assertRaises(TypeError):
            dispatch.export_batch(items, output, host=host)
        with self.assertRaises((OSError, ValueError)):
            dispatch.export_batch(self.root / "uninitialized-run", output, host=host)
        for folder in ("records", "design", "drafts"):
            with self.subTest(folder=folder):
                nested = self.run_dir / folder / "formal.json"
                with self.assertRaisesRegex(ValueError, "导出文件"):
                    dispatch.export_batch(self.run_dir, nested, host=host)
                self.assertFalse(nested.exists())
        source_bytes = self.source.read_bytes()
        with self.assertRaisesRegex(ValueError, "导出文件"):
            dispatch.export_batch(self.run_dir, self.source, host=host)
        self.assertEqual(self.source.read_bytes(), source_bytes)
        self.source.unlink()
        with self.assertRaises((OSError, ValueError)):
            dispatch.export_batch(self.run_dir, output, host=host)
        host.publish_review_once.assert_not_called()
        self.assertFalse(output.exists())

    def test_direct_export_rechecks_originals_inside_publication(self):
        record, design = self.mixed_records()
        draft = self.write_draft(record)
        host = create_autospec(dispatch.ReviewBatchHost, instance=True)
        host.verified_batch.return_value = self.approved(record, design, draft, workflow.check_reading(record)["next_entry"])

        def publish(_run, _snapshot, _report, write):
            with self.source.open("ab") as stream:
                stream.write(b"\n")
            write(host.verified_batch.return_value)

        host.publish_review_once.side_effect = publish
        output = self.root / "formal.json"
        with self.assertRaisesRegex(ValueError, "原件在核验期间变化"):
            dispatch.export_batch(self.run_dir, output, host=host)
        host.publish_review_once.assert_called_once()
        self.assertFalse(output.exists())

    def test_direct_export_rechecks_output_ancestor_identity_inside_publication(self):
        host, snapshot, _ = self.economy_snapshot(1)
        other = self.root / "reports"
        other.mkdir()
        protected = self.run_dir / "records"
        output = other / "new" / "formal.json"
        real_stat = Path.stat

        def changed_stat(path, **kwargs):
            return real_stat(protected if path == other else path, **kwargs)

        def publish(_run, _snapshot, _report, write):
            with patch.object(Path, "stat", changed_stat):
                write(snapshot)

        before = {path.name: path.read_bytes() for path in protected.iterdir()}
        host.publish_review_once.side_effect = publish
        with self.assertRaisesRegex(ValueError, "导出文件"):
            dispatch.export_batch(self.run_dir, output, host=host)
        host.publish_review_once.assert_called_once()
        self.assertEqual(list(other.iterdir()), [])
        self.assertEqual({path.name: path.read_bytes() for path in protected.iterdir()}, before)

    def test_direct_export_rejects_run_changes_inside_publication(self):
        removed = ("drafts", "records", "design", "complete.json")
        changes = (*removed, "edited-draft", "draft-generation-type", "record-protocol-type",
                   "edited-scope", "reduced-denominator", "replaced-directory")

        def assert_rejected(change):
            self.run_dir = self.root / change
            record, design = self.mixed_records()
            draft = self.write_draft(record)
            first = workflow.check_reading(record)["next_entry"]
            host = create_autospec(dispatch.ReviewBatchHost, instance=True)
            host.verified_batch.return_value = self.approved(record, design, draft, first)
            output = self.root / f"{change}-report.json"
            write_attempted = False

            def publish(_run, _snapshot, _report, write):
                nonlocal write_attempted
                if change in removed:
                    path = self.run_dir / change
                    if path.is_dir():
                        path = next(path.iterdir())
                    path.unlink()
                elif change == "edited-draft":
                    draft["sections"][0]["finding"] = "阀片旋转后露出排放口"
                    self.assertTrue(workflow.check_reading(record, draft)["text_complete"])
                    path = self.run_dir / "drafts" / (record["task_id"] + ".json")
                    path.write_text(json.dumps(draft), encoding="utf-8")
                elif change == "record-protocol-type":
                    path = next((self.run_dir / "records").iterdir())
                    changed = json.loads(path.read_bytes())
                    self.assertEqual(changed["review_protocol"], 2)
                    changed["review_protocol"] = 2.0
                    path.write_bytes(workflow.canonical(changed))
                elif change == "draft-generation-type":
                    path = next((self.run_dir / "drafts").iterdir())
                    changed = json.loads(path.read_bytes())
                    changed["generation"] = float(changed["generation"])
                    path.write_bytes(workflow.canonical(changed))
                elif change in ("edited-scope", "reduced-denominator"):
                    ledger, marker = (self.run_dir / name for name in ("batch.json", "complete.json"))
                    approved = json.loads(ledger.read_bytes())
                    if change == "edited-scope":
                        approved["question"] = "另一项虚构问题"
                    else:
                        approved["tasks"] = [entry for entry in approved["tasks"] if entry["kind"] == "technical"]
                        approved.update(candidate_count=1, candidate_count_lower_bound=1)
                        next((self.run_dir / "design").iterdir()).unlink()
                    completion = dict(json.loads(marker.read_bytes()), batch_sha256=fingerprint(approved))
                    ledger.write_text(json.dumps(approved), encoding="utf-8")
                    marker.write_text(json.dumps(completion), encoding="utf-8")
                else:
                    old = self.run_dir.with_name("original-run")
                    self.run_dir.rename(old)
                    shutil.copytree(old, self.run_dir)
                calls = host.verified_batch.call_count
                write_attempted = True
                try:
                    write(host.verified_batch.return_value)
                finally:
                    self.assertEqual(host.verified_batch.call_count, calls)

            host.publish_review_once.side_effect = publish
            with self.assertRaises((OSError, ValueError)):
                dispatch.export_batch(self.run_dir, output, host=host)
            host.publish_review_once.assert_called_once()
            self.assertTrue(write_attempted)
            self.assertFalse(output.exists())

        for change in changes:
            with self.subTest(change=change):
                assert_rejected(change)

    def test_real_mixed_cli_check_and_exclusive_export_with_first_and_resume_packets(self):
        record, design = self.mixed_records()
        first = self.cli("batch-packet", self.run_dir.name, "--task", 1)
        self.assertEqual(first["next_entry"], workflow.check_reading(record)["next_entry"])
        self.assertEqual(first["next_entry"]["number"], 1)
        self.assertIn("references", first["instruction"])
        self.assertNotIn("疑似截断", json.dumps(first, ensure_ascii=False))
        self.cli("batch-packet", self.run_dir.name, "--task", 2, code=2)
        partial = self.write_draft(record, partial=True)
        resume = self.cli("batch-packet", self.run_dir.name, "--task", record["task_id"])
        self.assertEqual(resume["next_entry"], workflow.check_reading(record, partial)["next_entry"])
        self.assertEqual(resume["next_entry"]["kind"], "section")
        self.assertNotEqual(first["packet_sha256"], resume["packet_sha256"])
        draft = self.write_draft(record)
        check = self.cli("batch-check", self.run_dir.name)
        self.assertEqual((check["candidate_count"], check["text_complete_count"]), (2, 1))
        self.assertIn("疑似截断", "".join(check["tasks"][0]["warnings"]))
        self.assertIsNone(check["tasks"][1]["assessment"])
        self.assertIn("宿主凭证未核实", "".join(check["formal_issues"]))
        self.assertFalse(check["formal_ready"])
        local_failure = self.cli("batch-export", self.run_dir.name, "--output", "no-host.json", code=2)
        self.assertIn("宿主凭证未核实", local_failure["error"])
        self.cli("batch-export", self.run_dir.name, "--output", "stage.json", "--stage")
        stage = json.loads((self.root / "stage.json").read_bytes())
        self.assertEqual(stage["denominator"], 2)
        self.assertEqual(stage["tasks"][0]["warnings"], check["tasks"][0]["warnings"])
        output = self.root / "formal.json"
        for packet in (first, resume):
            with self.subTest(entry=packet["next_entry"]):
                audit = self.approved(record, design, draft, packet["next_entry"])
                payload = {key: value for key, value in packet.items() if key not in {"dispatch_status", "packet_sha256"}}
                self.assertEqual(fingerprint(payload), packet["packet_sha256"])
                self.assertEqual(audit["readers"][0]["packet_sha256"], packet["packet_sha256"])
                audit["readers"][0]["packet_sha256"] = packet["packet_sha256"]
                host = create_autospec(dispatch.ReviewBatchHost, instance=True)
                host.verified_batch.return_value = audit
                host.publish_review_once.side_effect = lambda _run, _snapshot, _report, publish, approved=audit: publish(approved)
                status = reader.batch_state(self.run_dir, host=host)[0]
                self.assertTrue(status["formal_ready"], status)
                report = reader.batch_export(self.run_dir, output, host=host)
                self.assertEqual(report["denominator"], 2)
                self.assertEqual([item["task_id"] for item in report["items"]], [record["task_id"]])
                self.assertEqual(report["excluded"][0]["publication"], design["publication"])
                self.assertEqual(report["excluded"][0]["reason"], audit["scope"]["excluded"][0]["reason"])
                output.unlink()

    def test_real_packet_rejects_linked_draft(self):
        record, _ = self.mixed_records()
        self.write_draft(record, partial=True)
        default_path = next((self.run_dir / "drafts").iterdir())
        alias = self.root / "linked-draft.json"
        try:
            alias.symlink_to(default_path)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        error = self.cli("batch-packet", self.run_dir.name, "--task", 1, "--draft", alias.name, code=2)
        self.assertIn("reparse point", error["error"])

    def test_real_scope_rejects_host_exclusion_mismatch_and_dropped_records(self):
        record, design = self.mixed_records()
        first_entry = workflow.check_reading(record)["next_entry"]
        draft = self.write_draft(record)
        good = self.approved(record, design, draft, first_entry)
        approved_exclusion = good["scope"]["excluded"][0]
        host = create_autospec(dispatch.ReviewBatchHost, instance=True)
        output = self.root / "formal.json"
        for scope_changes in (
                {"question": "另一问题"}, {"question": " "}, {"excluded": []},
                {"excluded": [approved_exclusion, approved_exclusion]},
                {"excluded": [approved_exclusion, dict(approved_exclusion, task_id="phantom")]},
                {"excluded": [dict(approved_exclusion, task_id=record["task_id"])]},
                *({"excluded": [{key: value for key, value in approved_exclusion.items() if key != omitted}]}
                  for omitted in (*dispatch.BATCH_BINDING, "publication", "kind", "version", "reason")),
                *({"excluded": [dict(approved_exclusion, **{key: value})]} for key, value in (
                    ("reason", " "), ("publication", "CN999999103S"), ("kind", "technical"), ("version", "A"),
                    ("source_sha256", fingerprint("other source")), ("record_sha256", fingerprint("other record")),
                    ("generation", 2), ("run_id", "another run")))):
            with self.subTest(scope_changes=scope_changes):
                bad = deepcopy(good)
                bad["scope"].update(scope_changes)
                bad["controller"]["scope_sha256"] = fingerprint(bad["scope"])
                host.verified_batch.return_value = bad
                self.assertFalse(reader.batch_state(self.run_dir, host=host)[0]["formal_ready"])
                with self.assertRaises(ValueError):
                    reader.batch_export(self.run_dir, output, host=host)
                with self.assertRaises(ValueError):
                    dispatch.export_batch(self.run_dir, output, host=host)
        missing_question = deepcopy(good)
        del missing_question["scope"]["question"]
        missing_question["controller"]["scope_sha256"] = fingerprint(missing_question["scope"])
        host.verified_batch.return_value = missing_question
        with self.assertRaises(ValueError):
            dispatch.export_batch(self.run_dir, output, host=host)
        host.verified_batch.return_value = good
        design_path = next((self.run_dir / "design").iterdir())
        design_path.unlink()
        self.assertFalse(reader.batch_state(self.run_dir, host=host)[0]["formal_ready"])
        with self.assertRaises(ValueError):
            reader.batch_export(self.run_dir, output, host=host)
        with self.assertRaises(ValueError):
            dispatch.export_batch(self.run_dir, output, host=host)
        ledger_path = self.run_dir / "batch.json"
        marker_path = self.run_dir / "complete.json"
        ledger, marker = (json.loads(path.read_bytes()) for path in (ledger_path, marker_path))
        ledger["tasks"] = [entry for entry in ledger["tasks"] if entry["kind"] == "technical"]
        ledger.update(candidate_count=1, candidate_count_lower_bound=1)
        marker["batch_sha256"] = fingerprint(ledger)
        for path, value in ((ledger_path, ledger), (marker_path, marker)):
            path.write_text(json.dumps(value), encoding="utf-8")
        status = reader.batch_state(self.run_dir, host=host)[0]
        self.assertFalse(status["formal_ready"])
        self.assertEqual(status["impact"]["added"], [design["task_id"]])
        with self.assertRaises(ValueError):
            reader.batch_export(self.run_dir, output, host=host)
        with self.assertRaises(ValueError):
            dispatch.export_batch(self.run_dir, output, host=host)
        host.publish_review_once.assert_not_called()
        self.assertFalse(output.exists())

    def test_real_design_only_and_unresolved_csv_cannot_publish(self):
        self.init_run(self.design)
        check = self.cli("batch-check", self.run_dir.name)
        self.assertEqual(check["candidate_count"], 1)
        self.assertIn("没有技术文献", "".join(check["formal_issues"]))
        self.cli("batch-export", self.run_dir.name, "--output", "formal.json", code=2)
        self.run_dir = self.root / "broken-run"
        original = self.source
        self.source = self.root / "broken.csv"
        self.source.write_text("missing,headers\nnot,a-patent\n", encoding="utf-8")
        self.cli("batch-init", original, self.source, "--output", self.run_dir, "--confirmed", "--question", self.question)
        check = self.cli("batch-check", self.run_dir.name, code=1)
        self.assertTrue(any(issue["code"] == "unresolved_source" for issue in check["issues"]))
        self.cli("batch-export", self.run_dir.name, "--output", "formal.json", code=2)


    def test_historical_run_needs_full_review_and_reopens_as_strict(self):
        self.source.write_text("publication,title,claims,description\n"
                               "CN999999101A,虚构阀片,1. 一种开关，阀座连接阀片。,阀片翻转时打开出口。\n"
                               "CN999999102S,虚构旋钮,,\n", encoding="utf-8")
        ledger, records = reader.build_batch([self.source], "1" * 32, schema=reader.LEGACY_BATCH_SCHEMA)
        ledger.update(question=self.question, previous_run_id=None)
        for folder in ("records", "design", "drafts"):
            (self.run_dir / folder).mkdir(parents=True)
        for entry in ledger["tasks"]:
            reader.batch_record_path(self.run_dir, entry).write_bytes(workflow.canonical(records[entry["task_id"]]))
        (self.run_dir / "batch.json").write_bytes(workflow.canonical(ledger))
        (self.run_dir / "complete.json").write_bytes(workflow.canonical(reader.batch_completion(ledger)))
        record, design = records.values()
        draft = self.write_draft(record)
        audit = self.approved(record, design, draft, None)
        host = create_autospec(dispatch.BatchHost, instance=True)
        host.verified_batch.return_value = audit
        host.publish_once.side_effect = lambda _run, _snapshot, _report, publish: publish()
        good = reader.batch_state(self.run_dir, host=host)[0]
        self.assertTrue(good["formal_ready"], good)
        self.assertEqual(good["review_plan"]["mode"], "strict")
        self.assertEqual(dispatch.export_batch(self.run_dir, self.root / "formal.json", host=host)["protocol_version"], 1)
        unusable = create_autospec(dispatch.BatchHost, instance=True)
        unusable.verified_batch.return_value = audit
        unusable.publish_once = False
        self.assertFalse(reader.batch_state(self.run_dir, host=unusable)[0]["formal_ready"])
        audit["reviews"].clear()
        self.assertFalse(reader.batch_state(self.run_dir, host=host)[0]["formal_ready"])
        reopened = self.root / "reopened"
        result = reader.batch_init([self.source], reopened, question=self.question, confirmed=True, previous=self.run_dir)
        self.assertEqual(result["review_plan"]["mode"], "strict")
        self.assertTrue(reader.batch_state(reopened)[0]["tasks"][0]["assessment"]["text_complete"])

    def test_selective_host_requires_directory_and_refreshes_only_affected_evidence(self):
        clean = (*self.technical[1:-1], self.technical[-1] + "。")
        self.init_run(*((f"CN99999910{index}A", *clean) for index in range(1, 4)),
                      options=("--review-mode", "economy", "--require-review", self.technical[0], "核心件"))
        status, items, _, _ = reader.batch_state(self.run_dir)
        self.assertEqual(status["review_plan"]["planned_count"], 1)
        records = [item["record"] for item in items]
        drafts = [self.write_draft(record) for record in records]
        audit, *others = [BatchDispatchTests.snapshot_for(record, draft) for record, draft in zip(records, drafts)]
        first, late, sibling = [record["task_id"] for record in records]
        scope, controller = audit["scope"], audit["controller"]
        scope.update(question=self.question, comparisons=[[first, late], [first, sibling]])
        for other in others:
            for key in ("readers", "reviews"):
                audit[key].extend(other[key])
            scope["tasks"].extend(other["scope"]["tasks"])
            controller["checks"].extend(other["controller"]["checks"])
        later_receipt = deepcopy(audit["reviews"][1])
        self.add_protocol_two(audit, records, drafts)
        checks = {check["task_id"]: check for check in controller["checks"]}

        def comparison(left, right, point):
            return {"left": left, "right": right, "checked": point, "finding": "比较两侧连接方式",
                    "left_evidence": checks[left]["evidence"], "right_evidence": checks[right]["evidence"],
                    "left_check_sha256": fingerprint(checks[left]), "right_check_sha256": fingerprint(checks[right])}

        controller["comparisons"] = [comparison(first, late, 28), comparison(first, sibling, 29)]
        host = create_autospec(dispatch.ReviewBatchHost, instance=True)
        host.verified_batch.return_value = audit
        self.assertTrue(reader.batch_state(self.run_dir, host=host)[0]["formal_ready"])
        self.assertFalse(dispatch.assess_batch(reader.batch_state(self.run_dir)[1], host=host,
                                               expected_scope=scope)["formal_ready"])
        for change in ("selection", "policy", "overlap", "omission", "unselected_check", "downgrade"):
            with self.subTest(change=change):
                bad = deepcopy(audit)
                bad_scope, bad_controller = bad["scope"], bad["controller"]
                if change == "selection":
                    bad_scope["review"]["selected_task_ids"] = []
                elif change == "policy":
                    bad_scope["review"]["policy"]["seed"] = fingerprint("different seed")
                elif change == "overlap":
                    bad["readers"][1]["started"] = bad["readers"][0]["finished"]
                elif change == "omission":
                    bad["readers"].pop(1)
                elif change == "unselected_check":
                    bad_controller["checks"][1]["review_sha256"] = None
                else:
                    bad["protocol_version"] = 1
                bad_controller["scope_sha256"] = fingerprint(bad_scope)
                host.verified_batch.return_value = bad
                self.assertFalse(reader.batch_state(self.run_dir, host=host)[0]["formal_ready"])
        host.verified_batch.return_value = audit
        before = {name: (self.run_dir / name).read_bytes() for name in ("batch.json", "complete.json")}
        proposal = dispatch.propose_review_registration(self.run_dir, records[1]["publication"], "迟发现矛盾",
                                                        host=host, ordered_at=31)
        self.assertFalse(proposal["effective"])
        self.assertEqual(proposal["recheck_comparisons"], [[first, late]])
        stale = deepcopy(audit)
        review_scope = scope["review"]
        review_scope.update(registrations=proposal["registrations"], selected_task_ids=proposal["selected_task_ids"])
        controller["scope_sha256"] = fingerprint(scope)
        self.assertFalse(reader.batch_state(self.run_dir, host=host)[0]["formal_ready"])
        corrupt = deepcopy(audit)
        corrupt["scope"]["review"]["registrations"]["additions"][0]["previous_sha256"] = fingerprint("wrong root")
        corrupt["controller"]["scope_sha256"] = fingerprint(corrupt["scope"])
        host.verified_batch.return_value = corrupt
        self.assertEqual(reader.batch_state(self.run_dir, host=host)[0]["review_plan"]["host_status"], "invalid")
        host.verified_batch.return_value = audit
        controller["checks"].remove(checks[late])
        controller["comparisons"].pop(0)
        progress = reader.batch_state(self.run_dir, host=host)[0]["review_plan"]
        self.assertEqual((progress["planned_count"], progress["verified_count"], progress["controller_checked_count"]),
                         (2, 1, 2))
        self.assertEqual(progress["initial_read_verified_count"], 3)
        self.assertEqual(progress["tasks"][late]["review_status"], "pending")
        registration = proposal["registrations"]["additions"][0]
        later_receipt.update(started=32, blind_finished=33, draft_opened=34, finished=35,
                             registration_sha256=fingerprint(registration))
        later_receipt["isolation"]["no_tools"] = True
        audit["reviews"].append(later_receipt)
        checks[late].update(checked=36, review_sha256=fingerprint(later_receipt))
        controller["checks"].append(checks[late])
        controller["comparisons"].append(comparison(first, late, 37))
        controller["finished"] = 38
        self.assertTrue(reader.batch_state(self.run_dir, host=host)[0]["formal_ready"])
        host.publish_review_once.side_effect = lambda _run, _snapshot, _report, write: write(stale)
        with self.assertRaisesRegex(ValueError, "批准快照或登记修订"):
            dispatch.export_batch(self.run_dir, self.root / "locked.json", host=host)
        host.publish_review_once.side_effect = lambda _run, _snapshot, _report, write: write(audit)
        report = dispatch.export_batch(self.run_dir, self.root / "verified.json", host=host)
        self.assertEqual(report["review_plan"]["verified_count"], 2)
        self.assertEqual(report["review_plan"]["controller_checked_count"], 3)
        self.assertEqual(audit["reviews"][0], stale["reviews"][0])
        self.assertEqual(controller["comparisons"][0], stale["controller"]["comparisons"][1])
        self.assertEqual(before, {name: (self.run_dir / name).read_bytes() for name in before})
        exported = self.root / "approved-register.json"
        exported.write_bytes(workflow.canonical(proposal["registrations"]))
        successor = self.root / "successor"
        reader.batch_init([self.source], successor, question=self.question, confirmed=True,
                          previous=self.run_dir, previous_registrations=exported)
        inherited = reader.load_batch(successor)[1]["review_policy"]
        self.assertEqual(inherited["seed"], review_scope["policy"]["seed"])
        self.assertEqual(inherited["mode"], "economy")
        self.assertEqual([row["task_id"] for row in inherited["required"]], [first, late])
        self.assertFalse(reader.batch_state(successor, host=host)[0]["formal_ready"])
        latest = {**audit, "published": True}
        host.verified_batch.return_value = latest
        published = reader.batch_state(self.run_dir, host=host)[0]
        self.assertEqual(published["review_plan"]["verified_count"], 2)
        self.assertFalse(published["formal_ready"])


class EvaluationFixtureTests(unittest.TestCase):
    def test_five_fictional_samples_have_source_prompt_and_rubric(self):
        names = sorted(path.name for path in EVAL.iterdir() if path.is_dir())
        self.assertEqual(names, ["01-multiple-dependent-claim", "02-divisional-cover-only",
                                 "03-dual-indep-mutually-exclusive", "04-partial-figures-handoff",
                                 "05-divisional-official-filing-date"])
        for name in names:
            with self.subTest(name=name):
                path = EVAL / name
                self.assertIn("虚构教学", (path / "source.txt").read_text(encoding="utf-8"))
                self.assertTrue((path / "prompt.md").read_text(encoding="utf-8").strip())
                rubric = json.loads((path / "rubric.json").read_bytes())
                self.assertIs(rubric["fictional"], True)
                self.assertTrue(rubric["expected"])
                self.assertTrue(rubric["forbidden"])

    def test_partial_figures_fixture_checks_dispatches_and_hands_off_only_fig1(self):
        case = EVAL / "04-partial-figures-handoff"
        manifest = case / "manifest.jsonl"
        task = "teaching-partial-figures"
        before = {p.name: p.read_bytes() for p in case.iterdir()}

        def run(script, *args):
            process = subprocess.run([sys.executable, "-B", "-X", "utf8", str(script), *map(str, args)],
                                     check=False, capture_output=True, encoding="utf-8")
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            return json.loads(process.stdout)

        self.assertEqual(run(READER, "check", manifest)["issues"], [])
        packet = run(READER, "dispatch-prompt", manifest, task)
        self.assertEqual([s["source_id"] for s in packet["allowed_inputs"]["sources"]],
                         ["teaching-text", "teaching-fig1"])
        self.assertIn("图2未取得", packet["prompt_text"])
        self.assertNotIn("analysis.md", packet["prompt_text"])
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp).resolve() / "handoff.json"
            run(SKILL / "scripts/build_handoff.py", "--manifest", manifest, "--task-id", task,
                "--catalog", case / "catalog.json", "--source-root", case, "--output", output)
            handoff = json.loads(output.read_bytes())
        self.assertEqual([row["id"] for row in handoff["evidence"]], ["E-FIG1"])
        context = handoff["reading_context"]
        self.assertEqual(context["progress"]["figures"], "partial")
        self.assertEqual(context["progress"]["independent_review"], "pending")
        self.assertIn("图2未取得", context["blockers"][0]["reason"])
        self.assertEqual({p.name: p.read_bytes() for p in case.iterdir()}, before)


def batch_reader(test, *args):
    if __package__:
        from .test_build_handoff import run_cli_in_batch
    else:
        from test_build_handoff import run_cli_in_batch
    return run_cli_in_batch(test, READER, *args)
