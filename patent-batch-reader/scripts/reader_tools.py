#!/usr/bin/env python3
"""Inventory, record checks and batch reading. Python 3.10+."""
import argparse
import hashlib
import importlib
import json
import os
import re
import sys
import tempfile
import unicodedata
import uuid
from collections import Counter, OrderedDict, defaultdict
from contextlib import suppress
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


def batch_source_rows(path, *, preview, source_sha256=None):
    from materials import batch_records

    traditional = path.suffix.lower() in TRADITIONAL
    sheet_order = []
    issues = []
    count_known = True
    failed_rows = 0
    try:
        rows = (traditional_batch_rows(path, source_sha256) if traditional
                else batch_records(path, preview=preview))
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



def batch_record(row, run_id, source, source_sha256, prior, *, schema, question_changed=False) -> tuple[dict[str, Any], str]:
    from workflow_v2 import fingerprint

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
    task_id = "p-" + publication.lower()
    generation = 1
    content_sha256 = fingerprint(content)
    if prior:
        generation = prior["generation"] + int(
            question_changed or prior["content_sha256"] != content_sha256 or prior["source"] != source)
    record = dict(content, task_id=task_id, run_id=run_id, source_sha256=source_sha256, generation=generation)
    if schema == BATCH_SCHEMA:
        record["review_protocol"] = 2
    record["record_sha256"] = fingerprint(record)
    return record, content_sha256


def build_batch(paths, run_id, *, schema=BATCH_SCHEMA, previous=(), strict_identity=False, question_changed=False):
    from workflow_v2 import canonical, reject_reparse_ancestors

    inputs, sources, notices = batch_discover(paths, allow_missing=not strict_identity)
    issues = [item for item in notices if item["code"] in {"unrecognized_input", "unresolved_source"}]
    entries, records, seen, source_refs = [], {}, set(), []
    previous_by_id = {entry["task_id"]: entry for entry in previous}
    count = total_bytes = 0
    count_known = not issues
    for path in sources:
        digest = FileReader().digest(path)
        source = str(path)
        rows, source_issues, source_count, source_count_known, sheet_order = batch_source_rows(
            path, preview=False, source_sha256=digest)
        previous_issue_count = len(issues)
        issues.extend(source_issues)
        count_known = count_known and source_count_known
        reject_reparse_ancestors(path)
        if FileReader().digest(path) != digest:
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
                                                 question_changed=question_changed)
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
            record_size = len(canonical(record)) + 1
            if record_size > BATCH_JSON_LIMIT:
                raise ValueError(f"单篇记录超出容量上限：{publication}")
            total_bytes += record_size
            if total_bytes > BATCH_TOTAL_BYTES:
                raise ValueError("批次原文超出容量上限，请确认后分批")
            entry = {key: record[key] for key in ("task_id", "publication", "kind", "sheet", "row", "generation",
                                                  "source_sha256", "record_sha256")}
            entries.append(dict(entry, source=source, content_sha256=body_hash))
            records[row_id] = record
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


def load_batch(directory):
    from workflow_v2 import canonical

    directory = batch_path(directory)
    marker = batch_json(directory / "complete.json")
    ledger = batch_json(directory / "batch.json")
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
    batch_policy(ledger)
    return directory, ledger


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


def verify_batch_sources(ledger, *, allow_missing=False):
    inputs, current, notices = batch_discover([Path(path) for path in ledger["inputs"]], allow_missing=allow_missing)
    sources = ledger["sources"]
    if ([str(path) for path in inputs] != ledger["inputs"] or [str(path) for path in current] != [s["path"] for s in sources]
            or notices != ledger["notices"]):
        raise ValueError("批次输入范围在核验期间变化，请重新检查")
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


def _validate_new_batch_output(output, inputs, previous_dir):
    from workflow_v2 import ensure_outside_skill_dir, path_is_within

    output = ensure_outside_skill_dir(output)
    if output.exists():
        raise ValueError("--output 必须为全新运行目录；未完成目录须保留或换新路径重试")
    if path_is_within(output, inputs):
        raise ValueError("运行目录须在输入目录之外，且不能包含原件")
    if previous_dir is not None and path_is_within(output, (previous_dir,)):
        raise ValueError("--output 不得位于旧运行目录内")
    return output


def batch_init(paths, output, *, question, confirmed, previous=None, review_mode=None, require_review=(),
               previous_registrations=None, previous_no_additions=False):
    from workflow_v2 import (
        REVIEW_MODES,
        REVIEW_PLAN_VERSION,
        batch_review_plan,
        canonical,
        ensure_outside_skill_dir,
        write_new,
    )

    if not confirmed:
        raise ValueError("请先核对 scope-preview 和用户批准范围，再提供 --confirmed")
    nonempty(question, "question")
    inputs = [batch_path(path) for path in paths]
    previous_dir, prior = load_batch(previous) if previous is not None else (None, None)
    output = _validate_new_batch_output(output, inputs, previous_dir)
    if prior is None and (previous_registrations is not None or previous_no_additions):
        raise ValueError("旧运行的登记选项须配合 --previous")
    inherited, registration_import = (previous_review_policy(prior, previous_registrations, previous_no_additions)
                                      if prior is not None else (None, None))
    default_mode = inherited["mode"] if inherited is not None else "standard"
    mode = default_mode if review_mode is None else review_mode
    if mode not in REVIEW_MODES:
        raise ValueError("未知复核模式")
    run_id = uuid.uuid4().hex
    ledger, records = build_batch(inputs, run_id, previous=prior["tasks"] if prior else (), strict_identity=True,
                                  question_changed=prior is not None and prior["question"] != question)
    if not ledger["tasks"] and not ledger["source_issues"]:
        raise ValueError("没有候选文献")
    ledger["question"] = question
    ledger["previous_run_id"] = prior["run_id"] if prior else None
    technical_ids = {entry["task_id"] for entry in ledger["tasks"] if entry["kind"] == "technical"}
    inherited_rows = inherited["required"] if inherited is not None else []
    requirements = [(row["task_id"], row["reason"]) for row in inherited_rows if row["task_id"] in technical_ids]
    policy = {"version": REVIEW_PLAN_VERSION, "mode": mode,
              "seed": inherited["seed"] if inherited is not None else os.urandom(32).hex(),
              "required": review_requirements(ledger["tasks"], [*requirements, *require_review])}
    ledger["review_policy"] = policy
    if registration_import is not None:
        ledger["previous_registrations"] = registration_import
    plan = batch_review_plan(ledger["tasks"], {key: records[key] for key in technical_ids}, policy, [],
                             complete=(ledger["count_known"] and not ledger["source_issues"]
                                       and ledger["candidate_count"] == len(ledger["tasks"])))
    drafts = {}
    if previous_dir is not None and prior is not None and prior["question"] == question:
        verify_batch_sources(ledger)
        drafts, provenance = carried_batch_drafts(previous_dir, prior, ledger, records)
        if provenance:
            ledger["carried_drafts"] = provenance
    marker = batch_completion(ledger)
    output = _validate_new_batch_output(output, inputs, previous_dir)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.mkdir(mode=0o700)
    try:
        write_new(output / "batch.json", canonical(ledger) + b"\n")
        for directory in ("records", "design", "drafts"):
            (output / directory).mkdir()
        for entry in ledger["tasks"]:
            write_new(batch_record_path(output, entry), canonical(records[entry["task_id"]]) + b"\n")
        for task_id, draft in drafts.items():
            write_new(output / "drafts" / (task_id + ".json"), canonical(draft) + b"\n")
        verify_batch_sources(ledger)
        write_new(output / "complete.json", canonical(marker) + b"\n")
    except (OSError, ValueError, RuntimeError):
        # A populated run without its final marker is incomplete. Only remove an empty directory.
        with suppress(OSError, ValueError):
            ensure_outside_skill_dir(output).rmdir()
        raise
    return {"kind": "batch_initialized", "output": str(output), "run_id": run_id,
            **batch_count_fields(ledger["candidate_count"], ledger["count_known"]),
            "technical_count": sum(e["kind"] == "technical" for e in ledger["tasks"]),
            "design_count": sum(e["kind"] == "design" for e in ledger["tasks"]),
            "review_plan": plan,
            "source_issues": ledger["source_issues"], "notices": ledger["notices"]}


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


def batch_state(directory, *, task=None, draft_path=None, host=None, preview_review=()):
    from dispatch_prompt import _assess_directory
    from workflow_v2 import batch_review_plan, canonical, check_reading, is_reparse

    directory, ledger = load_batch(directory)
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


def batch_export(directory, output, *, stage=False, host=None):
    from workflow_v2 import canonical, write_new

    directory = batch_path(directory)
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
    cmd.add_argument("--review-mode", choices=REVIEW_MODES, help="新批默认 standard；--previous 默认继承")
    cmd.add_argument("--require-review", nargs=2, action="append", default=[], metavar=("任务号或公开号", "理由"))
    inheritance = cmd.add_mutually_exclusive_group()
    inheritance.add_argument("--previous-registrations", type=Path, help="经核对的旧运行最新宿主登记快照")
    inheritance.add_argument("--previous-no-additions", action="store_true", help="明确确认旧运行无宿主追加")
    cmd = sub.add_parser("batch-review-plan", help="查看复核计划或预览加审")
    cmd.add_argument("directory", type=Path)
    cmd.add_argument("--require-review", nargs=2, action="append", default=[], metavar=("任务号或公开号", "理由"))
    for name in ("batch-check", "batch-next", "batch-packet"):
        cmd = sub.add_parser(name)
        cmd.add_argument("directory", type=Path)
        cmd.add_argument("--task", required=name == "batch-packet", help="task_id 或清单中的文献序号")
        cmd.add_argument("--draft", type=Path)
    cmd = sub.add_parser("batch-export", help="检查完整范围后导出阶段成果或请求正式验收")
    cmd.add_argument("directory", type=Path)
    cmd.add_argument("--output", type=Path, required=True)
    cmd.add_argument("--stage", action="store_true")


def run_batch_command(args):
    if args.command == "batch-init":
        return batch_init(args.paths, args.output, question=args.question, confirmed=args.confirmed, previous=args.previous,
                          review_mode=args.review_mode, require_review=args.require_review,
                          previous_registrations=args.previous_registrations, previous_no_additions=args.previous_no_additions)
    if args.command == "batch-review-plan":
        report, _, _, _ = batch_state(args.directory, preview_review=args.require_review)
        return {**report, "kind": "batch_review_plan"}
    if args.command == "batch-export":
        return batch_export(args.directory, args.output, stage=args.stage)
    report, _, item, _ = batch_state(args.directory, task=args.task, draft_path=args.draft)
    if args.command == "batch-packet":
        from dispatch_prompt import batch_packet
        from workflow_v2 import fingerprint

        if item is None:
            raise ValueError("所选任务须为通过原件回查且草稿可用或尚未提交的技术文献，才能生成单件包")
        packet = batch_packet(item["record"], item["assessment"]["next_entry"])
        # Hash the dispatch payload before attaching CLI-only metadata.
        return dict(packet, dispatch_status="local_only", packet_sha256=fingerprint(packet))
    if args.command == "batch-next":
        gap = report["first_gap"]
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
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result.get("issues") or result.get("warnings") or result.get("affected") or result.get("uncertain") else 0
    except (OSError, ValueError, UnicodeError, TypeError, KeyError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc), "note": BOUNDARY}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
