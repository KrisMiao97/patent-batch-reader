"""One-task dispatch packets and the executable fictional evaluation fixture."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[1]
READER = SKILL / "scripts/reader_tools.py"
EVAL = SKILL / "examples/eval-cases"
sys.path.insert(0, str(SKILL / "scripts"))
from dispatch_prompt import build_dispatch_prompt
from materials import preflight
from workflow_v2 import checkpoint, fingerprint


class DispatchPromptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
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
                              capture_output=True, encoding="utf-8")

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
                                     capture_output=True, encoding="utf-8")
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            return json.loads(process.stdout)

        self.assertEqual(run(READER, "check", manifest)["issues"], [])
        packet = run(READER, "dispatch-prompt", manifest, task)
        self.assertEqual([s["source_id"] for s in packet["allowed_inputs"]["sources"]],
                         ["teaching-text", "teaching-fig1"])
        self.assertIn("图2未取得", packet["prompt_text"])
        self.assertNotIn("analysis.md", packet["prompt_text"])
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "handoff.json"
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
