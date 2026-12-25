#!/usr/bin/env python3
"""Inventory, record checks and batch reading. Python 3.10+."""
import argparse
import hashlib
import importlib
import json
import os
import re
import stat
import sys
import tempfile
import unicodedata
import uuid
from collections import Counter, OrderedDict, defaultdict
from contextlib import contextmanager, suppress
from copy import deepcopy
from math import isfinite
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

STATES = {"pending", "reading", "read", "self_checked", "independently_reviewed",
          "needs_revision", "blocked", "excluded"}
DONE = {"read", "self_checked", "independently_reviewed"}
EXTENSIONS = {".pdf", ".doc", ".docx", ".txt", ".md", ".json", ".html",
              ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"}
BOUNDARY = "文件与记录一致性检查；不证明实际阅读、图像核验或语义正确。"
TRADITIONAL = {".pdf", ".doc", ".docx", ".txt", ".md"}
FIGURES = EXTENSIONS - TRADITIONAL - {".json", ".html"}
LEGACY_BATCH_SCHEMA = "patent-batch-reading-v1"
BATCH_SCHEMA = "patent-batch-reading-v2"
BATCH_MAX_ROWS = 10_000
BATCH_JSON_LIMIT = 64 * 1024 * 1024
BATCH_TOTAL_BYTES = 256 * 1024 * 1024
CARD_DRAFT_LIMIT = 8 * 1024 * 1024
CARD_FIELDS = ("biblio", "biblio_meta", "source_defects", "identity_facts")
BATCH_FOLDERS = ("records", "design", "drafts")
BATCH_FILES = {"batch.json", "complete.json"}


def nonempty(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    return value


def sequence(value, label):
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array")
    return value


def object_value(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return value


class FileReader:
    """Hashes once per resolved path per invocation; at most four text objects."""
    def __init__(self, max_text_bytes=16 * 1024 * 1024):
        self.hashes = {}
        self.texts = OrderedDict()
        self.max_text_bytes = max_text_bytes
        self.hash_reads = 0
        self.text_reads = 0

    def digest(self, path):
        path = path.resolve(strict=True)
        if path not in self.hashes:
            h = hashlib.sha256()
            with path.open("rb") as stream:
                before = os.fstat(stream.fileno())
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    h.update(chunk)
                after = os.fstat(stream.fileno())
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError(f"file changed while hashing: {path}")
            self.hashes[path] = h.hexdigest()
            self.hash_reads += 1
        return self.hashes[path]

    def text(self, path):
        path = path.resolve(strict=True)
        if path not in self.texts:
            with path.open("rb") as stream:
                raw = stream.read(self.max_text_bytes + 1)
            if len(raw) > self.max_text_bytes:
                raise ValueError("text exceeds configured limit; quote check NOT performed")
            if hashlib.sha256(raw).hexdigest() != self.digest(path):
                raise ValueError("file changed during this check; rerun on a stable snapshot")
            # Decode without newline normalization. A UTF-8 BOM is not a character offset.
            self.texts[path] = raw.decode("utf-8-sig")
            self.text_reads += 1
            if len(self.texts) > 4:
                self.texts.popitem(last=False)
        self.texts.move_to_end(path)
        return self.texts[path]


def is_link(path):
    from workflow_v2 import is_reparse
    return is_reparse(path)


def inventory(root):
    from workflow_v2 import is_office_lock_name
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("inventory input must be a directory")
    reader = FileReader()
    files, issues, skipped = [], [], []

    def walk_error(exc):
        issues.append({"path": str(exc.filename), "code": "unreadable", "detail": str(exc)})

    for parent, dirs, names in os.walk(root, followlinks=False, onerror=walk_error):
        kept = []
        for name in sorted(dirs):
            path = Path(parent) / name
            if name in {".git", "__pycache__"} or is_link(path):
                skipped.append(path.relative_to(root).as_posix())
            else:
                kept.append(name)
        dirs[:] = kept
        for name in sorted(names):
            path = Path(parent) / name
            relative = path.relative_to(root).as_posix()
            if is_office_lock_name(name) or is_link(path) or path.suffix.lower() not in EXTENSIONS:
                skipped.append(relative)
                continue
            try:
                files.append({"path": relative, "bytes": path.stat().st_size,
                              "sha256": reader.digest(path)})
            except (OSError, ValueError) as exc:
                issues.append({"path": relative, "code": "unreadable", "detail": str(exc)})
    groups = defaultdict(list)
    for item in files:
        groups[item["sha256"]].append(item["path"])
    return {"kind": "source_inventory", "root": str(root), "files": files,
            "byte_identical_groups": [paths for paths in groups.values() if len(paths) > 1],
            "skipped": skipped, "issues": issues,
            "note": "候选文件清单；不自动识别公开号、合并同族、排除文件或创建阅读完成状态。"}


def _check_v1(manifest, max_text_bytes=16 * 1024 * 1024):
    manifest = manifest.resolve(strict=True)
    reader = FileReader(max_text_bytes)
    issues, tasks, seen = [], [], set()
    counts = Counter()

    def issue(line, task_id, code, detail):
        issues.append({"line": line, "task_id": task_id, "code": code, "detail": detail})

    def file_ref(ref, line, task_id, label):
        object_value(ref, label)
        path = Path(nonempty(ref.get("path"), label + ".path"))
        if not path.is_absolute():
            path = manifest.parent / path
        expected = ref.get("sha256")
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
            raise ValueError(label + ".sha256 must contain the recorded byte SHA256")
        try:
            actual = reader.digest(path)
            if actual != expected.lower():
                issue(line, task_id, "fingerprint_changed", label + ": " + str(path))
            return path, actual
        except (OSError, ValueError) as exc:
            issue(line, task_id, "file_unavailable", label + ": " + str(exc))
            return path, None

    with manifest.open(encoding="utf-8-sig") as stream:
        for line, raw in enumerate(stream, 1):
            if not raw.strip():
                continue
            task_id = None
            try:
                row = object_value(json.loads(raw), "record")
                task_id = nonempty(row.get("task_id"), "task_id")
                if type(row.get("schema_version")) is not int or row["schema_version"] != 1:
                    raise ValueError("schema_version must be 1; map existing records explicitly")
                status = nonempty(row.get("status"), "status")
                if status not in STATES:
                    raise ValueError("unknown status: " + status)
                if task_id in seen:
                    issue(line, task_id, "duplicate_task_id", "task identity requires manual resolution")
                seen.add(task_id)
                counts[status] += 1
                tasks.append({"task_id": task_id, "line": line, "status": status,
                              "resume": row.get("resume"), "issues": row.get("issues", [])})
                if status == "excluded":
                    nonempty(row.get("exclusion_reason"), "exclusion_reason")
                    continue
                sources = {}
                for source in sequence(row.get("sources", []), "sources"):
                    object_value(source, "source")
                    sid = nonempty(source.get("source_id"), "source_id")
                    if sid in sources:
                        raise ValueError("duplicate source_id: " + sid)
                    sources[sid] = file_ref(source, line, task_id, "source " + sid)
                if status in DONE and not sources:
                    issue(line, task_id, "missing_sources", "completed status has no source bindings")
                for evidence in sequence(row.get("evidence", []), "evidence"):
                    object_value(evidence, "evidence")
                    sid = nonempty(evidence.get("source_id"), "evidence.source_id")
                    quote = nonempty(evidence.get("quote"), "evidence.quote")
                    start, end = evidence.get("start"), evidence.get("end")
                    if type(start) is not int or type(end) is not int or not 0 <= start < end:
                        raise ValueError("quote offsets must be zero-based integers with start < end")
                    if sid not in sources:
                        issue(line, task_id, "unknown_source", sid)
                        continue
                    path, actual = sources[sid]
                    if actual is None:
                        issue(line, task_id, "quote_unchecked", sid + ": source unavailable")
                        continue
                    try:
                        text = reader.text(path)
                        if end > len(text) or text[start:end] != quote:
                            issue(line, task_id, "quote_mismatch", sid + f": [{start}:{end}]")
                    except (OSError, ValueError, UnicodeError) as exc:
                        issue(line, task_id, "quote_unchecked", sid + ": " + str(exc))
                analysis_sha = None
                if row.get("analysis") is not None:
                    _, analysis_sha = file_ref(row["analysis"], line, task_id, "analysis")
                elif status in DONE:
                    issue(line, task_id, "missing_analysis", "completed status has no analysis file")
                for material in sequence(row.get("required_materials", []), "required_materials"):
                    object_value(material, "required_material")
                    if status in DONE and material.get("checked") is not True:
                        issue(line, task_id, "incomplete_material", str(material.get("id", "unknown")))
                if status in {"self_checked", "independently_reviewed"}:
                    review = object_value(row.get("review"), "review")
                    author = nonempty(row.get("author"), "author")
                    reviewer = nonempty(review.get("reviewer"), "review.reviewer")
                    nonempty(review.get("scope"), "review.scope")
                    expected_kind = "independent" if status == "independently_reviewed" else "self"
                    if review.get("kind") != expected_kind:
                        issue(line, task_id, "review_kind", "review kind disagrees with declared status")
                    if expected_kind == "independent" and author.strip().casefold() == reviewer.strip().casefold():
                        issue(line, task_id, "same_reviewer", "independent review names the author")
                    _, review_sha = file_ref(review, line, task_id, "review record")
                    if analysis_sha is None or review.get("analysis_sha256") != analysis_sha:
                        issue(line, task_id, "stale_review", "analysis binding is missing or changed")
                    bindings = object_value(review.get("source_sha256"), "review.source_sha256")
                    if set(bindings) != set(sources) or any(
                            actual is None or bindings.get(sid) != actual
                            for sid, (_, actual) in sources.items()):
                        issue(line, task_id, "stale_review", "source bindings are missing or changed")
            except (ValueError, TypeError) as exc:
                issue(line, task_id, "invalid_record", str(exc))
    if not tasks:
        issue(0, None, "empty_manifest", "no valid task records")
    return {"kind": "record_consistency_check", "manifest": str(manifest),
            "declared_status_counts": dict(counts), "tasks": tasks, "issues": issues,
            "io": {"unique_files_hashed": reader.hash_reads, "text_reads": reader.text_reads},
            "note": BOUNDARY}


def _is_batch_artifact(row):
    if row.get("schema") in (LEGACY_BATCH_SCHEMA, BATCH_SCHEMA) or row.get("kind") in ("batch_reading_packet", "batch_text_report"):
        return True
    fields = row.keys()
    if row.get("format") == "card" and {"task_id", "run_id", "record_sha256", "card_rules_version"} <= fields:
        return True
    if row.get("kind") == "batch_card_overview" and {"run_id", "columns", "rows", "candidate_count"} <= fields:
        return True
    if row.get("kind") == "batch_card_pack" and {"run_id", "items", "batch_sha256"} <= fields:
        return True
    if (row.get("delivery_tier") == "local_verified_report"
            and {"run_id", "batch_sha256", "report_sha256", "draft_sha256_list"} <= fields):
        return True
    if {"run_id", "candidate_count", "tasks"} <= fields or {"run_id", "batch_sha256"} <= fields:
        return True

    # Match the bound draft or source record with at most one missing field.
    # The legacy validators handle the declared schema and its own required fields.
    binding_fields = len({"run_id", "generation", "record_sha256"} & fields)
    draft_lists = sum(isinstance(row.get(field), list) for field in ("claims", "sections"))
    if binding_fields + draft_lists >= 4:
        return True
    source_fields = len({"publication", "row", "sheet", "columns", "source_sha256"} & fields)
    source_texts = sum(isinstance(row.get(field), str) for field in ("claims", "description"))
    if binding_fields + source_fields + source_texts >= 9:
        return True
    return binding_fields >= 2 and {"source", "content_sha256", "publication", "sheet", "row"} <= fields


def check(manifest, max_text_bytes=16 * 1024 * 1024):
    version = None
    with Path(manifest).open(encoding="utf-8-sig") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if _is_batch_artifact(row):
                raise ValueError(f"第 {number} 行为批量阅读资料，须使用 batch-check")
            declared = row.get("schema_version")
            if type(declared) is int and declared in (1, 2):
                if version is not None and declared != version:
                    raise ValueError(f"第 {number} 行的 schema_version 与清单不一致，须分开检查")
                version = declared
    if version == 2:
        from workflow_v2 import check as check_v2
        return check_v2(manifest, max_text_bytes)
    return _check_v1(manifest, max_text_bytes)


def plan(report):
    if report["kind"] == "v2_record_check":
        from workflow_v2 import plan as plan_v2
        return plan_v2(report)
    affected = {i["task_id"] for i in report["issues"]}
    queues = {name: [] for name in ("repair_records", "revise", "resume", "start", "blocked")}
    mapping = {"needs_revision": "revise", "reading": "resume", "pending": "start", "blocked": "blocked"}
    for task in report["tasks"]:
        if task["task_id"] in affected:
            queue = "repair_records"
        else:
            queue = mapping.get(task["status"])
        if queue:
            queues[queue].append(task)
    return {"kind": "resume_plan", "queues": queues,
            "issues": report["issues"], "declared_status_counts": report["declared_status_counts"],
            "io": report["io"], "note": BOUNDARY + " 仅建议下一步，不修改状态或分配负责人。"}


def calc_meta(path, record_path):
    result = {"sha256": FileReader().digest(path)}
    if record_path is not None:
        import workflow_v2 as workflow
        record = object_value(workflow.read_json(record_path), "record")
        context = record.get("context")
        extras = workflow.validate_context(context)
        if extras:
            result["notices"] = [{"code": "context_extensions_hashed", "keys": extras,
                                  "detail": "历史扩展键保留并参与指纹。"}]
        result["context_sha256"] = workflow.fingerprint(context)
        identity = workflow.document_identity(record)
        if identity:
            result["identity_sha256"] = workflow.fingerprint(identity)
    return result


def locate_quote(text, quote):
    nonempty(quote, "quote")
    start = text.find(quote)
    if start < 0:
        raise ValueError("引文匹配 0 处，请核对精确文字和原换行（CRLF/LF）")
    if text.find(quote, start + 1) >= 0:
        raise ValueError("引文匹配多处，请提供可唯一定位的连续引文")
    return {"start": start, "end": start + len(quote)}


# Unicode digit boundaries reject partial matches next to full-width digits.
NUMBER_START = r"(?<![A-Za-z.\d])"
NUMBER_END = r"(?![A-Za-z]|\d|\.(?:[A-Za-z]|\d))"
PATENT_NAME_TOKEN = re.compile(
    NUMBER_START + r"(?ai:CN|US|EP|WO)[ \t]*[0-9]{7,14}(?:\.[0-9Xx])?(?:[A-Za-z][0-9]?)?" + NUMBER_END)
CONFLICT_WIDTH_FOLD = {ord(char) + 0xFEE0: char for char in
                       "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-."}
CONFLICT_WIDTH_FOLD[0x3000] = " "

OTHER_PATENT_TOKEN = re.compile(
    NUMBER_START + r"(?:(?ai:(?!WX)[A-Z]{2})[ \t]*(?:[0-9]{2,4}-[0-9]{5,10}|[0-9]{7,14})"
    r"(?:\.[0-9Xx])?(?:[A-Za-z][0-9]?)?|[0-9]{12}\.[0-9Xx]|[0-9]{7,14}[AaBbCcSsUuYy][0-9]?)" + NUMBER_END)
CN_APPLICATION_TOKEN = re.compile(r"CN[ \t]*([0-9]{12})(?:\.([0-9X]))?", re.I | re.ASCII)


def batch_discover(paths, *, allow_missing=False):
    from materials import BATCH_EXTENSIONS
    from workflow_v2 import (
        candidate_originals,
        explicit_lock_notice,
        is_office_lock_name,
        reject_reparse_ancestors,
    )

    inputs, traditional_inputs, extras, notices = [], [], {}, []
    helper_dirs = {".git", "__pycache__", "output", "outputs", "cache", "caches", "preflight-cache",
                   "render-cache", "eval-cases"}
    run_dirs = {"patents", "synthesis", "cache", "checkpoints", "render", "dispatch"}
    helper_names = {"analysis.md", "scope.md", "review.md", "issues.md", "prompt.md", "readme.md",
                    "skill.md", "maintenance.md", "manifest.jsonl", "topics.jsonl", "catalog.json", "handoff.json"}

    def managed(path):
        return any((parent / "batch.json").is_file() and (parent / "records").is_dir()
                   for parent in (path, *path.parents))

    def legacy_output(path):
        parent = path.parent
        return path.name.casefold() in run_dirs and (
            parent.name.casefold() == "reading-run"
            or any((parent / name).is_file() for name in ("manifest.jsonl", "scope.md", "issues.md"))
            or ((parent / "patents").is_dir()
                and any((parent / name).is_dir() for name in run_dirs - {"patents"})))

    def add(path, *, explicit=False):
        reject_reparse_ancestors(path)
        suffix = path.suffix.lower()
        code = "unrecognized_input"
        if suffix in BATCH_EXTENSIONS:
            if not path.is_file():
                raise ValueError(f"不是普通原件文件：{path}")
            key = os.path.normcase(str(path))
            if key in extras:
                raise ValueError("duplicate input: " + str(path))
            extras[key] = path
            if explicit and is_office_lock_name(path.name):
                notices.append(explicit_lock_notice(path))
            return
        if suffix in FIGURES:
            code = "figure_association_pending"
        notices.append({"code": code, "path": str(path), "detail": "请核对输入格式或图件归属"})

    def walk_error(exc):
        raise exc

    def keep_dir(path):
        name = path.name
        if name.casefold() in helper_dirs or name.startswith((".building-", ".render-")):
            return False
        reject_reparse_ancestors(path)
        return not (legacy_output(path) or managed(path)
                    or re.fullmatch(r"[0-9a-f]{64}", name) and (path / "manifest.json").is_file())

    for raw in paths:
        reject_reparse_ancestors(raw)
        path = Path(raw).resolve()
        if path in inputs:
            raise ValueError("duplicate input: " + str(path))
        inputs.append(path)
        if allow_missing and not path.exists():
            notices.append({"code": "unresolved_source", "path": str(path), "detail": "原输入缺失"})
            continue
        path = path.resolve(strict=True)
        if managed(path):
            raise ValueError(f"批量运行产物不能充当原件：{path}")
        if path.is_dir():
            if any(legacy_output(part) for part in (path, *path.parents)):
                continue
            for parent, dirs, names in os.walk(path, followlinks=False, onerror=walk_error):
                folder = Path(parent)
                dirs[:] = sorted(name for name in dirs if keep_dir(folder / name))
                for name in sorted(names):
                    if is_office_lock_name(name) or name.casefold() in helper_names:
                        continue
                    file = folder / name
                    if file.suffix.lower() in TRADITIONAL:
                        traditional_inputs.append(file)
                    else:
                        add(file)
        elif path.suffix.lower() in TRADITIONAL or is_office_lock_name(path.name) and path.suffix.lower() not in BATCH_EXTENSIONS:
            traditional_inputs.append(path)
        else:
            add(path, explicit=True)
    traditional_notices = []
    traditional = dict(candidate_originals(traditional_inputs, allow_empty=True, notices=traditional_notices))
    notices.extend(traditional_notices)
    notices.sort(key=lambda item: (item["path"], item["code"]))
    return inputs, sorted((traditional | extras).values(), key=lambda path: os.path.normcase(str(path))), notices


def batch_source_rows(path, *, preview, source_sha256=None, card_mode=False, raw_bytes=None):
    from materials import batch_records, batch_records_extended

    traditional = path.suffix.lower() in TRADITIONAL
    sheet_order = []
    issues = []
    count_known = True
    failed_rows = 0
    try:
        if traditional:
            rows = traditional_batch_rows(path, source_sha256)
        elif card_mode:
            rows = batch_records_extended(path, preview=preview, card_mode=True, raw_bytes=raw_bytes)
        else:
            rows = batch_records(path, preview=preview)
        if not rows:
            raise ValueError("没有识别到文献行")
    except (OSError, ValueError) as exc:
        rows = getattr(exc, "partial_rows", [])
        row_issues = getattr(exc, "row_issues", [])
        sheet_order = list(getattr(exc, "sheet_order", None) or [])
        count_known = traditional or (getattr(exc, "count_known", False)
                                      and all(issue["row"] != 0 for issue in row_issues))
        failed_rows = sum(issue["row"] > 0 for issue in row_issues)
        issues = [dict(issue, code="invalid_source_row", path=str(path)) for issue in row_issues]
        if not issues or not count_known:
            issues.append({"code": "unresolved_source", "path": str(path), "detail": str(exc)})
    accepted = []
    for row in rows:
        try:
            publication, kind, version = normalize_publication(row.get("publication"))
            if card_mode and not version and publication.startswith(("HK", "WO")):
                raise ValueError(f"{publication} 缺明确公开版次，card 待核原件后纳入")
            if row["kind"] != kind or row["version"].strip().upper() != version:
                raise ValueError(f"{publication} 的公开号与文献类别或公开版本矛盾")
        except ValueError as exc:
            issues.append({"code": "invalid_source_row", "path": str(path), "sheet": row["sheet"],
                           "row": row["row"], "detail": str(exc)})
            continue
        accepted.append(row if preview else dict(row, publication=publication, version=version))
    if not sheet_order:
        sheet_order = list(dict.fromkeys(item["sheet"] for item in (*rows, *issues) if "sheet" in item))
    return accepted, issues, max(int(traditional), len(rows) + failed_rows), count_known, sheet_order


def scope_preview(paths):
    _, candidates, notices = batch_discover(paths)
    structured, documents = [], []
    candidate_count = 0
    unknown_count = sum(item["code"] in {"unresolved_source", "unrecognized_input"} for item in notices)
    for path in candidates:
        if path.suffix.lower() in TRADITIONAL:
            documents.append(path)
            candidate_count += 1
            continue
        rows, issues, count, count_known, _ = batch_source_rows(path, preview=True)
        notices.extend(issues)
        candidate_count += count
        unknown_count += int(not count_known)
        structured.extend({"path": str(path), "title_hint": row["title"], "number_hint": row["publication"],
                           "row": row["row"], "sheet": row["sheet"], "kind": row["kind"],
                           "version": row["version"], "warnings": row["warnings"]} for row in rows)
    over_count = candidate_count > 10 or unknown_count > 0
    items, names = [], []
    known_pages = 0
    application_checks, application_paths = defaultdict(set), defaultdict(list)
    for path in documents:
        # Name hints are not bibliographic assertions. Do not hash or extract originals.
        matches = list(PATENT_NAME_TOKEN.finditer(path.stem))
        names.append(matches)
        title, start = [], 0
        for match in matches:
            title.append(path.stem[start:match.start()])
            start = match.end()
        title.append(path.stem[start:])
        item = {"path": str(path), "title_hint": "".join(title).strip(" _-") or path.stem,
                "number_hint": matches[0][0] if matches else None}
        if path.suffix.lower() == ".pdf" and not over_count:
            from materials import probe_pdf_page_count
            count = probe_pdf_page_count(path)
            item["pdf_pages"] = count
            known_pages += count or 0
        items.append(item)
    title_groups = defaultdict(list)
    for item, matches in zip(items, names):
        title = unicodedata.normalize("NFC", item["title_hint"]).casefold()
        title_groups[re.sub(r"[\W_]+", "", title)].append(item["path"])
        parsed = [CN_APPLICATION_TOKEN.fullmatch(match[0]) for match in matches]
        for application in filter(None, parsed):
            if application[2]:
                application_checks[application[1]].add(application[2].upper())
        if len(parsed) == 1 and parsed[0]:
            stem = Path(item["path"]).stem.translate(CONFLICT_WIDTH_FOLD)
            if all(second.span() == matches[0].span() for second in OTHER_PATENT_TOKEN.finditer(stem)):
                application_paths[parsed[0][1]].append(item["path"])
    return {"kind": "scope_preview", **batch_count_fields(candidate_count, unknown_count == 0),
            "unknown_file_count": unknown_count,
            "page_probe": not over_count,
            "known_pdf_pages": None if over_count else known_pages,
            "requires_confirmation": over_count or known_pages > 300
            or any(item["code"] == "invalid_source_row" for item in notices),
            "candidates": items + structured, "possible_family_or_divisional_groups": [
                group for key, group in title_groups.items() if key and len(group) > 1],
            "possible_application_number_groups": [
                {"application_number": "CN" + number, "check_digit": next(iter(application_checks[number]), None),
                 "paths": group}
                for number, group in application_paths.items()
                if len(group) > 1 and len(application_checks[number]) <= 1],
            "notices": notices,
            "note": "名称和申请线索仅供拟议批次，不证明同族或分案；未提取全文。全量阅读授权不等于并发授权。"}


DOCUMENT_NUMBER = re.compile(
    r"(?:申请公布号|公开(?:公告)?号|授权公告号|公告号|publication\s+(?:no\.?|number)|patent\s+no\.?)"
    r"[：:\s]*(?P<number>[A-Z]{2}[ \t]*(?:D[0-9]+|[0-9][0-9 ./\t-]{4,20})[A-Z][0-9]?)(?!\w)",
    re.IGNORECASE | re.ASCII)
DOCUMENT_SECTION = re.compile(
    r"(?im)^[ \t]*(?:#{1,6}[ \t]*)?(?P<section>权[ \t]*利[ \t]*要[ \t]*求[ \t]*书|claims|说[ \t]*明[ \t]*书|description|摘要|abstract|说明书附图)"
    r"[ \t]*[：:]?[ \t]*(?:\r?\n|\r|$|(?=\d+[.、]))")
RECORD_TEXT_FIELDS = ("title", "sheet", "claims", "description", "abstract")


def batch_count_fields(count, count_known):
    return {"candidate_count": count, "candidate_count_lower_bound": count, "count_known": count_known}


def traditional_batch_rows(path, source_sha256):
    from materials import preflight

    if path.suffix.lower() == ".doc":
        raise ValueError("旧 DOC 须先转换并登记其原件来源，当前批次待核")
    with tempfile.TemporaryDirectory(prefix="pbr-preflight-", dir=Path(tempfile.gettempdir()).resolve()) as cache:
        material = preflight(path, Path(cache))
        if material["source_sha256"] != source_sha256:
            raise ValueError("原件在预检期间变化")
        text = FileReader().text(Path(material["text_path"]))
    publications = {normalize_publication(match["number"]) for match in DOCUMENT_NUMBER.finditer(text)}
    if len(publications) != 1:
        raise ValueError("未从正文确认唯一公开号，需核对原页，必要时转换或 OCR")
    publication, kind, version = publications.pop()
    # Legal decisions may cite publications but their reading scope is different.
    if re.search(r"无效宣告请求审查决定|无效宣告请求审查决定书", text[:2048]):
        raise ValueError("疑为无效决定，须按相应入口核对")
    fields = {}
    headings = list(DOCUMENT_SECTION.finditer(text))
    labels = {"权利要求书": "claims", "claims": "claims", "说明书": "description", "description": "description",
              "摘要": "abstract", "abstract": "abstract", "说明书附图": "figures"}
    for idx, heading in enumerate(headings):
        label = labels[re.sub(r"\s+", "", heading["section"]).casefold()]
        if label in fields:
            raise ValueError("正文出现重复章节标题，需按原页核对边界")
        end = headings[idx + 1].start() if idx + 1 < len(headings) else len(text)
        fields[label] = text[heading.end():end]
    warnings = [f"{item['code']}（页 {item['page']}）" if "page" in item else item["code"]
                for item in material["warnings"]]
    if kind == "technical" and any(not fields.get(field, "").strip() for field in ("claims", "description")):
        warnings.append("原件章节待核，未从预检文本取得完整的权利要求书和说明书")
    return [{"publication": publication, "title": path.stem, "sheet": "", "row": 1, "kind": kind,
             "version": version, "columns": {}, "warnings": warnings,
             "claims": fields.get("claims", ""), "description": fields.get("description", ""),
             "abstract": fields.get("abstract", "")}]


def normalize_publication(value):
    from materials import batch_identity

    publication = unicodedata.normalize("NFKC", nonempty(value, "公开号")).strip().upper().replace("\t", " ")
    # Preserve the historical filename bound, with one extra character for US design numbers.
    compact = re.sub(r"[ ./-]", "", publication)
    if len(compact) > 21:
        raise ValueError("公开号超出可识别长度，须核对原件")
    kind, version = batch_identity(publication)
    if kind == "unknown":
        raise ValueError("无法确认公开号或公开版本，须核对原件")
    return compact, kind, version



def batch_record(row, run_id, source, source_sha256, prior, *, schema, question_changed=False,
                 card_mode=False) -> tuple[dict[str, Any], str]:
    from workflow_v2 import CARD_RULES_VERSION, fingerprint

    publication = row["publication"]
    if type(row["row"]) is not int or row["row"] < 1:
        raise ValueError("原始行号必须为正整数")
    content = {key: row.get(key, "") for key in RECORD_TEXT_FIELDS if key != "abstract" or key in row}
    if any(not isinstance(value, str) for value in content.values()):
        raise ValueError("原文、标题和工作表名须为字符串")
    columns = object_value(row["columns"], "source columns")
    warnings = sequence(row["warnings"], "source warnings")
    if any(not isinstance(value, str) for value in warnings) or any(not isinstance(value, str) for value in columns.values()):
        raise ValueError("列映射及提示须为字符串")
    content.update(publication=publication, version=row["version"], kind=row["kind"], row=row["row"],
                   columns=columns, warnings=warnings)
    if card_mode:
        content.update(draft_mode="card", card_rules_version=CARD_RULES_VERSION)
        content.update({key: row[key] for key in CARD_FIELDS if row.get(key)})
    task_id = "p-" + publication.lower()
    generation = 1
    content_sha256 = fingerprint(content)
    if prior:
        generation = prior["generation"] + int(
            question_changed or prior["content_sha256"] != content_sha256 or prior["source"] != source)
    record = dict(content, task_id=task_id, run_id=run_id, source_sha256=source_sha256, generation=generation)
    if schema == BATCH_SCHEMA and not card_mode:
        record["review_protocol"] = 2
    record["record_sha256"] = fingerprint(record)
    return record, content_sha256


def build_batch(paths, run_id, *, schema=BATCH_SCHEMA, previous=(), strict_identity=False, question_changed=False,
                card_mode=False, encoded=None, source_state=None, parsed=None):
    from materials import MAX_BATCH_BYTES
    from workflow_v2 import canonical, reject_reparse_ancestors

    inputs, sources, notices = batch_discover(paths, allow_missing=not strict_identity)
    if card_mode and any(path.suffix.lower() in TRADITIONAL for path in sources):
        raise ValueError("card 模式仅接受结构化批表，不接受传统 PDF/DOCX 等原件")
    issues = [item for item in notices if item["code"] in {"unrecognized_input", "unresolved_source"}]
    entries, records, seen, source_refs = [], {}, set(), []
    previous_by_id = {entry["task_id"]: entry for entry in previous}
    count = total_bytes = 0
    count_known = not issues
    for path in sources:
        if card_mode:
            digest, source_rows, identity = _read_card_source(path, MAX_BATCH_BYTES, parsed)
            if source_state is not None:
                source_state[path] = (digest, identity)
        else:
            digest = FileReader().digest(path)
            source_rows = batch_source_rows(path, preview=False, source_sha256=digest)
        source = str(path)
        rows, source_issues, source_count, source_count_known, sheet_order = source_rows
        previous_issue_count = len(issues)
        issues.extend(source_issues)
        count_known = count_known and source_count_known
        reject_reparse_ancestors(path)
        if not card_mode and FileReader().digest(path) != digest:
            raise ValueError(f"读取过程中原件变化：{path}")
        count += source_count
        source_ref = {"path": source, "sha256": digest, "rows": len(rows)}
        source_refs.append(source_ref)
        if count > BATCH_MAX_ROWS:
            raise ValueError("批次超出文献数上限，请确认后分批")
        positions = set()
        for row in rows:
            publication = row["publication"]
            row_id = "p-" + publication.lower()
            try:
                record, body_hash = batch_record(row, run_id, source, digest, previous_by_id.get(row_id), schema=schema,
                                                 question_changed=question_changed, card_mode=card_mode)
            except ValueError as exc:
                issues.append({"code": "invalid_source_row", "path": source, "sheet": row.get("sheet"),
                               "row": row.get("row"), "detail": str(exc)})
                continue
            position = (record["sheet"], record["row"])
            if position in positions or row_id in seen:
                detail = f"重复公开号或原始行位置：{publication} / {position}"
                if strict_identity:
                    raise ValueError(f"{path.name} 第 {row['row']} 行：{detail}")
                issues.append({"code": "identity_conflict", "path": source, "sheet": row.get("sheet"), "row": row.get("row"),
                               "task_id": row_id, "detail": detail})
                continue
            positions.add(position)
            seen.add(row_id)
            raw = canonical(record) + b"\n"
            record_size = len(raw)
            if record_size > BATCH_JSON_LIMIT:
                raise ValueError(f"单篇记录超出容量上限：{publication}")
            total_bytes += record_size
            if total_bytes > BATCH_TOTAL_BYTES:
                raise ValueError("批次原文超出容量上限，请确认后分批")
            entry = {key: record[key] for key in ("task_id", "publication", "kind", "sheet", "row", "generation",
                                                  "source_sha256", "record_sha256")}
            entries.append(dict(entry, source=source, content_sha256=body_hash))
            records[row_id] = record
            if encoded is not None:
                encoded[row_id] = raw
            if path.suffix.lower() in TRADITIONAL and any(w.startswith(("low_text_page", "empty_text", "suspicious_characters",
                                                                         "原件章节待核")) for w in record["warnings"]):
                issues.append({"code": "traditional_text_pending", "path": source, "task_id": row_id,
                               "detail": "预检发现文字缺口，须核对原件，可能需要转换或 OCR"})
        if sheet_order and len(issues) > previous_issue_count:
            source_ref["sheet_order"] = sheet_order
    ledger = {"schema": schema, "run_id": run_id, "inputs": list(map(str, inputs)),
              "sources": source_refs, "tasks": entries, **batch_count_fields(count, count_known),
              "notices": notices, "source_issues": issues}
    return ledger, records


def _file_stamp(info):
    if os.name == "nt":
        # Windows path stats can add execute bits and expose creation time as ctime.
        mode = info.st_mode & ~0o111
        created_ns = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
        return (info.st_dev, info.st_ino, mode, info.st_nlink, info.st_size, info.st_mtime_ns, created_ns)
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _regular_stamp(path):
    from workflow_v2 import reject_reparse_ancestors

    reject_reparse_ancestors(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"预期为单链接普通文件：{path}")
    return _file_stamp(info)


def _read_regular(path, limit):
    before = _regular_stamp(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if _file_stamp(opened) != before:
            raise ValueError(f"文件身份在读取前变化：{path}")
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        if (_file_stamp(after) != before or after.st_ctime_ns != opened.st_ctime_ns
                or _regular_stamp(path) != before):
            raise ValueError(f"文件在读取过程中变化：{path}")
    if len(raw) > limit:
        raise ValueError(f"文件超出字节上限：{path}")
    return raw, before


def _read_card_source(path, limit, parsed):
    from workflow_v2 import CARD_RULES_VERSION, digest_bytes

    raw, stamp = _read_regular(path, limit)
    digest = digest_bytes(raw)
    if parsed is None:
        rows = batch_source_rows(path, preview=False, card_mode=True, raw_bytes=raw)
    else:
        key = (path, path.suffix.lower(), digest, False, True, CARD_RULES_VERSION)
        if key not in parsed:
            parsed[key] = batch_source_rows(path, preview=False, card_mode=True, raw_bytes=raw)
        rows = deepcopy(parsed[key])
    if _regular_stamp(path) != stamp:
        raise ValueError(f"原件在解析过程中变化：{path}")
    return digest, rows, stamp


def _strict_json(raw):
    from dispatch_prompt import unique_fields

    def reject_constant(value):
        raise ValueError(f"JSON 数值须为有限数：{value}")

    try:
        value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_fields, parse_constant=reject_constant)
    except RecursionError as exc:
        raise ValueError("JSON 嵌套过深") from exc
    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if depth > 64:
            raise ValueError("JSON 嵌套过深")
        if isinstance(item, dict):
            pending.extend((part, depth + 1) for part in (*item.keys(), *item.values()))
        elif isinstance(item, list):
            pending.extend((part, depth + 1) for part in item)
        elif isinstance(item, str):
            if "\x00" in item:
                raise ValueError("JSON 字符串含 NUL")
            item.encode("utf-8")
        elif isinstance(item, float) and not isfinite(item):
            raise ValueError("JSON 数值须为有限数")
    return value


def _directory_identity(path):
    from workflow_v2 import reject_reparse_ancestors

    reject_reparse_ancestors(path)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"预期为普通目录：{path}")
    return info.st_dev, info.st_ino


@contextmanager
def _batch_lock(directory):
    """Serialize cooperating writers using the physical parent, outside the run."""
    parent = directory.parent
    identity = _directory_identity(parent)
    if os.name == "nt":
        import msvcrt

        lock_path = parent / ".reader-batch.lock"
        before = _regular_stamp(lock_path) if lock_path.exists() else None
        from workflow_v2 import reject_reparse_ancestors

        reject_reparse_ancestors(lock_path)
        with lock_path.open("a+b") as stream:
            opened = _file_stamp(os.fstat(stream.fileno()))
            if opened != _regular_stamp(lock_path) or (before is not None and opened != before):
                raise ValueError("锁文件身份已变化")
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            try:
                if _directory_identity(parent) != identity:
                    raise ValueError("运行的父目录身份已变化")
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != identity or _directory_identity(parent) != identity:
                raise ValueError("运行的父目录身份已变化")
            yield
        finally:
            os.close(fd)


def batch_path(path):
    from workflow_v2 import reject_reparse_ancestors

    reject_reparse_ancestors(path)
    return path.resolve(strict=True)


def batch_json(path):
    from dispatch_prompt import unique_fields
    from materials import bounded_bytes

    path = batch_path(path)
    if not path.is_file():
        raise ValueError(f"预期为 JSON 文件：{path}")
    return object_value(json.loads(bounded_bytes(path, BATCH_JSON_LIMIT), object_pairs_hook=unique_fields), path.name)


def batch_completion(ledger):
    from workflow_v2 import fingerprint

    return {"schema": ledger["schema"], "run_id": ledger["run_id"], "batch_sha256": fingerprint(ledger)}


def _batch_draft_mode(ledger):
    from workflow_v2 import CARD_RULES_VERSION

    if "draft_mode" not in ledger and "card_rules_version" not in ledger:
        return "slice"
    if (ledger.get("draft_mode") != "card" or ledger["schema"] != BATCH_SCHEMA
            or type(ledger.get("card_rules_version")) is not int
            or ledger["card_rules_version"] != CARD_RULES_VERSION):
        raise ValueError("批次草稿模式或卡片规则版本无效")
    return "card"


def load_batch(directory):
    from workflow_v2 import canonical

    directory = batch_path(directory)
    marker, ledger = (_load_run_object(directory / name) for name in ("complete.json", "batch.json"))
    if (ledger.get("schema") not in (LEGACY_BATCH_SCHEMA, BATCH_SCHEMA)
            or canonical(marker) != canonical(batch_completion(ledger))):
        raise ValueError("批次清单和完整标记不匹配")
    if not re.fullmatch(r"[0-9a-f]{32}", nonempty(ledger.get("run_id"), "run_id")):
        raise ValueError("运行号无效")
    nonempty(ledger.get("question"), "批次问题")
    entries = sequence(ledger.get("tasks"), "batch tasks")
    seen = set()
    for entry in entries:
        entry = object_value(entry, "batch task")
        task_id = entry.get("task_id")
        publication, kind, _ = normalize_publication(entry.get("publication"))
        if (entry.get("publication") != publication or task_id != "p-" + publication.lower()
                or task_id in seen or entry.get("kind") != kind
                or type(entry.get("row")) is not int or entry["row"] < 1
                or type(entry.get("generation")) is not int or entry["generation"] < 1):
            raise ValueError("运行清单的任务身份、类型、物理行号或代次无效")
        seen.add(task_id)
    if type(ledger.get("candidate_count")) is not int or ledger["candidate_count"] < len(entries):
        raise ValueError("运行清单文献分母无效")
    if "count_known" in ledger and (type(ledger["count_known"]) is not bool
                                    or type(ledger.get("candidate_count_lower_bound")) is not int
                                    or ledger["candidate_count_lower_bound"] != ledger["candidate_count"]):
        raise ValueError("运行清单文献总数状态无效")
    policy = batch_policy(ledger)
    if _batch_draft_mode(ledger) == "card" and policy["mode"] == "strict":
        raise ValueError("card 与 strict 不可混用")
    return directory, ledger


def _load_run_object(path):
    raw, _ = _read_regular(path, BATCH_JSON_LIMIT)
    return object_value(_strict_json(raw), path.name)


def _init_anchor(ledger):
    from workflow_v2 import fingerprint

    return fingerprint({"kind": "batch_card_init_anchor", **batch_completion(ledger)})


def _checked_hash(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError(f"{label} 须为小写 SHA-256 十六进制")
    return value


def _card_source_paths(ledger, sources, anchor):
    if anchor is not None and _checked_hash(anchor, "--anchor-sha256") != _init_anchor(ledger):
        raise ValueError("外部批准锚点与当前批次不符")
    if anchor is None and not sources:
        raise ValueError("card 须传 --anchor-sha256 或按确认次序逐项传 --source")
    approved = sequence(ledger.get("inputs"), "批次输入")
    current = ([batch_path(Path(path)) for path in sources] if sources
               else [Path(nonempty(path, "批次输入")) for path in approved])
    if not current or list(map(str, current)) != approved:
        raise ValueError("外部输入与清单的有序范围不符")
    return current


def _run_inventory(directory, ledger, *, resuming=False):
    """Recheck the closed run tree without opening any record or draft contents."""
    identities = {directory: _directory_identity(directory)}
    entries = {batch_record_path(directory, row) for row in ledger["tasks"]}
    drafts = {directory / "drafts" / (row["task_id"] + ".json")
              for row in ledger["tasks"] if row["kind"] == "technical"}
    if resuming:
        drafts = {directory / "drafts" / (key + ".json") for key in ledger.get("carried_drafts", {})}
    expected = entries | drafts
    top = {item.name for item in directory.iterdir()}
    required = {"batch.json"} if resuming else BATCH_FILES | set(BATCH_FOLDERS)
    allowed = required | set(BATCH_FOLDERS)
    if not required <= top <= allowed:
        raise ValueError("运行目录有缺项或未知项，保留现场并核对")
    stamps = {directory / name: _regular_stamp(directory / name) for name in required & BATCH_FILES}
    for name in BATCH_FOLDERS:
        if name not in top:
            continue
        folder = directory / name
        identities[folder] = _directory_identity(folder)
        for path in folder.iterdir():
            if path not in expected:
                raise ValueError(f"运行目录有未知片段或文件：{path.name}")
            stamps[path] = _regular_stamp(path)
    if not resuming and not entries <= stamps.keys():
        raise ValueError("运行目录缺少清单记录")
    return identities, stamps


def batch_policy(ledger):
    from workflow_v2 import REVIEW_MODES, REVIEW_PLAN_VERSION, fingerprint

    if ledger["schema"] == LEGACY_BATCH_SCHEMA:
        if "review_policy" in ledger:
            raise ValueError("历史批次不得含新版复核策略")
        return {"version": REVIEW_PLAN_VERSION, "mode": "strict", "seed": fingerprint(ledger["run_id"]), "required": []}
    policy = object_value(ledger.get("review_policy"), "复核策略")
    if (set(policy) != {"version", "mode", "seed", "required"}
            or type(policy["version"]) is not int or policy["version"] != REVIEW_PLAN_VERSION
            or policy["mode"] not in REVIEW_MODES or not isinstance(policy["seed"], str)
            or re.fullmatch(r"[0-9a-f]{64}", policy["seed"]) is None):
        raise ValueError("新版复核策略无效")
    rows = sequence(policy["required"], "预登记")
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"task_id", "reason"}:
            raise ValueError("预登记字段无效")
    if rows != review_requirements(ledger["tasks"], [(row["task_id"], row["reason"]) for row in rows]):
        raise ValueError("预登记须使用规范任务号")
    return policy


def review_requirements(entries, requirements):
    by_selector = {key: entry for entry in entries for key in (entry["task_id"], entry["publication"].casefold())}
    result, seen = [], set()
    for selector, reason in requirements:
        entry = by_selector.get(nonempty(selector, "复核任务号或公开号").strip().casefold())
        if entry is None or entry["kind"] != "technical":
            raise ValueError(f"复核登记仅接受本批技术件：{selector}")
        task_id = entry["task_id"]
        if task_id in seen:
            raise ValueError(f"重复复核登记：{task_id}")
        seen.add(task_id)
        result.append({"task_id": task_id, "reason": nonempty(reason, "复核理由").strip()})
    return result


def previous_review_policy(prior, registrations, no_additions):
    from dispatch_prompt import verify_review_registrations
    from workflow_v2 import fingerprint

    policy = batch_policy(prior)
    if registrations is not None:
        if prior["schema"] != BATCH_SCHEMA or no_additions:
            raise ValueError("登记导入仅用于新版旧运行，且与 --previous-no-additions 互斥")
        exported = batch_json(registrations)
        additions = verify_review_registrations(exported, prior["run_id"], batch_completion(prior)["batch_sha256"],
                                                policy, prior["tasks"])
        required = [*policy["required"], *({"task_id": row["task_id"], "reason": row["reason"]} for row in additions)]
        return {**policy, "required": required}, {"revision": len(additions), "sha256": fingerprint(exported)}
    if prior["schema"] == BATCH_SCHEMA and not no_additions:
        raise ValueError("请导入旧运行最新的 --previous-registrations，或明确确认 --previous-no-additions")
    return policy, None


def batch_count_known(ledger):
    if "count_known" in ledger:
        return ledger["count_known"]
    # Older ledgers counted traditional files even when their text was unavailable.
    return all(issue["code"] not in {"unresolved_source", "unrecognized_input"}
               or Path(issue["path"]).suffix.lower() in TRADITIONAL
               for issue in ledger["source_issues"])


def batch_record_path(directory, entry):
    return directory / ("design" if entry["kind"] == "design" else "records") / (entry["task_id"] + ".json")


def _rediscover_batch_sources(ledger, *, allow_missing=False):
    inputs, current, notices = batch_discover([Path(path) for path in ledger["inputs"]], allow_missing=allow_missing)
    sources = ledger["sources"]
    if ([str(path) for path in inputs] != ledger["inputs"] or [str(path) for path in current] != [s["path"] for s in sources]
            or notices != ledger["notices"]):
        raise ValueError("批次输入范围在核验期间变化，请重新检查")
    return current


def verify_batch_sources(ledger, *, allow_missing=False, source_state=None):
    current = _rediscover_batch_sources(ledger, allow_missing=allow_missing)
    sources = ledger["sources"]
    if source_state is not None:
        from materials import MAX_BATCH_BYTES
        from workflow_v2 import digest_bytes

        for path, ref in zip(current, sources):
            raw, stamp = _read_regular(path, MAX_BATCH_BYTES)
            if (digest_bytes(raw), stamp) != source_state.get(path) or ref["sha256"] != source_state[path][0]:
                raise ValueError(f"批次原件在发布前变化：{path}")
        return
    reader = FileReader()
    if any(reader.digest(path) != ref["sha256"] for path, ref in zip(current, sources)):
        raise ValueError("批次原件在核验期间变化，请重新检查")


def carried_batch_drafts(previous_dir, prior, ledger, records):
    from dispatch_prompt import DRAFT_BINDING
    from workflow_v2 import canonical, check_reading, fingerprint, is_reparse

    old_tasks = {entry["task_id"]: entry for entry in prior["tasks"]}
    old_sources = {ref["path"]: ref["sha256"] for ref in prior["sources"]}
    unresolved_sources = {issue["path"] for issue in prior["source_issues"] + ledger["source_issues"]
                          if issue["code"] in {"identity_conflict", "unresolved_source", "traditional_text_pending"}}
    carried, provenance = {}, {}
    for entry in ledger["tasks"]:
        task_id = entry["task_id"]
        old = old_tasks.get(task_id)
        new_record = records[task_id]
        dependencies = ("publication", "kind", "sheet", "row", "generation", "source", "content_sha256")
        if (old is None or entry["kind"] != "technical" or entry["source"] in unresolved_sources
                or any(old.get(key) != entry[key] for key in dependencies)):
            continue
        if old_sources.get(entry["source"]) != old.get("source_sha256"):
            continue
        path = previous_dir / "drafts" / (task_id + ".json")
        if not path.exists() and not is_reparse(path):
            continue
        expected = {**new_record, "run_id": prior["run_id"], "source_sha256": old["source_sha256"]}
        expected.pop("record_sha256")
        if prior["schema"] == LEGACY_BATCH_SCHEMA:
            expected.pop("review_protocol", None)
        expected["record_sha256"] = fingerprint(expected)
        if expected["record_sha256"] != old.get("record_sha256"):
            continue
        try:
            if canonical(batch_json(batch_record_path(previous_dir, old))) != canonical(expected):
                continue
            draft = batch_json(path)
        except (OSError, ValueError):
            continue
        baseline = check_reading(expected)
        assessed = check_reading(expected, draft)
        # Source warnings and unresolved references are re-derived from the same original.
        # Any additional issue indicates that the old draft itself is unsafe to carry.
        if (Counter(assessed["issues"]) - Counter(baseline["issues"])
                or (assessed["missing_claims"] == baseline["missing_claims"]
                    and assessed["missing_sections"] == baseline["missing_sections"])):
            continue
        carried[task_id] = {**{key: new_record[key] for key in DRAFT_BINDING},
                            "claims": draft["claims"], "sections": draft["sections"]}
        provenance[task_id] = {"record_sha256": expected["record_sha256"], "draft_sha256": fingerprint(draft)}
    return carried, provenance


def _validate_new_batch_output(output, inputs, previous_dir, *, resume=False):
    from workflow_v2 import ensure_outside_skill_dir, path_is_within

    output = ensure_outside_skill_dir(output)
    if output.exists() and not resume:
        raise ValueError("--output 必须为全新运行目录；未完成目录须保留或换新路径重试")
    if path_is_within(output, inputs) or any(path_is_within(path, (output,)) for path in inputs):
        raise ValueError("运行目录须在输入目录之外，且不能包含原件")
    if previous_dir is not None and path_is_within(output, (previous_dir,)):
        raise ValueError("--output 不得位于旧运行目录内")
    return output


def batch_init(paths, output, *, question, confirmed, previous=None, review_mode=None, require_review=(),
               previous_registrations=None, previous_no_additions=False, draft_mode=None, resume_init=False,
               previous_sources=(), previous_anchor_sha256=None):
    from workflow_v2 import sync_directory

    if not confirmed:
        raise ValueError("请先核对 scope-preview 和用户批准范围，再提供 --confirmed")
    nonempty(question, "question")
    inputs = [batch_path(path) for path in paths]
    previous_dir = batch_path(previous) if previous is not None else None
    output = _validate_new_batch_output(output, inputs, previous_dir, resume=resume_init)
    if resume_init and not output.is_dir():
        raise ValueError("--resume-init 须指定含 batch.json 的未提交运行目录")
    output.parent.mkdir(parents=True, exist_ok=True)
    with _batch_lock(output):
        output = _validate_new_batch_output(output, inputs, previous_dir, resume=resume_init)
        expected_identity = _directory_identity(output) if resume_init else None
        partial = _load_run_object(output / "batch.json") if resume_init else None
        if partial is not None and (output / "complete.json").exists():
            raise ValueError("已完成批次不可恢复初始化")
        ledger, encoded, drafts, plan, source_state, prior_state = _prepare_batch(
            inputs, question=question, previous_dir=previous_dir, review_mode=review_mode,
            require_review=require_review, previous_registrations=previous_registrations,
            previous_no_additions=previous_no_additions, draft_mode=draft_mode, partial=partial,
            previous_sources=previous_sources, previous_anchor_sha256=previous_anchor_sha256)
        from workflow_v2 import canonical, write_new

        if partial is not None and canonical(partial) != canonical(ledger):
            raise ValueError("未完成清单与原参数或原件不一致，请保留现场并换新路径")
        expected = {batch_record_path(output, row): encoded[row["task_id"]] for row in ledger["tasks"]}
        expected.update({output / "drafts" / (key + ".json"): canonical(draft) + b"\n"
                         for key, draft in drafts.items()})
        if partial is None:
            output.mkdir(mode=0o700)
            expected_identity = _directory_identity(output)
        try:
            if partial is None:
                write_new(output / "batch.json", canonical(ledger) + b"\n")
            identities, stamps = _run_inventory(output, ledger, resuming=True)
            if identities[output] != expected_identity:
                raise ValueError("运行目录身份变化")
            for path in stamps.keys() & expected.keys():
                if _read_regular(path, BATCH_JSON_LIMIT)[0] != expected[path]:
                    raise ValueError(f"未完成运行的文件与预期字节不符：{path.name}")
            for folder in BATCH_FOLDERS:
                (output / folder).mkdir(exist_ok=True)
            for path, raw in expected.items():
                if path not in stamps:
                    write_new(path, raw, sync=False)
            for folder in BATCH_FOLDERS:
                sync_directory(output / folder)
            final_identities, final_stamps = _run_inventory(output, ledger, resuming=True)
            if (any(final_identities.get(path) != identity for path, identity in identities.items())
                    or not expected.keys() <= final_stamps.keys()
                    or canonical(_load_run_object(output / "batch.json")) != canonical(ledger)):
                raise ValueError("运行目录或清单在提交前变化")
            for path, raw in expected.items():
                if _read_regular(path, BATCH_JSON_LIMIT)[0] != raw:
                    raise ValueError(f"运行文件在提交前变化：{path.name}")
            if prior_state is not None:
                old_dir, old_ledger, old_inventory = prior_state
                if (_run_inventory(old_dir, old_ledger) != old_inventory
                        or canonical(load_batch(old_dir)[1]) != canonical(old_ledger)):
                    raise ValueError("前批运行在结转提交前变化")
            verify_batch_sources(ledger, source_state=source_state)
            if _run_inventory(output, ledger, resuming=True) != (final_identities, final_stamps):
                raise ValueError("运行目录在原件核验后变化")
            write_new(output / "complete.json", canonical(batch_completion(ledger)) + b"\n")
        except (OSError, ValueError, RuntimeError):
            if partial is None:
                with suppress(OSError, ValueError):
                    if _directory_identity(output) == expected_identity:
                        output.rmdir()
            raise
    technical_count = len(plan["tasks"])
    result = {"kind": "batch_initialized", "output": str(output), "run_id": ledger["run_id"],
              **batch_count_fields(ledger["candidate_count"], ledger["count_known"]),
              "technical_count": technical_count, "design_count": len(ledger["tasks"]) - technical_count,
              "review_plan": plan, "source_issues": ledger["source_issues"], "notices": ledger["notices"]}
    if ledger.get("draft_mode") == "card":
        result["init_anchor_sha256"] = _init_anchor(ledger)
        result["formal_ready"] = False
    elif draft_mode is None and technical_count > 10:
        result["hint"] = "获准本机逐件精读时可考虑 --draft-mode card"
    return result


def _prepare_batch(inputs, *, question, previous_dir, review_mode, require_review, previous_registrations,
                   previous_no_additions, draft_mode, partial, previous_sources, previous_anchor_sha256):
    from workflow_v2 import (
        CARD_RULES_VERSION,
        REVIEW_MODES,
        REVIEW_PLAN_VERSION,
    )

    _, prior = load_batch(previous_dir) if previous_dir is not None else (None, None)
    previous_mode = _batch_draft_mode(prior) if prior is not None else "slice"
    requested = draft_mode or previous_mode
    if requested not in ("slice", "card"):
        raise ValueError("未知草稿模式")
    is_card = requested == "card"
    old_paths = None
    if prior is not None and previous_mode == "card":
        old_paths = _card_source_paths(prior, previous_sources, previous_anchor_sha256)
        if previous_registrations is not None:
            raise ValueError("card 前批没有宿主登记")
    elif previous_sources or previous_anchor_sha256 is not None:
        raise ValueError("前批来源参数仅用于 card 前批")
    if prior is None and (previous_registrations is not None or previous_no_additions):
        raise ValueError("旧运行的登记选项须配合 --previous")
    inherited, registration_import = None, None
    if prior is not None:
        if previous_mode != requested:
            if previous_registrations is not None:
                raise ValueError("草稿模式切换不接受前批宿主登记")
            inherited = batch_policy(prior)
        elif previous_mode == "card":
            inherited = batch_policy(prior)
        else:
            inherited, registration_import = previous_review_policy(
                prior, previous_registrations, previous_no_additions)
    default_mode = inherited["mode"] if inherited is not None else "standard"
    mode = default_mode if review_mode is None else review_mode
    if mode not in REVIEW_MODES:
        raise ValueError("未知复核模式")
    if is_card and (mode == "strict" or inherited is not None and inherited["mode"] == "strict"):
        raise ValueError("card 与 strict 不可混用，strict 前批不得改为 card")
    run_id = uuid.uuid4().hex if partial is None else nonempty(partial.get("run_id"), "run_id")
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("未完成运行号无效")
    seed = (inherited["seed"] if inherited is not None else os.urandom(32).hex()) if partial is None else (
        _checked_hash(object_value(partial.get("review_policy"), "复核策略").get("seed"), "复核种子"))
    if inherited is not None and seed != inherited["seed"]:
        raise ValueError("未完成运行种子与前批不符")
    encoded: dict[str, bytes] = {}
    source_state: dict | None = {} if is_card else None
    parsed: dict = {}
    same_prior = prior if previous_mode == requested else None
    ledger, records = build_batch(inputs, run_id, previous=same_prior["tasks"] if same_prior else (),
                                  strict_identity=True,
                                  question_changed=same_prior is not None and same_prior["question"] != question,
                                  card_mode=is_card, encoded=encoded, source_state=source_state, parsed=parsed)
    if is_card:
        ledger.update(draft_mode="card", card_rules_version=CARD_RULES_VERSION)
    if not ledger["tasks"] and not ledger["source_issues"]:
        raise ValueError("没有候选文献")
    ledger["question"] = question
    ledger["previous_run_id"] = prior["run_id"] if prior else None
    technical_ids = {entry["task_id"] for entry in ledger["tasks"] if entry["kind"] == "technical"}
    inherited_rows = inherited["required"] if inherited is not None else []
    requirements = [(row["task_id"], row["reason"]) for row in inherited_rows if row["task_id"] in technical_ids]
    policy = {"version": REVIEW_PLAN_VERSION, "mode": mode, "seed": seed,
              "required": review_requirements(ledger["tasks"], [*requirements, *require_review])}
    ledger["review_policy"] = policy
    if registration_import is not None and same_prior is not None:
        ledger["previous_registrations"] = registration_import
    drafts = {}
    prior_state = None
    if previous_dir is not None and same_prior is not None and same_prior["question"] == question:
        if is_card:
            prior_inventory = _run_inventory(previous_dir, same_prior)
            drafts, provenance = _carry_cards(previous_dir, same_prior, ledger, records, old_paths, prior_inventory)
            if drafts:
                prior_state = (previous_dir, same_prior, prior_inventory)
        else:
            verify_batch_sources(ledger)
            drafts, provenance = carried_batch_drafts(previous_dir, same_prior, ledger, records)
        if provenance:
            ledger["carried_drafts"] = provenance
    originals = {key: records[key] for key in technical_ids}
    plan = _batch_plan(ledger, originals, drafts=drafts)
    return ledger, encoded, drafts, plan, source_state, prior_state


def batch_impact(approved, current):
    before = {entry["task_id"]: entry for entry in approved["tasks"]}
    after = {entry["task_id"]: entry for entry in current["tasks"]}
    changed, source_only = [], []
    for task_id, entry in before.items():
        new = after.get(task_id)
        if new is None:
            continue
        if any(entry[key] != new[key] for key in ("source", "content_sha256")):
            changed.append(task_id)
        elif entry["source_sha256"] != new["source_sha256"]:
            source_only.append(task_id)
    return {"added": [key for key in after if key not in before], "removed": [key for key in before if key not in after],
            "changed": changed, "source_only": source_only,
            "scope_changed": (batch_count_known(approved) != current["count_known"]
                              or any(approved[key] != current[key] for key in ("sources", "notices", "candidate_count")))}


def select_batch_task(entries, selector):
    if selector is None:
        return None
    if re.fullmatch(r"[1-9][0-9]{0,4}", selector) and int(selector) <= len(entries):
        return entries[int(selector) - 1]["task_id"]
    if any(entry["task_id"] == selector for entry in entries):
        return selector
    raise ValueError(f"未找到该批次的任务：{selector}")


def batch_scope(ledger):
    """Supply local expectations to compare with an independently approved host scope."""
    if _batch_draft_mode(ledger) == "card":
        raise ValueError("card 批次不适用宿主正式验收")
    fields = ("task_id", "publication", "kind", "generation", "source_sha256", "record_sha256")
    excluded = [{**{key: entry[key] for key in fields}, "run_id": ledger["run_id"],
                 "version": normalize_publication(entry["publication"])[2]}
                for entry in ledger["tasks"] if entry["kind"] == "design"]
    return {"question": ledger["question"], "excluded": excluded}


def first_batch_gap(view, entries, source_issues, sources):
    first = next((item for item in view if item.get("issue")
                  or item["kind"] == "technical" and not item["assessment"]["text_complete"]), None)
    location = entries.get(first["task_id"]) if first is not None else None
    sheet_ranks = {source["path"]: {sheet: rank for rank, sheet in enumerate(source.get("sheet_order", []))}
                   for source in sources}
    detailed_paths = {issue["path"] for issue in source_issues if issue["code"] == "invalid_source_row"}

    def position(path, item):
        ranks = sheet_ranks.get(path, {})
        row = item.get("row")
        return os.path.normcase(path), ranks.get(item.get("sheet"), -1), row if type(row) is int else 0

    candidates = (issue for issue in source_issues
                  if issue["code"] != "unresolved_source" or issue["path"] not in detailed_paths)
    issue = min(candidates, key=lambda item: position(item["path"], item), default=None)
    if issue is not None and (location is None or position(issue["path"], issue) <= position(location["source"], location)):
        return {"task_id": None, "next_entry": None, "issue": issue}
    if first is None:
        return None
    gap = {"task_id": first["task_id"], "next_entry": (first["assessment"] or {}).get("next_entry")}
    if "issue" in first:
        gap["issue"] = first["issue"]
    return gap


class CardRunError(ValueError):
    def __init__(self, message, impact=None):
        super().__init__(message)
        self.impact = impact or {"scope_changed": True}


def _batch_plan(ledger, originals, *, drafts=None, checks=None, preview=(), clone_risks=None):
    from workflow_v2 import (
        batch_review_plan,
        card_reading_plan,
        check_card,
        cross_card_clone_risks,
    )

    card = _batch_draft_mode(ledger) == "card"
    policy = batch_policy(ledger)
    if preview:
        additions = review_requirements(ledger["tasks"], preview)
        added_ids = {row["task_id"] for row in additions}
        if any(row["task_id"] in added_ids for row in policy["required"]):
            raise ValueError("该任务已预登记")
        policy = {**policy, "required": [*policy["required"], *additions]}
    plans = {key: card_reading_plan(record) for key, record in originals.items()} if card else {}
    if card:
        input_records = {key: {**record, "warnings": [*record["warnings"],
                         *(f'{defect["id"]} {defect["code"]}' for defect in plans[key]["all_defects"])]}
                         for key, record in originals.items()}
    else:
        input_records = originals
    result = batch_review_plan(ledger["tasks"], input_records, policy, [],
                               complete=(batch_count_known(ledger) and not ledger["source_issues"]
                                         and ledger["candidate_count"] == len(ledger["tasks"])))
    if card:
        drafts = drafts or {}
        if checks is None:
            checks = {key: check_card(originals[key], draft, plan=plans[key]) for key, draft in drafts.items()}
        signals = {key: list(check.get("risk_signals", [])) for key, check in checks.items()}
        for risk in cross_card_clone_risks(originals, drafts) if clone_risks is None else clone_risks:
            for key in risk["task_ids"]:
                signals.setdefault(key, []).append(risk)
        for key, row in result["tasks"].items():
            row.update(original_selected=row["selected"], local_risk_signals=signals.get(key, []))
            if row["local_risk_signals"]:
                row["selected"] = True
        if result["complete"]:
            result["planned_count"] = sum(row["selected"] is True for row in result["tasks"].values())
        result["formal_ready"] = False
    return result


def _carry_cards(previous_dir, prior, ledger, records, old_paths, old_inventory):
    from workflow_v2 import canonical, check_card, fingerprint

    _, old_files, _ = batch_discover(old_paths, allow_missing=True)
    discovered = set(map(str, old_files))
    _, old_stamps = old_inventory
    old_entries = {entry["task_id"]: entry for entry in prior["tasks"]}
    old_sources = {source["path"]: source["sha256"] for source in prior["sources"]}
    drafts, provenance = {}, {}
    for entry in ledger["tasks"]:
        task_id = entry["task_id"]
        old = old_entries.get(task_id)
        path = previous_dir / "drafts" / (task_id + ".json")
        if (old is None or entry["kind"] != "technical" or path not in old_stamps
                or entry["source"] not in discovered or old_sources.get(entry["source"]) != entry["source_sha256"]
                or any(old.get(key) != entry[key] for key in
                       ("kind", "publication", "source", "sheet", "row", "generation", "content_sha256", "source_sha256"))):
            continue
        new = records[task_id]
        expected = {**new, "run_id": prior["run_id"]}
        expected.pop("record_sha256")
        expected["record_sha256"] = fingerprint(expected)
        record_path = batch_record_path(previous_dir, old)
        if (expected["record_sha256"] != old["record_sha256"]
                or _read_regular(record_path, BATCH_JSON_LIMIT) != (canonical(expected) + b"\n", old_stamps[record_path])):
            continue
        try:
            draft = _read_card_draft(path, old_stamps[path])
        except (OSError, ValueError):
            continue
        if not check_card(expected, draft)["valid"]:
            continue
        updated = {**draft, "run_id": new["run_id"], "record_sha256": new["record_sha256"]}
        if check_card(new, updated)["valid"]:
            drafts[task_id] = updated
            provenance[task_id] = {"record_sha256": old["record_sha256"], "draft_sha256": fingerprint(draft)}
    if _run_inventory(previous_dir, prior) != old_inventory:
        raise ValueError("前批运行文件在结转时变化")
    return drafts, provenance


def _read_card_draft(path, stamp):
    from workflow_v2 import canonical

    raw, after = _read_regular(path, CARD_DRAFT_LIMIT)
    draft = object_value(_strict_json(raw), path.name)
    if after != stamp or raw != canonical(draft) + b"\n":
        raise ValueError(f"卡片须为 batch-save 写入的规范 JSON，且读取期间不得变化：{path.name}")
    return draft


def _card_view(directory, ledger, sources, anchor, *, selectors=None):
    from workflow_v2 import (
        canonical,
        card_reading_plan,
        check_card,
        cross_card_clone_risks,
        fingerprint,
    )

    if _batch_draft_mode(ledger) != "card":
        raise ValueError("该命令仅适用于 card 运行")
    impact = None
    try:
        roots = _card_source_paths(ledger, sources, anchor)
        root_directories = {path: _directory_identity(path) for path in roots if path.is_dir()}
        inventory = _run_inventory(directory, ledger)
        for name, value in (("batch.json", ledger), ("complete.json", batch_completion(ledger))):
            if _read_regular(directory / name, BATCH_JSON_LIMIT) != (
                canonical(value) + b"\n", inventory[1][directory / name]
            ):
                raise ValueError(f"运行清单字节不符：{name}")
        encoded, source_state = {}, {}
        current, originals = build_batch(roots, ledger["run_id"], previous=ledger["tasks"], card_mode=True,
                                         encoded=encoded, source_state=source_state)
        impact = batch_impact(ledger, current)
        compared_fields = ("inputs", "sources", "tasks", "candidate_count", "candidate_count_lower_bound",
                           "count_known", "source_issues", "notices")
        if any(canonical(ledger.get(key)) != canonical(current[key]) for key in compared_fields):
            raise ValueError("有序任务、原件或当前范围已变化")
        if selectors is not None and (not current["count_known"]
                or any(type(issue.get("row")) is not int or issue["row"] < 1
                       or issue["code"] != "invalid_source_row" for issue in current["source_issues"])):
            raise ValueError("存在全局材料缺口，须先核对范围")
        selected = None if selectors is None else [select_batch_task(ledger["tasks"], item) for item in selectors]
        if selected is not None and (not selected or len(set(selected)) != len(selected)):
            raise ValueError("任务列表为空或含重复任务")
        technical, designs, checked_files = [], [], {}
        for index, entry in enumerate(ledger["tasks"], 1):
            task_id = nonempty(entry["task_id"], "task_id")
            if selected is not None and task_id not in selected:
                continue
            record = originals[task_id]
            record_path = batch_record_path(directory, entry)
            raw, stamp = _read_regular(record_path, BATCH_JSON_LIMIT)
            if raw != encoded[task_id] or stamp != inventory[1][record_path]:
                raise ValueError(f"任务记录字节与原件核对不符：{task_id}")
            checked_files[record_path] = (raw, stamp)
            row = {key: record[key] for key in ("publication", "version", "title", "task_id")}
            row.update(seq=index, biblio=record.get("biblio", {}))
            if entry["kind"] == "design":
                designs.append(row)
                continue
            draft_path = directory / "drafts" / (task_id + ".json")
            draft = None
            if draft_path in inventory[1]:
                present_draft = _read_card_draft(draft_path, inventory[1][draft_path])
                checked_files[draft_path] = (canonical(present_draft) + b"\n", inventory[1][draft_path])
                draft = present_draft
            plan = card_reading_plan(record)
            check = check_card(record, draft, plan=plan)
            row.update(record=record, record_sha256=record["record_sha256"], plan=plan, card_check=check,
                       draft_sha256=fingerprint(draft) if draft is not None else None, draft=draft)
            technical.append(row)
        _rediscover_batch_sources(ledger, allow_missing=True)
        if any(_regular_stamp(path) != stamp for path, (_, stamp) in source_state.items()):
            raise ValueError("批次原件在任务核验期间变化")
        if _run_inventory(directory, ledger) != inventory:
            raise ValueError("运行目录在核验期间变化")
    except (OSError, TypeError, ValueError, KeyError) as exc:
        raise CardRunError(str(exc), impact) from exc
    count = ledger["candidate_count"]
    known = ledger["count_known"]
    snapshot = {"run_id": ledger["run_id"], "draft_mode": "card", "card_rules_version": ledger["card_rules_version"],
                **batch_count_fields(count, known), "batch_sha256": batch_completion(ledger)["batch_sha256"],
                "technical_tasks": technical, "design_tasks": designs, "source_issues": current["source_issues"],
                "cross_card_risks": [], "host_verified": False, "sources_verified": True}
    if selected is None:
        snapshot["cross_card_risks"] = cross_card_clone_risks(
            originals, {row["task_id"]: row["draft"] for row in technical if row["card_check"]["valid"]})
    return {"snapshot": snapshot, "ledger": ledger, "impact": impact, "originals": originals,
            "root_directories": root_directories,
            "inventory": inventory, "checked_files": checked_files, "source_state": source_state}


def _recheck_card_view(directory, view, *, same_draft=None):
    """Re-read disk under the write lock without trusting or rebuilding parsed sources."""
    from workflow_v2 import canonical

    ledger = view["ledger"]
    verify_batch_sources(ledger, source_state=view["source_state"])
    inventory = _run_inventory(directory, ledger)
    expected_dirs, expected_stamps = view["inventory"]
    checked = view["checked_files"]
    already_saved = False
    if same_draft is not None:
        path, raw = same_draft
        actual_stamp = inventory[1].get(path)
        if actual_stamp is not None and actual_stamp != expected_stamps.get(path):
            if _read_regular(path, CARD_DRAFT_LIMIT) != (raw, actual_stamp):
                raise ValueError("并发卡片内容不同，原稿已保留")
            expected_stamps = {**expected_stamps, path: actual_stamp}
            checked = {**checked, path: (raw, actual_stamp)}
            already_saved = True
    actual_dirs, actual_stamps = inventory
    for actual, expected in ((actual_dirs, expected_dirs), (actual_stamps, expected_stamps)):
        changed = next((path for path in sorted(actual.keys() | expected.keys())
                        if actual.get(path) != expected.get(path)), None)
        if changed is not None:
            raise ValueError(f"核验后运行项发生变化：{changed.relative_to(directory)}")
    for name, value in (("batch.json", ledger), ("complete.json", batch_completion(ledger))):
        if _read_regular(directory / name, BATCH_JSON_LIMIT) != (canonical(value) + b"\n", actual_stamps[directory / name]):
            raise ValueError(f"核验后清单字节发生变化：{name}")
    for path, expected in checked.items():
        if _read_regular(path, BATCH_JSON_LIMIT) != expected:
            raise ValueError(f"核验后运行文件字节发生变化：{path.relative_to(directory)}")
    if _run_inventory(directory, ledger) != inventory:
        raise ValueError("运行目录在复验期间变化")
    return already_saved


def _card_review_plan(view, preview=()):
    snapshot, ledger = view["snapshot"], view["ledger"]
    technical = snapshot["technical_tasks"]
    checks = {row["task_id"]: row["card_check"] for row in technical}
    drafts = {row["task_id"]: row["draft"] for row in technical if row["card_check"]["valid"]}
    originals = {key: value for key, value in view["originals"].items() if value["kind"] == "technical"}
    return _batch_plan(ledger, originals, checks=checks, drafts=drafts, preview=preview,
                       clone_risks=snapshot["cross_card_risks"])


def _card_status(view, preview=()):
    snapshot, ledger = view["snapshot"], view["ledger"]
    technical = snapshot["technical_tasks"]
    checks = {row["task_id"]: row["card_check"] for row in technical}
    unread = {row["task_id"] for row in technical if row["card_check"]["reading_coverage"] != "complete"}
    actionable = next((row for row in technical if row["task_id"] in unread
                       and row["card_check"]["source_integrity"] == "no_detected_defect"), None)
    gap_view = [{"task_id": row["task_id"], "kind": "technical",
                 "assessment": {"text_complete": (row["task_id"] not in unread
                                                 and row["card_check"]["source_integrity"] == "no_detected_defect"),
                                "next_entry": row["card_check"]["next_entry"]}} for row in technical]
    gap = first_batch_gap(gap_view, {row["task_id"]: row for row in ledger["tasks"]}, snapshot["source_issues"],
                          ledger["sources"])
    status_counts = {key: dict(Counter(check[key] for check in checks.values())) for key in
                     ("reading_coverage", "source_integrity", "conclusion_scope_status")}
    technical_count = sum(entry["kind"] == "technical" for entry in ledger["tasks"])
    return {"kind": "batch_card_check", "run_id": snapshot["run_id"], "formal_ready": False,
            **batch_count_fields(ledger["candidate_count"], ledger["count_known"]),
            "technical_count": technical_count, "design_count": len(ledger["tasks"]) - technical_count,
            "unread_tasks": [key for key in checks if key in unread],
            "status_counts": status_counts,
            "items": [{"task_id": row["task_id"], "assessment": checks[row["task_id"]]} for row in technical],
            "first_gap": gap,
            "next_actionable_task": actionable["task_id"] if actionable else None,
            "issues": list(snapshot["source_issues"]), "impact": view["impact"],
            "review_plan": _card_review_plan(view, preview)}


def batch_state(directory, *, task=None, draft_path=None, host=None, preview_review=(), sources=(), anchor_sha256=None):
    from dispatch_prompt import _assess_directory
    from workflow_v2 import batch_review_plan, canonical, check_reading, is_reparse

    directory, ledger = load_batch(directory)
    if _batch_draft_mode(ledger) == "card":
        if host is not None or draft_path is not None:
            raise ValueError("card 不接受宿主或 --draft，请用 batch-save")
        view = _card_view(directory, ledger, sources, anchor_sha256, selectors=[task] if task else None)
        report = _card_status(view, preview_review)
        selected = view["snapshot"]["technical_tasks"][0] if task and view["snapshot"]["technical_tasks"] else None
        return report, view["snapshot"]["technical_tasks"], selected, ledger
    if sources or anchor_sha256 is not None:
        raise ValueError("--source 与 --anchor-sha256 仅用于 card")
    current, records = build_batch([Path(path) for path in ledger["inputs"]], ledger["run_id"],
                                   schema=ledger["schema"], previous=ledger["tasks"])
    current["question"] = ledger["question"]
    current_tasks = {entry["task_id"]: entry for entry in current["tasks"]}
    approved_tasks = {entry["task_id"]: entry for entry in ledger["tasks"]}
    impact = batch_impact(ledger, current)
    issues = list(current["source_issues"])
    if impact["scope_changed"] or any(impact[key] for key in ("changed", "added", "removed", "source_only")):
        issues.append({"code": "source_scope_changed", "detail": "原件或范围已变，须重新获批并使用 --previous 建新代次"})
    if ledger["source_issues"] != current["source_issues"]:
        issues.append({"code": "scope_issues_changed", "detail": "原批准范围的材料缺口已变化，须重新核对"})
    approved_count_known = batch_count_known(ledger)
    count_known = approved_count_known and current["count_known"]
    if not count_known:
        issues.append({"code": "candidate_count_unknown", "detail": "文献总数未定，文献计数仅为已知下界"})
    if ledger["candidate_count"] != len(ledger["tasks"]):
        issues.append({"code": "unassigned_rows", "detail": "批准范围仍有无法定位为任务的文献行"})
    submitted = batch_json(draft_path) if draft_path is not None else None
    if submitted is not None and task is None:
        task = nonempty(submitted.get("task_id"), "draft task_id")
    selected = select_batch_task(ledger["tasks"], task)
    if submitted is not None and submitted.get("task_id") != selected:
        raise ValueError("显式草稿与所选任务不符")
    expected = {batch_record_path(directory, entry) for entry in ledger["tasks"]}
    for folder in ("records", "design", "drafts"):
        try:
            safe = batch_path(directory / folder)
        except FileNotFoundError:
            issues.append({"code": "run_folder_missing", "detail": f"运行目录缺少 {folder} 文件夹"})
            continue
        if not safe.is_dir():
            raise ValueError(f"运行目录缺少有效的 {folder} 文件夹")
        if folder != "drafts" and any(path not in expected for path in safe.iterdir()):
            issues.append({"code": "unexpected_record", "detail": f"{folder} 含清单范围外的记录"})
    summaries, items, selected_item = [], [], None
    originals = {}
    verified_records = 0
    ambiguous_sources = {issue["path"] for issue in issues if issue["code"] == "identity_conflict"}
    ambiguous_task_ids = {issue["task_id"] for issue in issues if issue["code"] == "identity_conflict"}
    for index, entry in enumerate(ledger["tasks"], 1):
        task_id = entry["task_id"]
        summary = {key: entry[key] for key in ("task_id", "publication", "kind", "sheet", "row", "generation")}
        summary.update(number=index, assessment=None)
        summaries.append(summary)
        record = records.get(task_id)
        try:
            if (record is None or canonical(current_tasks.get(task_id)) != canonical(entry)
                    or entry["source"] in ambiguous_sources or task_id in ambiguous_task_ids):
                raise ValueError("原件任务、物理位置或代次已变，须核对范围及同件来源")
            stored = batch_json(batch_record_path(directory, entry))
            if canonical(stored) != canonical(record):
                raise ValueError("单篇记录与原件重建结果不符")
        except (OSError, ValueError) as exc:
            issue = {"code": "record_unverified", "task_id": task_id, "detail": str(exc)}
            issues.append(issue)
            summary["issue"] = issue
            continue
        verified_records += 1
        if entry["kind"] == "technical":
            originals[task_id] = record
        summary["warnings"] = record["warnings"]
        saved = directory / "drafts" / (task_id + ".json")
        if entry["kind"] == "design":
            if (submitted is not None and task_id == selected) or saved.exists() or is_reparse(saved):
                issue = {"code": "design_draft", "task_id": task_id, "detail": "外观单列记录不能附技术实读草稿"}
                issues.append(issue)
                summary["issue"] = issue
            continue
        try:
            draft = submitted if task_id == selected and submitted is not None else (
                batch_json(saved) if saved.exists() or is_reparse(saved) else None)
        except (OSError, ValueError) as exc:
            issue = {"code": "draft_unavailable", "task_id": task_id, "detail": str(exc)}
            issues.append(issue)
            summary["issue"] = issue
            draft = None
        assessment = check_reading(record, draft)
        item = {"record": record, "draft": draft, "assessment": assessment}
        summary["assessment"] = assessment
        items.append(item)
        if task_id == selected and "issue" not in summary:
            selected_item = item
    verify_batch_sources(current, allow_missing=True)
    if selected is not None:
        view = [summary for summary in summaries if summary["task_id"] == selected]
    else:
        view = summaries
    source_gaps = current["source_issues"] if selected is None else []
    gap = first_batch_gap(view, approved_tasks, source_gaps, current["sources"])
    plan_complete = (count_known and not current["source_issues"] and not ledger["source_issues"]
                     and verified_records == len(ledger["tasks"])
                     and ledger["candidate_count"] == len(ledger["tasks"]) and not impact["scope_changed"])
    formal, _, plan = _assess_directory(items, host, ledger, originals, complete=plan_complete,
                                         allow_receipts=not issues and submitted is None)
    for summary in summaries:
        if summary["kind"] == "technical":
            summary["review"] = plan["tasks"][summary["task_id"]]
            summary["figures"] = "pending"
    formal_issues = formal["issues"] + (["批次范围、原件或任务有核验缺口"] if issues else [])
    report = {"kind": "batch_check", "schema": ledger["schema"], "run_id": ledger["run_id"],
              **batch_count_fields(ledger["candidate_count"], count_known),
              "approved_count_known": approved_count_known, "current_count_known": current["count_known"],
              "current_candidate_count": current["candidate_count"],
              "current_candidate_count_lower_bound": current["candidate_count_lower_bound"],
              "denominator": ledger["candidate_count"] if count_known else None,
              "technical_count": sum(e["kind"] == "technical" for e in summaries),
              "design_count": sum(e["kind"] == "design" for e in summaries),
              "text_complete_count": sum(item["assessment"]["text_complete"] is True for item in items),
              "tasks": view, "impact": impact, "issues": issues, "first_gap": gap, "review_plan": plan,
              "formal_ready": not issues and submitted is None and formal["formal_ready"], "formal_issues": formal_issues}
    if preview_review:
        policy = batch_policy(ledger)
        proposal = review_requirements(ledger["tasks"], preview_review)
        added = [{"task_id": task_id, "reason": row["added"]} for task_id, row in plan["tasks"].items()
                 if row["added"] is not None]
        if {row["task_id"] for row in proposal} & {row["task_id"] for row in [*policy["required"], *added]}:
            raise ValueError("预览含已登记任务")
        hypothetical = batch_review_plan(ledger["tasks"], originals, policy, [*added, *proposal],
                                         complete=plan["complete"])
        report["review_preview"] = {"effective": False, "proposed": proposal,
                                    "complete": hypothetical["complete"], "basis": plan["registration_basis"],
                                    "planned_count": hypothetical["planned_count"]}
    return report, items, selected_item, current


def validate_batch_output(directory: Path, output: Path, current: dict) -> Path:
    from workflow_v2 import ensure_outside_skill_dir, path_is_within

    directory = batch_path(directory)
    output = ensure_outside_skill_dir(output)
    protected = [directory / name for name in ("records", "design", "drafts")]
    if path_is_within(output, (directory,)):
        for folder in protected:
            try:
                is_directory = batch_path(folder).is_dir()
            except (OSError, ValueError):
                is_directory = False
            if not is_directory:
                raise ValueError(f"运行目录缺少有效的 {folder.name} 文件夹，导出文件请保存到批次目录之外")
    protected.extend(Path(path) for path in current["inputs"])
    if (output.is_dir() and output.samefile(directory)) or path_is_within(output, protected):
        raise ValueError("导出文件不得进入原件范围或覆盖单篇记录和草稿")
    return output


def batch_export(directory, output, *, stage=False, host=None, sources=(), anchor_sha256=None):
    from workflow_v2 import canonical, write_new

    directory = batch_path(directory)
    _, ledger = load_batch(directory)
    if _batch_draft_mode(ledger) == "card":
        if not stage or host is not None:
            raise ValueError("card 仅允许本机 batch-export --stage")
        view = _card_view(directory, ledger, sources, anchor_sha256)
        report = _card_status(view)
        report.update(kind="batch_stage", card_notes={
            row["task_id"]: _card_notes(row["draft"]) for row in view["snapshot"]["technical_tasks"]
            if row["card_check"]["valid"]
        })
        output, target = _card_output(directory, output, ledger)
        with _batch_lock(directory):
            _recheck_card_view(directory, view)
            if _card_output(directory, output, ledger)[1] != target:
                raise ValueError("阶段输出路径在发布前变化")
            write_new(output, canonical(report) + b"\n")
        return {"kind": "batch_stage_saved", "output": str(output), "formal_ready": False,
                **batch_count_fields(report["candidate_count"], report["count_known"])}
    if sources or anchor_sha256 is not None:
        raise ValueError("--source 与 --anchor-sha256 仅用于 card")
    report, items, _, current = batch_state(directory, host=host if stage else None)
    if stage:
        report["kind"] = "batch_stage"
        report["formal_ready"] = False
        report["text_coverage_notes"] = {item["record"]["task_id"]: {
            key: item["draft"][key] for key in ("claims", "sections") if key in item["draft"]
        } for item in items if item["assessment"]["text_complete"] and item["draft"] is not None}
        report["note"] = "阶段成果。文字覆盖、独立复核、主控回查与图件分别记录。"
        raw = canonical(report) + b"\n"
        output = validate_batch_output(directory, output, current)
        write_new(output, raw)
        return {"kind": "batch_stage_saved", "output": str(output), "formal_ready": False,
                **batch_count_fields(report["candidate_count"], report["count_known"])}
    output = validate_batch_output(directory, output, current)
    if report["issues"] or len(items) + report["design_count"] != report["candidate_count"]:
        raise ValueError("批次范围、原件或任务有核验缺口，先运行 batch-check")
    verify_batch_sources(current)
    return importlib.import_module("dispatch_prompt").export_batch(directory, output, host=host)


def _card_notes(draft):
    return {key: draft[key] for key in ("section_notes", "claim_notes", "facts", "problem", "core_route",
                                       "mechanism", "conditions_and_params", "embodiments_and_tail", "claimed_effects",
                                       "identity_notes", "anomaly_responses", "conclusion_scope")}


def _card_output(directory, path, ledger, *, protected=()):
    from workflow_v2 import ensure_outside_skill_dir, path_is_within

    path = ensure_outside_skill_dir(path)
    if path_is_within(path, (directory, *map(Path, ledger["inputs"]), *protected)):
        raise ValueError("输出须保存到运行目录、原件和其他输入之外")
    if path.exists():
        raise ValueError("输出须为独立新路径")
    # For a missing nested directory, bind the nearest existing ancestor as well.
    ancestor = next(parent for parent in path.parents if parent.exists())
    return path, (ancestor, _directory_identity(ancestor), path.relative_to(ancestor))


def _card_command_view(directory, *, sources=(), anchor_sha256=None, selectors=None):
    try:
        directory, ledger = load_batch(directory)
    except (OSError, TypeError, ValueError, KeyError) as exc:
        raise CardRunError(str(exc)) from exc
    return directory, _card_view(directory, ledger, sources, anchor_sha256, selectors=selectors)


def _read_card_input(source):
    if source == "-":
        raw = sys.stdin.buffer.read(CARD_DRAFT_LIMIT + 1)
        if len(raw) > CARD_DRAFT_LIMIT:
            raise ValueError("stdin 卡片超出字节上限")
        return raw
    return _read_regular(Path(source), CARD_DRAFT_LIMIT)[0]


def batch_save(directory, task, source, *, expected_draft_sha256=None, sources=(), anchor_sha256=None):
    from workflow_v2 import (
        canonical,
        check_card,
        fingerprint,
        sync_directory,
        write_new,
    )

    if expected_draft_sha256 is not None:
        _checked_hash(expected_draft_sha256, "--expected-draft-sha256")
    directory, view = _card_command_view(directory, sources=sources, anchor_sha256=anchor_sha256, selectors=[task])
    items = view["snapshot"]["technical_tasks"]
    if len(items) != 1:
        raise ValueError("只可保存本批技术件卡片，外观件另列")
    item = items[0]
    if item["draft"] is not None and not item["card_check"]["valid"]:
        raise ValueError("现存卡片身份或绑定无效，请先保留现场并核对")
    draft = object_value(_strict_json(_read_card_input(source)), "精读卡")
    raw = canonical(draft) + b"\n"
    if len(raw) > CARD_DRAFT_LIMIT:
        raise ValueError("规范卡片超出字节上限")
    verdict = check_card(item["record"], draft, plan=item["plan"], previous_draft=item["draft"])
    result = {"kind": "batch_card_saved", "task_id": item["task_id"], "draft_sha256": fingerprint(draft),
              "formal_ready": False, "cross_card_checked": False, **verdict}
    if not verdict["valid"]:
        return {**result, "kind": "batch_card_rejected", "exit_code": 1}
    path = directory / "drafts" / (item["task_id"] + ".json")
    with _batch_lock(directory):
        if _recheck_card_view(directory, view, same_draft=(path, raw)):
            return {**result, "idempotent": True}
        old_hash = item["draft_sha256"]
        if item["draft"] is not None and raw == view["checked_files"][path][0]:
            return {**result, "idempotent": True}
        if old_hash != expected_draft_sha256:
            raise ValueError("草稿更新必须匹配当前 --expected-draft-sha256，原稿已保留")
        if old_hash is None:
            write_new(path, raw)
        else:
            _replace_card_draft(path, raw, view["checked_files"][path])
        try:
            if _read_regular(path, CARD_DRAFT_LIMIT)[0] != raw:
                raise ValueError("写后卡片核对不符")
            sync_directory(path.parent)
        except (OSError, ValueError) as exc:
            raise ValueError(f"卡片已提交，请复核持久状态：{exc}") from exc
    return result


def _replace_card_draft(path, raw, previous):
    from workflow_v2 import ensure_outside_skill_dir

    parent = _directory_identity(path.parent)
    fd, name = tempfile.mkstemp(prefix=".reader-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        ensure_outside_skill_dir(path)
        if _directory_identity(path.parent) != parent or _read_regular(path, CARD_DRAFT_LIMIT) != previous:
            raise ValueError("发布前卡片身份或内容变化，已保留原件")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


OVERVIEW_COLUMNS = ("seq", "task_id", "publication", "title", "applicant", "filing_date",
                    "reading_coverage", "source_integrity", "conclusion_scope_status", "defects", "risks", "facts")
OVERVIEW_STATES = {
    "complete": "C", "incomplete": "I", "no_detected_defect": "N", "defective": "D", "unknown": "U",
    "full_text_only": "T", "limited": "L",
}


def _overview_rows(snapshot):
    risks = Counter(key for risk in snapshot["cross_card_risks"] for key in risk["task_ids"])
    rows = []
    for row in sorted(snapshot["technical_tasks"] + snapshot["design_tasks"], key=lambda item: item["seq"]):
        check = row.get("card_check", {})
        biblio = row["biblio"]
        rows.append([
            row["seq"], row["task_id"], row["publication"], row["title"][:100],
            biblio.get("applicant", "")[:100], biblio.get("filing_date", "")[:40],
            *(OVERVIEW_STATES.get(check.get(key), "-") for key in OVERVIEW_COLUMNS[6:9]),
            len(row.get("plan", {}).get("all_defects", [])),
            len(check.get("risk_signals", [])) + risks[row["task_id"]], len(check.get("fact_ids", [])),
        ])
    return rows


def _overview_md(value):
    from html import escape

    def cell(item):
        return escape(str(item)).replace("|", "&#124;").replace("\r", " ").replace("\n", " ")

    def table_row(row):
        return "| " + " | ".join(map(cell, row)) + " |"

    facts = ("run_id", "candidate_count", "candidate_count_lower_bound", "count_known", "technical_count",
             "design_count", "first_gap", "next_actionable_task", "next_offset")
    return "\n".join([*(f"{key} = {cell(value[key])}" for key in facts), "", table_row(value["columns"]),
                      table_row(["---"] * len(value["columns"])), *map(table_row, value["rows"])])


def batch_overview(directory, *, offset=0, limit=None, max_bytes=64 * 1024, format="json",
                   sources=(), anchor_sha256=None):
    from workflow_v2 import canonical

    _, view = _card_command_view(directory, sources=sources, anchor_sha256=anchor_sha256)
    snapshot = view["snapshot"]
    rows = _overview_rows(snapshot)
    if offset < 0 or offset > len(rows) or (offset == len(rows) and offset != 0) or (limit is not None and limit < 1):
        raise ValueError("总览分页超出范围")
    if max_bytes < 1:
        raise ValueError("--max-bytes 须为正数")
    status = _card_status(view)
    keys = ("run_id", "candidate_count", "candidate_count_lower_bound", "count_known", "technical_count",
            "design_count", "first_gap", "next_actionable_task")
    result = {**{key: status[key] for key in keys}, "kind": "batch_card_overview", "formal_ready": False,
              "columns": OVERVIEW_COLUMNS, "rows": [], "offset": offset, "next_offset": None}
    endpoint = len(rows) if limit is None else min(len(rows), offset + limit)
    def page(end):
        return {**result, "rows": rows[offset:end], "next_offset": end if end < len(rows) else None}

    def size(value):
        raw = _overview_md(value).encode("utf-8") if format == "md" else canonical(value)
        return len(raw) + 1

    if size(page(min(offset + 1, endpoint))) > max_bytes:
        raise ValueError("总览单行及分母信息超过 --max-bytes")
    low, high = min(offset + 1, endpoint), endpoint
    while low < high:
        middle = (low + high + 1) // 2
        if size(page(middle)) <= max_bytes:
            low = middle
        else:
            high = middle - 1
    payload = page(low)
    return _overview_md(payload) if format == "md" else payload


def _task_list(raw):
    items = [part.strip() for part in re.split(r"[,\n]", raw.strip())]
    if not all(items) or len(set(items)) != len(items) or not all(item.startswith("p-") for item in items):
        raise ValueError("任务列表须为非空、去重的完整 task_id")
    return items


def batch_pack(directory, *, tasks=None, tasks_file=None, offset=None, limit=None, max_bytes=None,
               emit_appendix=False, sources=(), anchor_sha256=None):
    from workflow_v2 import canonical, render_batch_appendix

    pagination = offset is not None or limit is not None
    if sum((tasks is not None, tasks_file is not None, pagination, emit_appendix)) != 1:
        raise ValueError("请选择一种分块筛选方式或全批附录")
    if emit_appendix and max_bytes is not None:
        raise ValueError("--emit-appendix 不接受筛选或字节截限")
    if max_bytes is None:
        max_bytes = 4 * 1024 * 1024
    if max_bytes < 1:
        raise ValueError("--max-bytes 须为正数")
    if pagination and (offset is None or limit is None or offset < 0 or limit < 1):
        raise ValueError("分页须同时提供非负 --offset 和正数 --limit")
    if tasks_file is not None:
        tasks = _read_regular(tasks_file, CARD_DRAFT_LIMIT)[0].decode("utf-8-sig")
        tasks = tasks.replace("\r\n", "\n")
    _, view = _card_command_view(directory, sources=sources, anchor_sha256=anchor_sha256,
                                 selectors=None if tasks is None else _task_list(tasks))
    snapshot = view["snapshot"]
    if emit_appendix:
        return render_batch_appendix(snapshot).removesuffix("\n")
    chosen = sorted(snapshot["technical_tasks"] + snapshot["design_tasks"], key=lambda row: row["seq"])
    if offset is not None and limit is not None:
        if offset + limit > len(chosen):
            raise ValueError("分块分页超出范围")
        chosen = chosen[offset:offset + limit]
    result = {"kind": "batch_card_pack", "run_id": snapshot["run_id"], "batch_sha256": snapshot["batch_sha256"],
              "formal_ready": False, "items": []}
    for row in chosen:
        entry = {key: row[key] for key in ("seq", "task_id", "publication", "title", "version", "biblio")}
        if "record" in row:
            if not row["card_check"]["valid"]:
                raise ValueError(f"分块只接受已有有效卡片的技术件：{row['task_id']}")
            entry.update(draft=row["draft"], source_defects=row["plan"]["all_defects"],
                         identity_facts=row["plan"]["identity_facts"], fact_ids=row["card_check"]["fact_ids"])
        else:
            entry["kind"] = "design"
        if len(canonical(entry)) + 1 > max_bytes:
            raise ValueError(f"单项超过 --max-bytes：{row['task_id']}")
        result["items"].append(entry)
    if len(canonical(result)) + 1 > max_bytes:
        raise ValueError("整包超过 --max-bytes，请缩小分块")
    return result


def _report_files(report, dispositions):
    files = {report: _read_regular(report, BATCH_JSON_LIMIT)}
    if dispositions is not None:
        files[dispositions] = _read_regular(dispositions, BATCH_JSON_LIMIT)
    return files


def _verify_report(view, files, report, dispositions, anchor_sha256, require_body_all_tech):
    from workflow_v2 import digest_bytes, verify_batch_report

    raw = files[dispositions][0] if dispositions is not None else None
    entries = _strict_json(raw) if raw is not None else None
    if raw is not None and not isinstance(entries, list):
        raise ValueError("处置文件须为 JSON 数组")
    snapshot = {**view["snapshot"], "review_plan": _card_review_plan(view)}
    result = verify_batch_report(snapshot=snapshot, report_bytes=files[report][0],
                                 dispositions=entries,
                                 anchor_verified=anchor_sha256 is not None, require_body_all_tech=require_body_all_tech)
    result["sources_verified"] = True
    if result["can_issue"]:
        result["receipt_payload"].update(
            dispositions_file_sha256=digest_bytes(raw) if raw is not None else None,
            require_body_all_tech=require_body_all_tech)
    return result


class ReceiptDependenciesChanged(CardRunError):
    def __init__(self, changes, impact):
        self.changed_paths = [str(path) for path in sorted(changes)]
        super().__init__("回执依赖变化：" + "、".join(f"{changes[path]} [{path}]" for path in sorted(changes)), impact)


def _receipt_file_expectations(directory, view, files):
    from materials import MAX_BATCH_BYTES
    from workflow_v2 import canonical, digest_bytes

    ledger = view["ledger"]
    _, run_stamps = view["inventory"]
    dependencies = {
        path: (digest_bytes(raw), stamp, BATCH_JSON_LIMIT, "运行文件")
        for path, (raw, stamp) in view["checked_files"].items()
    }
    for name, value in (("batch.json", ledger), ("complete.json", batch_completion(ledger))):
        path = directory / name
        dependencies[path] = (digest_bytes(canonical(value) + b"\n"), run_stamps[path], BATCH_JSON_LIMIT, "运行清单")
    dependencies.update({path: (digest, stamp, MAX_BATCH_BYTES, "原件")
                         for path, (digest, stamp) in view["source_state"].items()})
    dependencies.update({path: (digest_bytes(raw), stamp, BATCH_JSON_LIMIT, "报告或处置文件")
                         for path, (raw, stamp) in files.items()})
    if set(run_stamps) - dependencies.keys():
        raise ValueError("回执未覆盖全部运行文件")
    return dependencies


def _capture_and_verify_receipt_deps(directory, view, expected_files, target_dirs, output, *,
                                     committed=None, scan_bytes=True):
    """Check every reviewed dependency and then check identities again after the last read."""
    from workflow_v2 import digest_bytes

    ledger = view["ledger"]
    run_dirs, run_stamps = view["inventory"]
    dependencies = dict(expected_files)
    changes = {}

    def compare_inventory(expected, actual, label):
        for path in expected.keys() | actual.keys():
            if expected.get(path) != actual.get(path):
                changes.setdefault(path, label)

    def check_inventory():
        roots = [Path(path) for path in ledger["inputs"]]
        try:
            inputs, current, notices = batch_discover(roots)
            compare_inventory(dict.fromkeys(view["source_state"], True), dict.fromkeys(current, True), "原件范围")
            expected_notices = defaultdict(list)
            actual_notices = defaultdict(list)
            for notice in ledger["notices"]:
                expected_notices[Path(notice["path"])].append(notice)
            for notice in notices:
                actual_notices[Path(notice["path"])].append(notice)
            compare_inventory(expected_notices, actual_notices, "原件目录发现项")
            if inputs != roots:
                compare_inventory(dict.fromkeys(roots, True), dict.fromkeys(inputs, True), "批准输入目录")
        except (OSError, ValueError) as exc:
            for path in roots:
                changes.setdefault(path, f"原件范围不可复验：{exc}")
        try:
            actual_dirs, actual_stamps = _run_inventory(directory, ledger)
            compare_inventory(run_dirs, actual_dirs, "运行目录")
            compare_inventory(run_stamps, actual_stamps, "运行文件")
        except (OSError, ValueError) as exc:
            changes.setdefault(directory, f"运行清单目录不可复验：{exc}")

    if scan_bytes:
        for path, (expected_digest, expected_stamp, limit, label) in dependencies.items():
            try:
                raw, stamp = _read_regular(path, limit)
                if (digest_bytes(raw), stamp) != (expected_digest, expected_stamp):
                    changes.setdefault(path, label)
            except (OSError, ValueError) as exc:
                changes.setdefault(path, f"{label}不可复验：{exc}")

    if committed is not None:
        expected_raw, identity = committed
        try:
            raw, stamp = _read_regular(output, CARD_DRAFT_LIMIT)
            if raw != expected_raw or stamp[:2] != identity:
                changes.setdefault(output, "已落盘回执")
            dependencies[output] = (digest_bytes(expected_raw), stamp, CARD_DRAFT_LIMIT, "已落盘回执")
        except (OSError, ValueError) as exc:
            changes.setdefault(output, f"已落盘回执不可复验：{exc}")
    else:
        try:
            _card_output(directory, output, ledger, protected=dependencies)
        except (OSError, ValueError) as exc:
            changes.setdefault(output, f"目标路径不可发布：{exc}")

    # These checks follow all byte reads, so a late change to an earlier file is visible.
    check_inventory()
    for path, identity in {**run_dirs, **view["root_directories"], **target_dirs}.items():
        try:
            if _directory_identity(path) != identity:
                changes.setdefault(path, "目录物理身份")
        except (OSError, ValueError) as exc:
            changes.setdefault(path, f"目录不可复验：{exc}")
    for path, (_, expected_stamp, _, label) in dependencies.items():
        try:
            if _regular_stamp(path) != expected_stamp:
                changes.setdefault(path, label)
        except (OSError, ValueError) as exc:
            changes.setdefault(path, f"{label}不可复验：{exc}")
    if changes:
        raise ReceiptDependenciesChanged(changes, view["impact"])


def batch_verify_report(directory, report, *, dispositions=None, sources=(), anchor_sha256=None,
                        require_body_all_tech=False, write_receipt=None):
    from workflow_v2 import canonical, write_new

    directory, view = _card_command_view(directory, sources=sources, anchor_sha256=anchor_sha256)
    files = _report_files(report, dispositions)
    result = _verify_report(view, files, report, dispositions, anchor_sha256, require_body_all_tech)
    if result["can_issue"] and write_receipt is not None:
        ledger = view["ledger"]
        output, target = _card_output(directory, write_receipt, ledger, protected=files)
        raw = canonical(result["receipt_payload"]) + b"\n"
        expected_files = _receipt_file_expectations(directory, view, files)
        with _batch_lock(directory):
            if _card_output(directory, output, ledger, protected=files)[1] != target:
                raise ValueError("回执目标在准备写入前变化")
            output.parent.mkdir(parents=True, exist_ok=True)
            ancestor, ancestor_identity, _ = target
            target_dirs = {parent: _directory_identity(parent) for parent in output.parents if ancestor in parent.parents}
            target_dirs[ancestor] = ancestor_identity
            _capture_and_verify_receipt_deps(directory, view, expected_files, target_dirs, output)
            staged_identity = None

            def before_publish(identity):
                nonlocal staged_identity
                _capture_and_verify_receipt_deps(directory, view, expected_files, target_dirs, output, scan_bytes=False)
                staged_identity = identity

            write_new(output, raw, before_publish=before_publish)
            try:
                _capture_and_verify_receipt_deps(directory, view, expected_files, target_dirs, output,
                                                 committed=(raw, staged_identity))
            except ReceiptDependenciesChanged as exc:
                return {**result, "receipt": str(output), "receipt_payload": {}, "can_issue": False,
                        "exit_code": 2, "committed_unverified_stale": True, "sources_verified": False,
                        "changed_paths": exc.changed_paths,
                        "blocking_issues": [*result["blocking_issues"], f"已提交回执未通过发布后复验：{exc}"]}
        result["receipt"] = str(output)
    return result


def batch_verify_receipt(directory, receipt, report, *, dispositions=None, sources=(), anchor_sha256=None):
    from workflow_v2 import canonical

    directory, view = _card_command_view(directory, sources=sources, anchor_sha256=anchor_sha256)
    receipt_raw, _ = _read_regular(receipt, CARD_DRAFT_LIMIT)
    approved = object_value(_strict_json(receipt_raw), "本地终验回执")
    require_all = approved.get("require_body_all_tech")
    if type(require_all) is not bool:
        raise ValueError("回执缺少有效的正文覆盖策略")
    files = _report_files(report, dispositions)
    result = _verify_report(view, files, report, dispositions, anchor_sha256, require_all)
    if not result["can_issue"] or receipt_raw != canonical(result["receipt_payload"]) + b"\n":
        return {"kind": "batch_card_receipt_invalid", "exit_code": 1, "verified": False,
                "blocking_issues": [*result["blocking_issues"], "receipt_bindings_changed"]}
    return {"kind": "batch_card_receipt_verified", "exit_code": 0, "verified": True,
            "scope_anchor_status": result["scope_anchor_status"], "formal_ready": False}


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def add_batch_commands(sub):
    from workflow_v2 import REVIEW_MODES

    cmd = sub.add_parser("batch-init", help="按确认范围创建独立的单篇记录")
    cmd.add_argument("paths", nargs="+", type=Path)
    cmd.add_argument("--output", type=Path, required=True)
    cmd.add_argument("--confirmed", action="store_true")
    cmd.add_argument("--question", required=True)
    cmd.add_argument("--previous", type=Path, help="旧运行目录；获批后保留旧目录并创建新代次")
    cmd.add_argument("--draft-mode", choices=("slice", "card"))
    cmd.add_argument("--resume-init", action="store_true")
    cmd.add_argument("--previous-source", type=Path, action="append", default=[])
    cmd.add_argument("--previous-anchor-sha256")
    cmd.add_argument("--review-mode", choices=REVIEW_MODES, help="新批默认 standard；--previous 默认继承")
    cmd.add_argument("--require-review", nargs=2, action="append", default=[], metavar=("任务号或公开号", "理由"))
    inheritance = cmd.add_mutually_exclusive_group()
    inheritance.add_argument("--previous-registrations", type=Path, help="经核对的旧运行最新宿主登记快照")
    inheritance.add_argument("--previous-no-additions", action="store_true", help="明确确认旧运行无宿主追加")
    def card_command(name, **options):
        command = sub.add_parser(name, **options)
        command.add_argument("directory", type=Path)
        command.add_argument("--source", type=Path, action="append", default=[])
        command.add_argument("--anchor-sha256")
        return command

    cmd = card_command("batch-review-plan", help="查看复核计划或预览加审")
    cmd.add_argument("--require-review", nargs=2, action="append", default=[], metavar=("任务号或公开号", "理由"))
    for name in ("batch-check", "batch-next", "batch-packet"):
        cmd = card_command(name)
        selection = cmd.add_mutually_exclusive_group(required=True) if name == "batch-packet" else cmd
        selection.add_argument("--task", help="task_id 或清单中的文献序号")
        if name == "batch-packet":
            selection.add_argument("--tasks", help="逗号分隔的 card task_id")
        cmd.add_argument("--draft", type=Path)
    cmd = card_command("batch-export", help="检查完整范围后导出阶段成果或请求正式验收")
    cmd.add_argument("--output", type=Path, required=True)
    cmd.add_argument("--stage", action="store_true")
    cmd = card_command("batch-save", help="验证和排他保存一张精读卡")
    cmd.add_argument("--task", required=True)
    cmd.add_argument("--input", required=True)
    cmd.add_argument("--expected-draft-sha256")
    cmd = card_command("batch-overview", help="按页生成精读卡和来源总览")
    cmd.add_argument("--offset", type=int, default=0)
    cmd.add_argument("--limit", type=int)
    cmd.add_argument("--max-bytes", type=int, default=64 * 1024)
    cmd.add_argument("--format", choices=("json", "md"), default="json")
    cmd = card_command("batch-pack", help="生成卡片分块或全批规范附录")
    cmd.add_argument("--tasks")
    cmd.add_argument("--tasks-file", type=Path)
    cmd.add_argument("--offset", type=int)
    cmd.add_argument("--limit", type=int)
    cmd.add_argument("--max-bytes", type=int)
    cmd.add_argument("--emit-appendix", action="store_true")
    for name in ("batch-verify-report", "batch-verify-receipt"):
        cmd = card_command(name)
        cmd.add_argument("--report", type=Path, required=True)
        cmd.add_argument("--dispositions", type=Path)
        if name == "batch-verify-report":
            cmd.add_argument("--require-body-all-tech", action="store_true")
            cmd.add_argument("--write-receipt", type=Path)
        else:
            cmd.add_argument("--receipt", type=Path, required=True)


def run_batch_command(args):
    if args.command == "batch-init":
        return batch_init(args.paths, args.output, question=args.question, confirmed=args.confirmed, previous=args.previous,
                          review_mode=args.review_mode, require_review=args.require_review,
                          previous_registrations=args.previous_registrations, previous_no_additions=args.previous_no_additions,
                          draft_mode=args.draft_mode, resume_init=args.resume_init,
                          previous_sources=args.previous_source, previous_anchor_sha256=args.previous_anchor_sha256)
    origin = {"sources": args.source, "anchor_sha256": args.anchor_sha256}
    if args.command == "batch-save":
        return batch_save(args.directory, args.task, args.input, expected_draft_sha256=args.expected_draft_sha256,
                          **origin)
    if args.command == "batch-overview":
        return batch_overview(args.directory, offset=args.offset, limit=args.limit, max_bytes=args.max_bytes,
                              format=args.format, **origin)
    if args.command == "batch-pack":
        return batch_pack(args.directory, tasks=args.tasks, tasks_file=args.tasks_file, offset=args.offset,
                          limit=args.limit, max_bytes=args.max_bytes, emit_appendix=args.emit_appendix, **origin)
    if args.command == "batch-verify-report":
        return batch_verify_report(args.directory, args.report, dispositions=args.dispositions,
                                   require_body_all_tech=args.require_body_all_tech, write_receipt=args.write_receipt, **origin)
    if args.command == "batch-verify-receipt":
        return batch_verify_receipt(args.directory, args.receipt, args.report, dispositions=args.dispositions, **origin)
    if args.command == "batch-review-plan":
        report, _, _, _ = batch_state(args.directory, preview_review=args.require_review, **origin)
        return {**report, "kind": "batch_review_plan"}
    if args.command == "batch-export":
        return batch_export(args.directory, args.output, stage=args.stage, **origin)
    if args.command == "batch-packet":
        from dispatch_prompt import batch_packet, card_packet
        from workflow_v2 import fingerprint

        directory, ledger = load_batch(args.directory)
        if _batch_draft_mode(ledger) == "card":
            if args.draft is not None:
                raise ValueError("card 不接受 --draft，请用 batch-save")
            selectors = _task_list(args.tasks) if args.tasks is not None else [args.task]
            view = _card_view(directory, ledger, args.source, args.anchor_sha256, selectors=selectors)
            if view["snapshot"]["design_tasks"]:
                raise ValueError("外观件不生成技术阅读包")
            packets = [card_packet(item) for item in view["snapshot"]["technical_tasks"]]
            stamped = [dict(packet, dispatch_status="local_only", packet_sha256=fingerprint(packet))
                       for packet in packets]
            return ({"kind": "batch_reading_packet", "draft_mode": "card", "packets": stamped}
                    if args.tasks is not None else stamped[0])
        if args.tasks is not None:
            raise ValueError("--tasks 仅用于 card")
        _, _, item, _ = batch_state(args.directory, task=args.task, draft_path=args.draft, **origin)
        if item is None:
            raise ValueError("所选任务须为通过原件回查且草稿可用或尚未提交的技术文献，才能生成单件包")
        packet = batch_packet(item["record"], item["assessment"]["next_entry"])
        # Hash the dispatch payload before attaching CLI-only metadata.
        return dict(packet, dispatch_status="local_only", packet_sha256=fingerprint(packet))
    report, _, _, _ = batch_state(args.directory, task=args.task, draft_path=args.draft, **origin)
    if args.command == "batch-next":
        gap = report["first_gap"]
        if report["kind"] == "batch_card_check":
            return {**report, "kind": "batch_card_next", "next_entry": gap["next_entry"] if gap else None}
        reviews = report["review_plan"]["tasks"]
        return {**report, "kind": "batch_next", "next_entry": gap["next_entry"] if gap else None,
                "next_review_task_id": next((key for key, row in reviews.items() if row["review_status"] == "pending"), None)}
    return report


def main(argv=None):
    from workflow_v2 import TASK_TYPES
    parser = JsonArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("inventory").add_argument("directory", type=Path)
    sub.add_parser("scope-preview", help="不提取全文，预览可能的阅读范围").add_argument("paths", nargs="+", type=Path)
    add_batch_commands(sub)
    for name in ("check", "next"):
        cmd = sub.add_parser(name)
        cmd.add_argument("manifest", type=Path)
        cmd.add_argument("--max-text-bytes", type=int, default=16 * 1024 * 1024)
    cmd = sub.add_parser("init-manifest", help="按原件新建 v2 清单")
    cmd.add_argument("paths", nargs="+", type=Path)
    cmd.add_argument("--output", required=True, type=Path)
    cmd.add_argument("--question")
    cmd.add_argument("--scope")
    cmd.add_argument("--instructions-version")
    cmd = sub.add_parser("migrate")
    cmd.add_argument("manifest", type=Path)
    cmd.add_argument("--output", type=Path, required=True)
    cmd = sub.add_parser("snapshot")
    cmd.add_argument("manifest", type=Path)
    cmd.add_argument("--topics", type=Path)
    cmd.add_argument("--output", type=Path, required=True)
    cmd = sub.add_parser("impact")
    cmd.add_argument("before", type=Path)
    cmd.add_argument("after", type=Path)
    cmd = sub.add_parser("checkpoint")
    cmd.add_argument("manifest", type=Path)
    cmd.add_argument("task_id")
    cmd.add_argument("state", type=Path)
    cmd.add_argument("--directory", type=Path, required=True)
    cmd.add_argument("--task-type", choices=TASK_TYPES)
    cmd = sub.add_parser("resume")
    cmd.add_argument("manifest", type=Path)
    cmd.add_argument("task_id")
    cmd.add_argument("checkpoint", type=Path)
    cmd.add_argument("--task-type", choices=TASK_TYPES)
    cmd = sub.add_parser("preflight")
    cmd.add_argument("source", type=Path)
    cmd.add_argument("--cache-dir", type=Path, required=True)
    cmd.add_argument("--max-pages", type=int, default=1000)
    cmd.add_argument("--min-page-chars", type=int, default=20)
    cmd.add_argument("--max-page-stream-bytes", type=int, default=16 * 1024 * 1024)
    cmd.add_argument("--backend", choices=("auto", "pypdf", "pymupdf", "pypdfium2"), default="auto")
    cmd.add_argument("--max-text-bytes", type=int, default=16 * 1024 * 1024)
    cmd.add_argument("--max-images", type=int, default=512)
    cmd.add_argument("--max-image-bytes", type=int, default=64 * 1024 * 1024)
    cmd = sub.add_parser("calc-meta", help="计算文件字节及可选记录绑定指纹")
    cmd.add_argument("file", type=Path)
    cmd.add_argument("--record", type=Path, help="含 context 及现有文献身份字段的 JSON 对象文件")
    cmd = sub.add_parser("locate-quote", help="计算连续引文在 UTF-8 文本中的唯一 Unicode 码点区间")
    cmd.add_argument("text_file", type=Path, help="UTF-8 文本文件路径；去 BOM 后定位，保留 CRLF/LF")
    quote_input = cmd.add_mutually_exclusive_group(required=True)
    quote_input.add_argument("--quote", help="逐字提供连续引文")
    quote_input.add_argument("--quote-file", type=Path, help="UTF-8 引文文件路径，保留换行")
    cmd.add_argument("--max-text-bytes", type=int, default=16 * 1024 * 1024)
    cmd = sub.add_parser("render-pages", help="将指定 PDF 物理页渲染到派生缓存")
    cmd.add_argument("pdf", type=Path)
    cmd.add_argument("--pages", required=True)
    cmd.add_argument("--cache-dir", type=Path, required=True)
    cmd.add_argument("--dpi", type=int, default=150)
    cmd.add_argument("--backend", choices=("auto", "pypdfium2", "pdftoppm", "pymupdf"), default="auto")
    cmd.add_argument("--max-pages", type=int, default=20)
    cmd = sub.add_parser("dispatch-prompt", help="只读生成单件初读或续读派发包")
    cmd.add_argument("manifest", type=Path)
    cmd.add_argument("task_id")
    cmd.add_argument("--mode", choices=("initial", "resume"), default="initial")
    cmd.add_argument("--checkpoint", type=Path)
    cmd.add_argument("--preflight-dir", type=Path)
    cmd.add_argument("--task-type", choices=TASK_TYPES)
    try:
        args = parser.parse_args(argv)
        if args.command == "inventory":
            result = inventory(args.directory)
        elif args.command == "scope-preview":
            result = scope_preview(args.paths)
        elif args.command.startswith("batch-"):
            result = run_batch_command(args)
        elif args.command == "calc-meta":
            result = calc_meta(args.file, args.record)
        elif args.command == "locate-quote":
            if args.max_text_bytes <= 0:
                raise ValueError("--max-text-bytes must be positive")
            reader = FileReader(args.max_text_bytes)
            quote = args.quote if args.quote_file is None else reader.text(args.quote_file)
            result = locate_quote(reader.text(args.text_file), quote)
        elif args.command == "render-pages":
            from materials import RENDER_BACKENDS, RenderBackendUnavailable, render_pages
            try:
                result = render_pages(args.pdf, args.pages, args.cache_dir, args.dpi, args.backend, args.max_pages)
            except RenderBackendUnavailable as exc:
                print(json.dumps({"error": str(exc), "candidate_backends": RENDER_BACKENDS,
                                  "unavailable": exc.reasons, "note": BOUNDARY}, ensure_ascii=False), file=sys.stderr)
                return 2
        elif args.command == "dispatch-prompt":
            from dispatch_prompt import build_dispatch_prompt
            result = build_dispatch_prompt(args.manifest, args.task_id, args.mode, args.checkpoint,
                                           args.preflight_dir, args.task_type)
            if result["kind"] == "dispatch_prompt_error":
                print(json.dumps(result, ensure_ascii=False), file=sys.stderr)
                return 2
        elif args.command in {"check", "next"}:
            if args.max_text_bytes <= 0:
                raise ValueError("--max-text-bytes must be positive")
            result = check(args.manifest, args.max_text_bytes)
            if args.command == "next":
                result = plan(result)
        else:
            import workflow_v2 as workflow
            if args.command == "init-manifest":
                result = workflow.init_manifest(args.paths, args.output, args.question, args.scope,
                                                args.instructions_version)
            elif args.command == "migrate":
                result = workflow.migrate(args.manifest, args.output)
            elif args.command == "snapshot":
                result = workflow.snapshot(args.manifest, args.topics)
                workflow.write_new(args.output, workflow.canonical(result) + b"\n")
                result = {"kind": "snapshot_saved", "output": str(args.output.resolve()), "nodes": len(result["nodes"]), "issues": result["issues"]}
            elif args.command == "impact":
                result = workflow.impact(workflow.read_json(args.before), workflow.read_json(args.after))
            elif args.command == "checkpoint":
                result = workflow.checkpoint(args.manifest, args.task_id, args.state, args.directory, args.task_type)
            elif args.command == "resume":
                result = workflow.resume(args.manifest, args.task_id, args.checkpoint, args.task_type)
            elif args.command == "preflight":
                from materials import BackendUnavailable, preflight
                try:
                    result = preflight(args.source, args.cache_dir, args.max_pages, args.min_page_chars,
                                       args.max_page_stream_bytes, args.backend,
                                       max_text_bytes=args.max_text_bytes, max_images=args.max_images,
                                       max_image_bytes=args.max_image_bytes)
                except BackendUnavailable as exc:
                    print(json.dumps({"error": str(exc), "unavailable": exc.reasons, "note": BOUNDARY},
                                     ensure_ascii=False), file=sys.stderr)
                    return 2
            else:
                raise ValueError(f"unknown command: {args.command}")
        if isinstance(result, str):
            print(result)
            return 0
        if args.command in ("batch-overview", "batch-pack"):
            from workflow_v2 import canonical

            print(canonical(result).decode("utf-8"))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        if "exit_code" in result:
            return result["exit_code"]
        return 1 if result.get("issues") or result.get("warnings") or result.get("affected") or result.get("uncertain") else 0
    except CardRunError as exc:
        print(json.dumps({"error": str(exc), "issues": [str(exc)], "impact": exc.impact,
                          "sources_verified": False, "can_issue": False, "exit_code": 2}, ensure_ascii=False),
              file=sys.stderr)
        return 2
    except (OSError, ValueError, UnicodeError, TypeError, KeyError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc), "note": BOUNDARY}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
