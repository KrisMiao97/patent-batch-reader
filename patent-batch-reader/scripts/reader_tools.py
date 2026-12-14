#!/usr/bin/env python3
"""Read-only inventory, record checks and resume planning. Python 3.10+."""
import argparse
from collections import Counter, OrderedDict, defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import unicodedata

sys.path.insert(0, str(Path(__file__).resolve().parent))

STATES = {"pending", "reading", "read", "self_checked", "independently_reviewed",
          "needs_revision", "blocked", "excluded"}
DONE = {"read", "self_checked", "independently_reviewed"}
EXTENSIONS = {".pdf", ".doc", ".docx", ".txt", ".md", ".json", ".html",
              ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"}
BOUNDARY = "文件与记录一致性检查；不证明实际阅读、图像核验或语义正确。"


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


def check(manifest, max_text_bytes=16 * 1024 * 1024):
    with Path(manifest).open(encoding="utf-8-sig") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                first = json.loads(line)
            except ValueError:
                break
            if isinstance(first, dict) and first.get("schema_version") == 2:
                from workflow_v2 import check as check_v2
                return check_v2(manifest, max_text_bytes)
            break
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


def scope_preview(paths):
    from workflow_v2 import candidate_originals
    notices = []
    candidates = [path for _, path in candidate_originals(paths, allow_empty=True, notices=notices)]
    over_count = len(candidates) > 10
    items, names = [], []
    known_pages = 0
    application_checks, application_paths = defaultdict(set), defaultdict(list)
    for path in candidates:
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
    return {"kind": "scope_preview", "candidate_count": len(candidates), "page_probe": not over_count,
            "known_pdf_pages": None if over_count else known_pages, "requires_confirmation": over_count or known_pages > 300,
            "candidates": items, "possible_family_or_divisional_groups": [
                group for key, group in title_groups.items() if key and len(group) > 1],
            "possible_application_number_groups": [
                {"application_number": "CN" + number, "check_digit": next(iter(application_checks[number]), None),
                 "paths": group}
                for number, group in application_paths.items()
                if len(group) > 1 and len(application_checks[number]) <= 1],
            "notices": notices,
            "note": "名称和申请线索仅供拟议批次，不证明同族或分案；未提取全文。全量阅读授权不等于并发授权。"}




class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main(argv=None):
    from workflow_v2 import TASK_TYPES
    parser = JsonArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("inventory").add_argument("directory", type=Path)
    sub.add_parser("scope-preview", help="不提取全文，预览可能的阅读范围").add_argument("paths", nargs="+", type=Path)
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
