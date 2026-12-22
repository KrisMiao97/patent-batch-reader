"""Versioned research records, dependency impact and immutable checkpoints."""
from collections import Counter, defaultdict, deque
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import unicodedata

DIMENSIONS = {
    "text": {"unknown", "pending", "partial", "complete"},
    "figures": {"unknown", "pending", "partial", "complete", "not_required"},
    "analysis": {"unknown", "pending", "draft", "complete", "needs_revision"},
    "self_review": {"unknown", "pending", "complete", "needs_revision"},
    "independent_review": {"unknown", "pending", "complete", "needs_revision"},
}
NOTE = "检查记录与版本一致性，不证明实际阅读、图像核验或语义正确。"
REVIEW_MODES = ("economy", "standard", "strict")
REVIEW_PLAN_VERSION = 1


def digest_bytes(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def fingerprint(value):
    return digest_bytes(canonical(value))


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def rows(path):
    result = []
    with Path(path).open(encoding="utf-8-sig") as stream:
        for line, text in enumerate(stream, 1):
            if not text.strip():
                continue
            try:
                item = json.loads(text)
                if not isinstance(item, dict):
                    raise ValueError("record must be an object")
            except ValueError as exc:
                raise ValueError(f"line {line}: {exc}") from exc
            result.append(item)
    if not result:
        raise ValueError("empty manifest")
    return result


CONTEXT_KEYS = ("question", "scope", "instructions_version")
TASK_TYPES = ("general", "drafting", "design-invalidity")
SKILL_DIR = Path(__file__).resolve().parents[1]
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".gif", ".bmp", ".svg", ".jp2"}


def is_reparse(path):
    try:
        info = Path(path).lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def lexical_path(path):
    path = Path(path)
    return path if path.is_absolute() else Path.cwd() / path


def reject_reparse_ancestors(path):
    path = lexical_path(path)
    for component in (*reversed(path.parents), path):
        if is_reparse(component):
            raise ValueError(f"symlink/junction or other reparse point not allowed: {component}")


def _physical_ancestors(path: Path):
    for ancestor in (path, *path.parents):
        try:
            info = ancestor.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        yield (info.st_dev, info.st_ino), path.parts[len(ancestor.parts):]


def path_is_within(path: Path, roots) -> bool:
    """Compare existing ancestors by identity, even when the destination does not exist."""
    ancestors = tuple(_physical_ancestors(path))
    for root in roots:
        anchor = next(_physical_ancestors(root), None)
        if anchor is None:
            continue
        identity, suffix = anchor
        # A missing protected path can still be addressed by its name under a shared ancestor.
        if any(key == identity and parts[:len(suffix)] == suffix for key, parts in ancestors):
            return True
    return False


def ensure_outside_skill_dir(path):
    """Reject writes into the running skill, including physical aliases."""
    path = lexical_path(path)
    absolute = Path(os.path.abspath(path))
    reject_reparse_ancestors(path)
    if path_is_within(absolute, (SKILL_DIR, Path(__file__).absolute().parents[1])):
        raise ValueError("output must be outside the skill directory")
    return absolute


def validate_context(value):
    context = require_mapping(value, "context")
    for key in CONTEXT_KEYS:
        if key not in context or (context[key] is not None and not isinstance(context[key], str)):
            raise ValueError("context." + key + " must be a string or null")
    return sorted(set(context) - set(CONTEXT_KEYS))


def context_known(context):
    return all(isinstance(context.get(key), str) and context[key].strip() for key in CONTEXT_KEYS)


def derived_roots(sources):
    """Map each source ID to its original; missing and null mean original."""
    roots = {}
    for sid in sources:
        chain, visited = [], set()
        current = sid
        while current not in roots:
            if current in visited:
                raise ValueError("derived_from cycle: " + " -> ".join(chain + [current]))
            visited.add(current)
            chain.append(current)
            parent = sources[current].get("derived_from")
            if parent is None:
                roots[current] = current
                break
            nonempty(parent, f"source {current} derived_from")
            if parent == current:
                raise ValueError("derived_from self reference: " + current)
            if parent not in sources:
                raise ValueError(f"derived_from unknown source: {current} -> {parent}")
            current = parent
        for node in chain:
            roots[node] = roots[current]
    return roots


def is_office_lock_name(name):
    return name.casefold().startswith(("~$", ".~lock."))


def explicit_lock_notice(path):
    return {"code": "explicit_lock_file", "path": str(path),
            "detail": "显式指定了锁文件名；仍按支持格式纳入，请核对是否为原件。"}


def candidate_originals(paths, *, allow_empty=False, notices=None):
    supported = {".pdf", ".doc", ".docx", ".txt", ".md"}
    skip_dirs = {".git", "__pycache__", "output", "outputs", "cache", "caches",
                 "preflight-cache", "render-cache", "eval-cases"}
    skip_names = {"analysis.md", "scope.md", "review.md", "issues.md", "prompt.md", "readme.md",
                  "skill.md", "maintenance.md", "manifest.jsonl", "topics.jsonl", "catalog.json", "handoff.json"}
    run_dirs = {"patents", "synthesis", "cache", "checkpoints", "render", "dispatch"}
    found = {}

    def add(path):
        reject_reparse_ancestors(path)
        path = path.resolve(strict=True)
        if not path.is_file() or path.suffix.lower() not in supported:
            raise ValueError("unsupported or unavailable original: " + str(path))
        key = os.path.normcase(str(path))
        if key in found:
            raise ValueError("duplicate input: " + str(path))
        found[key] = path

    def walk_error(exc):
        raise exc

    def reading_run(directory, names, dirs):
        labels = {name.casefold() for name in names}
        subdirs = {name.casefold() for name in dirs}
        return (Path(directory).name.casefold() == "reading-run" or
                bool(labels & {"manifest.jsonl", "scope.md", "issues.md"}) and bool(subdirs & run_dirs)
                or "patents" in subdirs and bool(subdirs & (run_dirs - {"patents"})))

    def inside_managed_directory(path):
        # Direct and nested entries must obey the same exclusion as a scan
        # that starts at the workspace root. Explicit *file* inputs bypass it.
        for part in (path, *path.parents):
            if part.name.casefold() not in run_dirs:
                continue
            parent = part.parent
            markers = {name for name in ("manifest.jsonl", "scope.md", "issues.md")
                       if (parent / name).is_file()}
            children = {name for name in run_dirs if (parent / name).is_dir()} | {part.name}
            if reading_run(parent, markers, children):
                return True
        return False

    def keep_dir(parent, name, managed):
        if (name.casefold() in skip_dirs or managed and name.casefold() in run_dirs
                or name.startswith((".building-", ".render-"))):
            return False
        item = Path(parent) / name
        reject_reparse_ancestors(item)
        return not (re.fullmatch(r"[0-9a-f]{64}", name) and (item / "manifest.json").is_file())

    for path in paths:
        path = lexical_path(path)
        reject_reparse_ancestors(path)
        path = path.resolve(strict=True)
        if path.is_dir():
            if inside_managed_directory(path):
                continue
            for parent, dirs, names in os.walk(path, followlinks=False, onerror=walk_error):
                managed = reading_run(parent, names, dirs)
                dirs[:] = sorted(d for d in dirs if keep_dir(parent, d, managed))
                for name in sorted(names):
                    if (not is_office_lock_name(name) and Path(name).suffix.lower() in supported
                            and name.casefold() not in skip_names):
                        add(Path(parent) / name)
        else:
            add(path)
            if notices is not None and is_office_lock_name(path.name):
                notices.append(explicit_lock_notice(path))
    if not found and not allow_empty:
        raise ValueError("no supported original documents")
    return sorted(found.items())


def init_manifest(paths, output, question=None, scope=None, instructions_version=None):
    from reader_tools import FileReader
    output = ensure_outside_skill_dir(output)
    reader = FileReader()
    records, identifiers, notices = [], set(), []
    for key, path in candidate_originals(paths, notices=notices):
        try:
            relative = Path(os.path.relpath(path, output.parent)).as_posix()
        except ValueError as exc:
            raise ValueError(f"cannot compute relative source path across Windows drives: {path}") from exc
        # Include the physical spelling as a discriminator when distinct Unicode
        # names on the same file system normalize to the same NFC path.
        stable = fingerprint([unicodedata.normalize("NFC", key), key])[:32]
        if stable in identifiers:
            raise ValueError("source ID hash collision: " + str(path))
        identifiers.add(stable)
        records.append({"schema_version": 2, "task_id": "task-" + stable, "inclusion": "included",
                        "sources": [{"source_id": "src-" + stable, "path": relative,
                                     "sha256": reader.digest(path)}],
                        "context": dict(zip(CONTEXT_KEYS, (question, scope, instructions_version))),
                        "progress": {key: "pending" for key in DIMENSIONS},
                        "dependencies_complete": False})
    write_new(output, b"\n".join(canonical(row) for row in records) + b"\n")
    return {"kind": "manifest_initialized", "output": str(output), "records": len(records), "issues": [], "notices": notices}


def write_new(path, raw):
    """Publish a complete new file; refuse overwrites, including racing writers."""
    path = ensure_outside_skill_dir(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".reader-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        ensure_outside_skill_dir(path)
        # Windows rename refuses an existing target; POSIX rename would replace it.
        if os.name == "nt":
            os.rename(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def resolve(base, value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("file path must be a nonempty string")
    path = Path(value)
    return path.resolve() if path.is_absolute() else (Path(base) / path).resolve()


def require_mapping(value, label):
    if not isinstance(value, dict):
        raise ValueError(label + " must be an object")
    return value


def require_list(value, label):
    if not isinstance(value, list):
        raise ValueError(label + " must be an array")
    return value


def nonempty(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label + " must be a nonempty string")
    return value


def validate_shape(row):
    require_mapping(row, "record")
    if type(row.get("schema_version")) is not int or row["schema_version"] != 2:
        raise ValueError("schema_version must be 2; run migrate for v1 records")
    nonempty(row.get("task_id"), "task_id")
    if row.get("inclusion") not in {"included", "excluded", "unknown"}:
        raise ValueError("inclusion must be included/excluded/unknown")
    state = require_mapping(row.get("progress"), "progress")
    for key, allowed in DIMENSIONS.items():
        if state.get(key) not in allowed:
            raise ValueError("invalid or missing progress." + key)
    for key in ("sources", "evidence", "required_materials", "blockers", "reviews"):
        require_list(row.get(key, []), key)
    validate_context(row.get("context"))
    if row.get("task_type", "general") not in TASK_TYPES:
        raise ValueError("unknown task_type")
    if not isinstance(row.get("dependencies_complete"), bool):
        raise ValueError("dependencies_complete must be boolean")


def overall(row):
    """A summary of supplied observations, never an observation inferred from files."""
    p = row["progress"]
    if row["inclusion"] == "excluded":
        return "excluded"
    if row["inclusion"] == "unknown":
        return "needs_attention"
    if row.get("blockers"):
        return "blocked"
    if "needs_revision" in p.values():
        return "needs_revision"
    if p["text"] == "complete" and p["figures"] in {"complete", "not_required"} and p["analysis"] == "complete":
        if p["independent_review"] == "complete":
            return "independently_reviewed"
        if p["self_review"] == "complete":
            return "self_checked"
        return "read"
    if any(value in {"partial", "complete", "draft"} for value in p.values()):
        return "reading"
    if "unknown" in p.values():
        return "needs_attention"
    return "pending"


def migrate(source, output):
    """Preserve original declarations; never infer observed reading from legacy status."""
    source, output = Path(source).resolve(), ensure_outside_skill_dir(output)
    converted = []
    path_keys = {"path"}

    def absolute_paths(value):
        if isinstance(value, dict):
            return {k: deepcopy(v) if k == "original_record" else
                    str(resolve(source.parent, v)) if k in path_keys and isinstance(v, str)
                    else absolute_paths(v) for k, v in value.items()}
        if isinstance(value, list):
            return [absolute_paths(v) for v in value]
        return value

    seen = set()
    for old in rows(source):
        task = nonempty(old.get("task_id"), "task_id")
        if task in seen:
            raise ValueError("duplicate task_id: " + task)
        seen.add(task)
        if old.get("schema_version") == 2:
            validate_shape(old)
            converted.append(absolute_paths(deepcopy(old)))
            continue
        if old.get("schema_version") != 1:
            raise ValueError("migration accepts explicit schema_version 1 or 2 only")
        new = absolute_paths(deepcopy(old))
        new["schema_version"] = 2
        new["legacy_status"] = new.pop("status", None)
        new["inclusion"] = "excluded" if new["legacy_status"] == "excluded" else "unknown"
        new["progress"] = {key: "unknown" for key in DIMENSIONS}
        new["context"] = {"question": None, "scope": None, "instructions_version": None}
        new["dependencies_complete"] = False
        new["reviews"] = []
        if "review" in new:
            new["legacy_review"] = new.pop("review")
        new["blockers"] = [{"id": "migration_confirmation", "reason": "需核对旧记录的独立状态维度与研究范围"}]
        new["migration"] = {"source_manifest": str(source), "original_record": deepcopy(old)}
        validate_shape(new)
        converted.append(new)
    write_new(output, b"\n".join(canonical(row) for row in converted) + b"\n")
    return {"kind": "migration", "output": str(output), "records": len(converted),
            "note": "新文件是待确认候选；原清单未修改，确认后再选定唯一权威清单。", "issues": []}


def validate_file_ref(ref, label):
    ref = require_mapping(ref, label)
    nonempty(ref.get("path"), label + ".path")
    sha = ref.get("sha256")
    if not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdefABCDEF" for c in sha):
        raise ValueError(label + ": missing or invalid sha256")
    return ref


def validate_locator(locator):
    locator = require_mapping(locator, "locator")
    validate_file_ref(locator.get("map"), "locator.map")
    if "entry_ids" in locator:
        ids = require_list(locator["entry_ids"], "locator.entry_ids")
        if "entry_id" in locator or not ids:
            raise ValueError("locator.entry_ids must be nonempty and cannot coexist with entry_id")
        for entry_id in ids:
            nonempty(entry_id, "locator.entry_ids item")
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate locator.entry_ids")
    else:
        nonempty(locator.get("entry_id"), "locator.entry_id")


def physical_page(entry):
    page = entry.get("page")
    return page if entry.get("kind") == "page" and type(page) is int and page > 0 else None


def validate_quote(evidence, eid):
    start, end = evidence.get("start"), evidence.get("end")
    quote = nonempty(evidence["quote"], f"quote: {eid}")
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        raise ValueError("invalid quote offsets: " + eid)
    return start, end, quote


def check_locator(evidence, sid, sources, source_defs, reader, map_path, report):
    mapping = require_mapping(read_json(map_path), "locator map")
    path, actual = sources[sid]
    parent = source_defs[sid].get("derived_from")
    original = sources.get(parent, (None, None))[1] if parent is not None else actual
    if not original or mapping.get("source_sha256") != original:
        report("locator_original_unbound")
    expected_text = actual
    if parent is None and path.suffix.lower() in {".txt", ".md"}:
        expected_text = digest_bytes(reader.text(path).encode("utf-8"))
    if not expected_text or mapping.get("text_sha256") != expected_text:
        report("locator_version_changed")
    locator = evidence["locator"]
    entries = require_list(mapping.get("entries"), "locator map entries")
    by_id = {}
    for entry in entries:
        require_mapping(entry, "locator map entry")
        key = nonempty(entry.get("id"), "locator map entry id")
        if key in by_id:
            raise ValueError("duplicate locator map entry: " + key)
        by_id[key] = entry
    ids = locator["entry_ids"] if "entry_ids" in locator else [locator["entry_id"]]
    if any(key not in by_id for key in ids):
        report("locator_missing")
        return
    found = [by_id[key] for key in ids]
    if "entry_ids" in locator:
        if "quote" not in evidence:
            report("locator_span_mismatch", "entry_ids requires a continuous quote")
            return
        if any(physical_page(entry) is None for entry in found):
            report("locator_span_mismatch", "entry_ids must designate physical page entries with positive page numbers")
            return
    for entry in found:
        if (entry.get("mapping") == "unconfirmed" or
                (any(k in entry or k in locator for k in ("claim", "figure"))
                 or ("paragraph" in entry or "paragraph" in locator) and entry.get("mapping") != "xml-order")
                and not all(isinstance(entry.get(k), str) and entry[k].strip()
                            for k in ("confirmed_by", "confirmation_source"))):
            report("locator_unconfirmed", entry["id"])
    for key in ("page", "paragraph", "claim", "figure", "region"):
        if key in locator and any(locator[key] != entry.get(key) for entry in found):
            report("locator_mismatch", key)
    if "quote" not in evidence:
        return
    for entry in found:
        left, right = entry.get("start"), entry.get("end")
        if type(left) is not int or type(right) is not int or not 0 <= left < right:
            raise ValueError("invalid locator map entry span: " + entry["id"])
    start, end = evidence["start"], evidence["end"]
    if not (found[0]["start"] <= start < found[0]["end"] and found[-1]["start"] < end <= found[-1]["end"]):
        report("locator_span_mismatch")
    if len(found) == 1:
        return
    # Page entries are the physical, contiguous base mapping; extra claim/paragraph
    # annotations and separator entries are not counted as another physical page.
    page_ids = [entry["id"] for entry in entries if entry.get("kind") == "page"]
    first = page_ids.index(ids[0])
    text = reader.text(path)
    if page_ids[first:first + len(ids)] != ids or any(
            b["page"] != a["page"] + 1
            or a["end"] > b["start"]
            or text[a["end"]:b["start"]] not in ("", "\f", "\f\n", "\f\r\n")
            for a, b in zip(found, found[1:])):
        report("locator_span_mismatch", "cross-page sequence is not contiguous")


def check(manifest, max_text_bytes=16 * 1024 * 1024):
    from reader_tools import FileReader
    manifest = Path(manifest).resolve()
    reader = FileReader(max_text_bytes)
    tasks, issues, seen = [], [], set()

    def add(task, code, detail):
        issues.append({"task_id": task, "code": code, "detail": detail})

    def file_ref(ref, task, label):
        ref = validate_file_ref(ref, label)
        path = resolve(manifest.parent, ref["path"])
        expected = ref["sha256"]
        try:
            actual = reader.digest(path)
            if actual != expected.lower():
                add(task, "fingerprint_changed", label + ": " + str(path))
            return path, actual
        except (OSError, ValueError) as exc:
            add(task, "file_unavailable", label + ": " + str(exc))
            return path, None

    for index, row in enumerate(rows(manifest), 1):
        task = row.get("task_id") if isinstance(row.get("task_id"), str) else None
        try:
            validate_shape(row)
            if task in seen:
                add(task, "duplicate_task_id", task)
            seen.add(task)
            status = overall(row)
            tasks.append({"task_id": task, "record": index, "status": status,
                          "progress": row["progress"], "blockers": row.get("blockers", []),
                          "resume": row.get("checkpoint"), "issues": row.get("issues", [])})
            if row["inclusion"] == "excluded":
                nonempty(row.get("exclusion_reason"), "exclusion_reason")
                continue
            if not context_known(row["context"]):
                add(task, "context_unknown", "研究问题、范围或指令版本未确认")
            sources = {}
            source_defs = {}
            for source in row.get("sources", []):
                require_mapping(source, "source")
                sid = nonempty(source.get("source_id"), "source_id")
                if sid in sources:
                    raise ValueError("duplicate source_id: " + sid)
                sources[sid] = file_ref(source, task, "source " + sid)
                source_defs[sid] = source
            try:
                derived_roots(source_defs)
            except ValueError as exc:
                add(task, "invalid_derived_from", str(exc))
            if row["progress"]["text"] == "complete" and not sources:
                add(task, "missing_sources", "文字完成但没有来源")
            materials = row.get("required_materials", [])
            for material in materials:
                require_mapping(material, "required_material")
                if material.get("source_id") not in sources:
                    add(task, "material_source_unknown", str(material.get("id")))
                if row["progress"]["figures"] == "complete" and material.get("checked") is not True:
                    add(task, "incomplete_material", str(material.get("id")))
            if row["progress"]["figures"] == "not_required":
                nonempty(row.get("figures_not_required_reason"), "figures_not_required_reason")
                if materials:
                    add(task, "material_conflict", "存在必要材料但声称不需要核图")
            if row["progress"]["figures"] == "complete" and not materials:
                add(task, "material_inventory_unknown", "图件完成但必要材料清单为空")
            evidence_ids = set()
            for evidence in row.get("evidence", []):
                require_mapping(evidence, "evidence")
                eid = nonempty(evidence.get("evidence_id"), "evidence_id")
                if eid in evidence_ids:
                    raise ValueError("duplicate evidence_id: " + eid)
                evidence_ids.add(eid)
                sid = nonempty(evidence.get("source_id"), "evidence.source_id")
                if sid not in sources:
                    add(task, "unknown_source", sid)
                    continue
                path, actual = sources[sid]
                declared = evidence.get("source_sha256")
                if declared is None:
                    add(task, "stale_evidence", eid + ": missing source_sha256")
                elif not isinstance(declared, str) or declared.lower() != actual or actual is None:
                    add(task, "stale_evidence", eid + ": source_sha256 changed or unavailable")
                source_kind = source_defs[sid].get("media_kind")
                image = (evidence.get("media_kind") == "image" or source_kind == "image"
                         or path.suffix.lower() in IMAGE_SUFFIXES
                         or any(m.get("source_id") == sid and m.get("kind") == "figure" for m in materials))
                if "quote" in evidence:
                    start, end, quote = validate_quote(evidence, eid)
                    try:
                        text = reader.text(path)
                        if end > len(text) or text[start:end] != quote:
                            add(task, "quote_mismatch", eid)
                    except (OSError, ValueError) as exc:
                        add(task, "quote_unchecked", eid + ": " + str(exc))
                elif not image:
                    add(task, "missing_evidence_quote", eid)
                locator = evidence.get("locator")
                if locator is not None:
                    validate_locator(locator)
                    map_path, map_hash = file_ref(locator["map"], task, "locator map")
                    if map_hash == locator["map"]["sha256"].lower():
                        def report(code, detail=None):
                            add(task, code, eid + (": " + detail if detail else ""))
                        try:
                            check_locator(evidence, sid, sources, source_defs, reader, map_path, report)
                        except (OSError, ValueError, TypeError) as exc:
                            report("locator_invalid", str(exc))
                elif any(key in evidence for key in ("page", "paragraph", "claim", "figure")):
                    add(task, "locator_unmapped", eid + ": 定位标签未绑定映射")
            analysis_hash = None
            analysis = row.get("analysis")
            identity_hash = fingerprint(document_identity(row))
            if analysis is not None:
                _, analysis_hash = file_ref(analysis, task, "analysis")
                if analysis.get("context_sha256") != fingerprint(row["context"]):
                    add(task, "analysis_context_changed", "分析不适用于当前研究问题/范围/指令版本")
                if "identity_sha256" in analysis and analysis["identity_sha256"] != identity_hash:
                    add(task, "analysis_identity_changed", "文献公开号、版本或语言已变，须回查分析")
                bindings = require_mapping(analysis.get("source_sha256"), "analysis.source_sha256")
                if set(bindings) != set(sources) or any(bindings[k] != v[1] or v[1] is None for k, v in sources.items()):
                    add(task, "analysis_sources_changed", "分析来源绑定过期或不完整")
            elif row["progress"]["analysis"] == "complete":
                add(task, "missing_analysis", "分析完成但没有文件")
            review_kinds = set()
            for review in row.get("reviews", []):
                require_mapping(review, "review")
                kind = review.get("kind")
                if kind not in {"self", "independent"}:
                    raise ValueError("invalid review kind")
                review_kinds.add(kind)
                nonempty(review.get("scope"), "review.scope")
                author = nonempty(row.get("author"), "author")
                reviewer = nonempty(review.get("reviewer"), "reviewer")
                if kind == "independent" and author.strip().casefold() == reviewer.strip().casefold():
                    add(task, "same_reviewer", "独立复核者与作者相同")
                file_ref(review, task, "review")
                if analysis_hash is None or review.get("analysis_sha256") != analysis_hash or review.get("context_sha256") != fingerprint(row["context"]):
                    add(task, "stale_review", kind)
                if "identity_sha256" in review and review["identity_sha256"] != identity_hash:
                    add(task, "stale_review", kind + ": document identity")
                bindings = require_mapping(review.get("source_sha256"), "review.source_sha256")
                if set(bindings) != set(sources) or any(bindings[k] != v[1] or v[1] is None for k, v in sources.items()):
                    add(task, "stale_review", kind + ": sources")
            for dimension, kind in (("self_review", "self"), ("independent_review", "independent")):
                if row["progress"][dimension] == "complete" and kind not in review_kinds:
                    add(task, "missing_review", kind)
            if row.get("status") is not None and row["status"] != status:
                add(task, "summary_conflict", "手填总状态与分维度记录不一致")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            add(task, "invalid_record", f"record {index}: {exc}")
    affected = {i["task_id"] for i in issues}
    for task in tasks:
        task["effective_status"] = "needs_attention" if task["task_id"] in affected else task["status"]
    return {"kind": "v2_record_check", "tasks": tasks, "issues": issues,
            "derived_status_counts": dict(Counter(t["effective_status"] for t in tasks)),
            "io": {"unique_files_hashed": reader.hash_reads, "text_reads": reader.text_reads}, "note": NOTE}


def plan(report):
    queues = {k: [] for k in ("repair_records", "revise", "resume", "start", "blocked", "clarify")}
    affected = {i["task_id"] for i in report["issues"]}
    mapping = {"needs_revision": "revise", "reading": "resume", "pending": "start",
               "blocked": "blocked", "needs_attention": "clarify"}
    for task in report["tasks"]:
        key = "repair_records" if task["task_id"] in affected else mapping.get(task["status"])
        if key:
            queues[key].append(task)
    return {"kind": "v2_resume_plan", "queues": queues, "issues": report["issues"], "note": NOTE}


def document_identity(row):
    """Describe the selected document separately from the analysis context."""
    identity = {key: row[key] for key in ("publication_id", "publication_number", "publication",
                                         "document_id", "application_id", "version", "language") if key in row}
    decision = row.get("decision_id")
    if decision is not None and not isinstance(decision, str):
        raise ValueError("decision_id must be a string or null")
    if decision and decision.strip():
        identity["decision_id"] = decision
    return identity


def task_bindings(row, base, task_type=None):
    """Rehash actual files; only used for consistency and snapshot comparisons."""
    from reader_tools import FileReader
    reader = FileReader()
    source_hashes = {s["source_id"]: reader.digest(resolve(base, s["path"])) for s in row.get("sources", [])}
    result = {"context_sha256": fingerprint(row["context"]), "source_sha256": source_hashes,
            "analysis_sha256": reader.digest(resolve(base, row["analysis"]["path"])) if row.get("analysis") else None}
    if document_identity(row):
        result["identity_sha256"] = fingerprint(document_identity(row))
    result.update(specialty_binding(task_type or row.get("task_type", "general")))
    return result


def specialty_binding(task_type):
    if task_type not in TASK_TYPES:
        raise ValueError("unknown task_type")
    if task_type == "general":
        return {}
    name = {"drafting": "drafting-study.md", "design-invalidity": "design-invalidity-study.md"}[task_type]
    guide = SKILL_DIR / "references" / name
    return {"specialty": {"task_type": task_type, "guide_sha256": digest_bytes(guide.read_bytes())}}


def node_id(value, label):
    value = nonempty(value, label)
    if "/" in value:
        raise ValueError(label + " must not contain /")
    return value


def validate_graph_record(row):
    """Reject malformed node definitions before hashing any graph inputs."""
    validate_shape(row)
    node_id(row["task_id"], "task_id")
    definitions = {}
    for source in row.get("sources", []):
        ref = validate_file_ref(source, "source")
        sid = node_id(ref.get("source_id"), "source_id")
        if sid in definitions:
            raise ValueError("duplicate dependency node: source " + sid)
        definitions[sid] = ref
    derived_roots(definitions)
    for evidence in row.get("evidence", []):
        evidence = require_mapping(evidence, "evidence")
        eid = node_id(evidence.get("evidence_id"), "evidence_id")
        if "quote" in evidence:
            validate_quote(evidence, eid)
        sid = node_id(evidence.get("source_id"), "evidence.source_id")
        if sid not in definitions:
            raise ValueError("unknown evidence dependency: " + sid)
        if evidence.get("locator") is not None:
            validate_locator(evidence["locator"])
    analysis = row.get("analysis")
    if analysis is not None:
        validate_file_ref(analysis, "analysis")
        require_mapping(analysis.get("source_sha256"), "analysis.source_sha256")
    for review in row.get("reviews", []):
        validate_file_ref(review, "review")
        require_mapping(review.get("source_sha256"), "review.source_sha256")
    for material in row.get("required_materials", []):
        require_mapping(material, "required_material")


def snapshot(manifest, topics=None):
    """Stable node IDs: task/<id>, source/<task>/<source>, evidence/<task>/<id>, etc."""
    from reader_tools import FileReader
    manifest = Path(manifest).resolve()
    reader = FileReader()
    nodes, problems = {}, []

    def node(key, kind, value, deps, complete=True):
        if key in nodes:
            raise ValueError("duplicate dependency node: " + key)
        nodes[key] = {"kind": kind, "fingerprint": fingerprint(value), "depends_on": deps, "complete": complete}

    records = rows(manifest)
    for row in records:
        validate_graph_record(row)
    for row in records:
        tid = row["task_id"]
        context_id = "context/" + tid
        node(context_id, "context", row["context"], [])
        identity = document_identity(row)
        identity_ids = ["identity/" + tid] if identity else []
        if identity_ids:
            node(identity_ids[0], "identity", identity, [])
        source_ids = []
        for s in row.get("sources", []):
            sid = nonempty(s.get("source_id"), "source_id")
            if "/" in sid:
                raise ValueError("source_id must not contain /")
            key = f"source/{tid}/{sid}"
            source_ids.append(key)
            try:
                actual = reader.digest(resolve(manifest.parent, s["path"]))
            except (OSError, ValueError) as exc:
                actual = None
                problems.append({"node": key, "detail": str(exc)})
            fresh = actual == s["sha256"].lower()
            if actual is not None and not fresh:
                problems.append({"node": key, "detail": "source fingerprint changed"})
            is_derived = s.get("derived_from") is not None
            deps = [f"source/{tid}/{s['derived_from']}"] if is_derived else identity_ids
            # Paths can change without altering content; conversion settings cannot.
            node(key, "derived" if is_derived else "source", {"sha256": actual, "conversion": s.get("conversion")}, deps, fresh)
        evidence_ids = []
        for e in row.get("evidence", []):
            key = f"evidence/{tid}/{e['evidence_id']}"
            evidence_ids.append(key)
            locator_hash = None
            if e.get("locator") is not None:
                try:
                    locator_hash = reader.digest(resolve(manifest.parent, e["locator"]["map"]["path"]))
                except (OSError, ValueError) as exc:
                    problems.append({"node": key, "detail": str(exc)})
            locator = e.get("locator")
            locator_fresh = locator is None or locator_hash == locator["map"]["sha256"].lower()
            if not locator_fresh:
                problems.append({"node": key, "detail": "locator map missing or changed"})
            node(key, "evidence", {"record": e, "locator_sha256": locator_hash},
                 [f"source/{tid}/{e['source_id']}"], row["dependencies_complete"] and locator_fresh)
        aid = "analysis/" + tid
        analysis = row.get("analysis")
        try:
            ahash = reader.digest(resolve(manifest.parent, analysis["path"])) if analysis else None
        except (OSError, ValueError) as exc:
            ahash = None
            problems.append({"node": aid, "detail": str(exc)})
        node(aid, "analysis", {"sha256": ahash, "bindings": analysis}, [context_id] + identity_ids + source_ids + evidence_ids, row["dependencies_complete"] and ahash is not None)
        for i, review in enumerate(row.get("reviews", [])):
            try:
                rhash = reader.digest(resolve(manifest.parent, review["path"]))
            except (OSError, ValueError) as exc:
                rhash = None
                problems.append({"node": f"review/{tid}/{i}", "detail": str(exc)})
            node(f"review/{tid}/{i}", "review", {"record": review, "sha256": rhash}, [aid], rhash is not None)
        node("task/" + tid, "task", {"progress": row["progress"], "inclusion": row["inclusion"]}, [aid], row["dependencies_complete"])
    if topics:
        for topic in rows(topics):
            deps = require_list(topic.get("depends_on"), "topic.depends_on")
            for dep in deps:
                nonempty(dep, "topic dependency ID")
            if len(set(deps)) != len(deps):
                raise ValueError("duplicate topic dependency")
            key = "topic/" + node_id(topic.get("topic_id"), "topic_id")
            node(key, "topic", topic, deps, topic.get("dependencies_complete") is True)
    for key, value in nodes.items():
        missing = [d for d in value["depends_on"] if d not in nodes]
        if missing:
            raise ValueError(f"{key}: unknown dependencies: " + ", ".join(missing))
    # Cycles have no defensible direction of impact; reject instead of silently sorting.
    pending = {key: len(value["depends_on"]) for key, value in nodes.items()}
    downstream = defaultdict(list)
    for key, value in nodes.items():
        for dep in value["depends_on"]:
            downstream[dep].append(key)
    ready = deque(key for key, count in pending.items() if count == 0)
    ordered = []
    while ready:
        key = ready.popleft()
        ordered.append(key)
        for dependent in downstream[key]:
            pending[dependent] -= 1
            if pending[dependent] == 0:
                ready.append(dependent)
    if len(ordered) != len(nodes):
        raise ValueError("dependency cycle at " + next(key for key in pending if pending[key]))
    # A first snapshot must not turn already stale records into a clean baseline.
    by_task = {row["task_id"]: row for row in records}
    for problem in check(manifest)["issues"]:
        tid = problem.get("task_id")
        problems.append({"node": "task/" + tid if tid else "manifest", "detail": problem})
        if tid:
            for key in ("analysis/" + tid, "task/" + tid):
                if key in nodes:
                    nodes[key]["complete"] = False
            code = problem["code"]
            if code.startswith(("quote_", "locator_", "stale_evidence", "missing_evidence")):
                detail = problem["detail"]
                for e in by_task[tid].get("evidence", []):
                    eid = e["evidence_id"]
                    if detail == eid or detail.startswith(eid + ": "):
                        nodes[f"evidence/{tid}/{eid}"]["complete"] = False
            if code in {"stale_review", "same_reviewer", "missing_review"}:
                for key in downstream.get("analysis/" + tid, []):
                    if nodes[key]["kind"] == "review":
                        nodes[key]["complete"] = False
    for key in ordered:
        if any(not nodes[dep]["complete"] for dep in nodes[key]["depends_on"]):
            nodes[key]["complete"] = False
    return {"schema_version": 1, "kind": "dependency_snapshot", "nodes": nodes, "issues": problems, "note": NOTE}


def impact(before, after):
    for data in (before, after):
        if data.get("kind") != "dependency_snapshot":
            raise ValueError("impact expects dependency snapshots")
    old, new = before["nodes"], after["nodes"]
    changed = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
    reverse = defaultdict(set)
    for dataset in (old, new):
        for key, val in dataset.items():
            for dep in val["depends_on"]:
                reverse[dep].add(key)
    affected = set(changed)
    queue = deque(sorted(changed))
    while queue:
        for key in reverse[queue.popleft()]:
            if key not in affected:
                affected.add(key)
                queue.append(key)
    uncertain_set = {k for k, v in new.items() if not v["complete"]}
    uncertain_queue = deque(uncertain_set)
    while uncertain_queue:
        for key in reverse[uncertain_queue.popleft()]:
            if key in new and key not in uncertain_set:
                uncertain_set.add(key)
                uncertain_queue.append(key)
    uncertain = sorted(uncertain_set)
    # Incomplete records always need attention, even on first/unchanged snapshots.
    actions = []
    for key in sorted(affected):
        kind = new.get(key, old.get(key))["kind"]
        action = "recheck_locator" if kind in {"derived", "evidence"} else "review_content"
        actions.append({"node": key, "action": action, "reason": "direct_change" if key in changed else "dependency_change"})
    return {"kind": "dependency_impact", "changed": sorted(changed), "affected": actions,
            "uncertain": uncertain, "issues": after.get("issues", []),
            "note": "只生成重查建议，不改阅读进度或宣称结论错误。定位变化先核定位；确认内容改变后再修订判断。"}


def select_task(manifest, task_id):
    matched = [r for r in rows(manifest) if r.get("task_id") == task_id]
    if len(matched) != 1:
        raise ValueError("task_id must identify exactly one record")
    validate_shape(matched[0])
    return matched[0]


def checkpoint(manifest, task_id, state_path, directory, task_type=None):
    manifest = Path(manifest).resolve()
    row = select_task(manifest, task_id)
    problems = [i for i in check(manifest)["issues"] if i["task_id"] in {task_id, None}]
    if problems:
        raise ValueError("resolve task record issues before saving a checkpoint: " + str(problems))
    state = require_mapping(read_json(state_path), "checkpoint state")
    for key in ("position", "next_entry"):
        require_mapping(state.get(key), key)
        sid = nonempty(state[key].get("source_id"), key + ".source_id")
        if sid not in {s["source_id"] for s in row.get("sources", [])}:
            raise ValueError(key + " refers to unknown source")
        if not state[key].get("locator"):
            raise ValueError(key + " requires a real locator")
    for key in ("terms", "claim_example_links", "conditions", "conflicts", "open_questions", "read_ranges"):
        require_list(state.get(key), key)
    data = {"kind": "reading_checkpoint", "schema_version": 1, "task_id": task_id,
            "created_at": datetime.now(timezone.utc).isoformat(), "provisional": True,
            "bindings": task_bindings(row, manifest.parent, task_type), "state": state}
    path = ensure_outside_skill_dir(directory) / (fingerprint(data) + ".json")
    write_new(path, canonical(data) + b"\n")
    return {"kind": "checkpoint_saved", "path": str(path), "sha256": digest_bytes(path.read_bytes()), "issues": [], "note": "保存工作态，不改变阅读或复核状态。"}


def read_checkpoint(task_id, checkpoint_path):
    saved = require_mapping(read_json(checkpoint_path), "检查点 JSON 对象")
    if saved.get("kind") != "reading_checkpoint" or saved.get("task_id") != task_id:
        raise ValueError("checkpoint identity mismatch")
    if Path(checkpoint_path).stem != fingerprint(saved):
        raise ValueError("checkpoint content fingerprint does not match its immutable filename")
    return saved


def changed_checkpoint_bindings(saved, current):
    bindings = require_mapping(saved.get("bindings", {}), "checkpoint bindings")
    return [key for key in sorted(set(current) | set(bindings)) if current.get(key) != bindings.get(key)]


def resume(manifest, task_id, checkpoint_path, task_type=None):
    manifest = Path(manifest).resolve()
    row = select_task(manifest, task_id)
    saved = read_checkpoint(task_id, checkpoint_path)
    changes = changed_checkpoint_bindings(saved, task_bindings(row, manifest.parent, task_type))
    problems = [i for i in check(manifest)["issues"] if i["task_id"] in {task_id, None}]
    if changes:
        problems.append({"code": "stale_checkpoint", "detail": changes})
    return {"kind": "resume_context", "task_id": task_id, "stale": bool(changes or problems), "changed_bindings": changes,
            "context": row["context"], "progress": row["progress"], "sources": row.get("sources", []),
            "checkpoint": saved["state"], "provisional": True,
            "issues": problems,
            "next_action": "先核对变化并修订工作态" if changes or problems else "从记录位置接续，按需要回查前文",
            "note": "只输出本篇恢复材料入口；不加载全部历史正文，不将工作态当最终结论。"}


_CLAIM_LAYOUT = str.maketrans({
    **{code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)},
    **dict.fromkeys(map(ord, "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"), "\n"),
    ord("\ufe52"): ".", ord("\ufe55"): ":", ord("\ufe5a"): ")",
})
_CLAIM_SPACES = re.compile(r"[^\S\n]|\ufeff")
_CLAIM_MARK = re.compile(
    r"(?:\A|(?<=[\n 。！？；;:!?])|(?<=\.)(?<![0-9]\.))"
    r"(?:\( *([0-9]+) *\)|([0-9]+) *([.、:)])|([0-9]+)(?=[ \n]|$))"
)
_CLAIM_HEADER = re.compile(r"(?:权\s*利\s*要\s*求(?:\s*书)?|claims)[:：]?", re.IGNORECASE)
_CLAIM_SENTENCE_END = frozenset("。！？.!?")
_CLAIM_UNIT = (
    r"毫米|厘米|千米|微米|纳米|米|毫克|千克|克|毫升|升|度|秒|分钟|小时"
    r"|倍|个|次|mm|cm|km|[μu]m|nm|m|kg|mg|g|mL|L|%|°C|°|kHz|Hz|MPa|kPa|Pa"
)
_QUANTITY_END = r"\s*(?=$|\.(?:\s|$)|[,;:!?。！？)\]、±+×÷~–—<>=]|的|为|时|至|到|以上|以下|之间)"
_UNIT_TAIL = re.compile(rf"(?:{_CLAIM_UNIT}){_QUANTITY_END}")
_DECIMAL_TAIL = re.compile(
    rf"[0-9]+(?:\.[0-9]+)*(?:\s*(?:{_CLAIM_UNIT}))?{_QUANTITY_END}"
)
_REFERENCE_NAKED_NUMBER = r"第?\s*[0-9]+(?:\s*项)?\s*"
_REFERENCE_NUMBER = rf"(?:权利要求\s*)?{_REFERENCE_NAKED_NUMBER}"
_REFERENCE_JOIN = r"(?:[,、]|或(?:者)?|以及|及|和)"
_REFERENCE_RANGE = r"[-—–−~至到]"
_REFERENCE_TERM = rf"{_REFERENCE_NUMBER}(?:{_REFERENCE_RANGE}\s*{_REFERENCE_NUMBER})?"
_REFERENCE_TERMS = rf"(?P<terms>{_REFERENCE_TERM}(?:{_REFERENCE_JOIN}\s*{_REFERENCE_TERM})*)"
_REFERENCE_SELECTION = r"(?:任(?:意|选|取|何)?[一1]\s*(?:项(?:\s*权利要求)?|权利要求|个)?|任选其一|之一)"
_REFERENCE_CHOICE = rf"(?:中(?:\s*的)?)?\s*(?:{_REFERENCE_SELECTION}\s*)?"
_REFERENCE_PREDICATE = r"所(?:述|记载|限定|定义|界定)"
_CLAIM_REFERENCE = re.compile(
    r"(?:根据|如|按照|依照|依据|按)?\s*权利要求\s*"
    rf"{_REFERENCE_TERMS}{_REFERENCE_CHOICE}"
)
_CLAIM_REFERENCE_END = re.compile(
    rf"(?:{_REFERENCE_PREDICATE}|记载|限定)\s*(?:的\s*)?|的\s*|[,;:]\s*(?=其|所述)"
)
# Associated alternatives can share the final predicate. Leave the next group for the mention scan to verify.
_ASSOCIATED_REFERENCE = re.compile(
    rf"权利要求\s*{_REFERENCE_TERMS}{_REFERENCE_CHOICE}(?:{_REFERENCE_PREDICATE}|(?=或(?:者)?\s*权利要求))"
)
_INDEPENDENT_OPEN = re.compile(r"(?:一种|一项|一套|一组|用于|A\s|An\s)", re.IGNORECASE)
_BARE_INDEPENDENT_OPEN = re.compile(
    r"[^,;:.!?。]*(?:组件|设备|方法|装置|系统|机构|结构|模块|材料|组合物|制品|电路|介质|程序|终端|部件|单元)"
    r"\s*,\s*(?:所述[^,;:。]{1,30}?)?(?:包括|包含|具有|设有|由|其特征在于|能够|用于|应用于)"
)
_DEPENDENT_OPEN = re.compile(r"(?:根据|如|依照|依赖|按照|依据|按|权利要求)")
_CLAIM_MENTION = re.compile(
    r"权\s*利\s*(?:要\s*求|(?=(?:第\s*)?[0-9]))|权\s*要\s*求(?=\s*[0-9])|\bclaims?\s+[0-9]",
    re.IGNORECASE,
)
_REFERENCE_MENTION = re.compile(
    rf"{_CLAIM_MENTION.pattern}|{_REFERENCE_JOIN}\s*{_REFERENCE_NAKED_NUMBER}"
    rf"(?:{_REFERENCE_RANGE}\s*{_REFERENCE_NAKED_NUMBER})?"
    rf"(?={_REFERENCE_CHOICE}(?:{_REFERENCE_PREDICATE}|述|记载|限定)"
    rf"|(?:中(?:\s*的)?)?\s*{_REFERENCE_SELECTION}|中\s*(?:任|第|[,;:。.]|$)"
    r"|(?:以|之)[前后上下]\s*(?:若干项|第)|等(?:若干)?权项)",
    re.IGNORECASE,
)
# Keep the versionless prose recognizer aligned with materials.BATCH_COUNTRIES.
# materials imports this module; the jurisdiction regression test checks both without a reverse import.
_PUBLICATION_OFFICES = (
    r"AT|AU|BE|BR|CA|CH|CN|DE|DK|EA|EP|ES|FI|FR|GB|HK|HU|IE|IL|IN|IT|JP|KR|LU"
    r"|MX|NL|NO|NZ|PL|PT|RU|SE|SG|TW|US|WO|ZA"
)
_PUBLICATION_DIGITS = r"[ \t-]*[0-9](?:(?:[ \t]*[./,-][ \t]*|[ \t]+)?[0-9]){4,15}"
_PUBLICATION_MENTION = re.compile(
    rf"(?<![A-Z0-9])(?:[A-Z]{{2}}{_PUBLICATION_DIGITS}[ \t-]*[A-Z][0-9]?"
    rf"|(?:{_PUBLICATION_OFFICES}){_PUBLICATION_DIGITS}"
    rf"|(?:{_PUBLICATION_OFFICES})[0-9]+(?:[A-Z][0-9]?)?"
    r"|US[ \t-]*D[0-9]+(?:[ \t-]*S[0-9]?)?)(?![A-Z0-9])",
    re.ASCII | re.IGNORECASE,
)
_PUBLICATION_KIND_SUFFIX = re.compile(r"(?<=[0-9])[a-z][0-9]?$")
_DESCRIPTION_HEADING = re.compile(
    r"(?:\A|(?<=[\r\n。！？；.!?]))[ \t\u3000\ufeff]*"
    r"(?:技术领域|背景技术|发明内容|实用新型内容|附图说明|具体实施方式|具体实施例"
    r"|实施方式\s*[0-9０-９一二三四五六七八九十]+|实施例\s*[0-9０-９一二三四五六七八九十]+)"
    r"(?=[:：\s]|本(?:发明|实用新型|申请|实施例)|如图|现有|\Z)"
)
_SENTENCE_END = re.compile(r"[。！？!?；;]+[”’」』）】)]*|(?<!\d)\.(?!\S)|\r\n|[\r\n]")
_SECTION_GROUP_SIZE = 800
_TRUNCATION = re.compile(r"(?:\[\s*(?:截断|truncated)\s*\]|……|\.{3})\s*\Z", re.IGNORECASE)
_BATCH_IDENTITY = ("task_id", "run_id", "generation", "record_sha256")
_CLAIM_DRAFT_FIELDS = {
    "independent": ("subject", "features", "relation"),
    "dependent": ("addition",),
}
_VAGUE_FINDING = re.compile(
    r"(?:无|略|无内容|无具体内容|同上|参见(?:原文|上文|说明书|权利要求\d*)|"
    r"详见(?:原文|上文|说明书)|已(?:读|阅读|核实|检查)(?:完毕)?|待(?:核|核对|确认|补充|定|续)|"
    r"未(?:知|提供|填写|提及)|占位|略述|内容略|不详|"
    r"(?:存在|包含|描述|有|采用|包括)?(?:相关|上述|相应|具体)?(?:技术特征|技术方案|技术内容|结构关系|"
    r"技术领域|背景技术|发明内容|实用新型内容|实施方式|实施例|附图说明|"
    r"进一步限定|新增内容|必要特征|实质理解|实质发现)|如(?:下|上|原文)所述|"
    r"tbd|todo|xxx+|na|none|unknown|pending|placeholder|seetext|seeabove|sameasabove)"
)
_QUOTE_INTRO = re.compile(r"^(?:原文(?:记载|表明|显示|称|为|提到|指出)|引文|引用原文)")
_GENERIC_READING_TERMS = re.compile(
    r"本发明|本申请|(?:本|该|此)?(?:装置|设备|方法|系统)|所述|上述|相关|技术方案|技术特征|技术内容|其特征在于|"
    r"包括|包含|具有|用于|设置|进行|能够|采用|提供|一个|一种|权利\s*要求|关联|引用"
)
_READING_WORD = re.compile(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+")
_GENERIC_ENGLISH_WORDS = frozenset({
    "an", "and", "apparatus", "are", "as", "at", "be", "by", "can", "claim", "comprises", "comprising",
    "device", "for", "from", "has", "in", "includes", "into", "invention", "is", "it", "method", "of",
    "on", "or", "said", "system", "that", "the", "this", "to", "with",
})


def _reference_numbers(terms: str, number: int, counts: Counter[int]) -> set[int] | None:
    numbers: set[int] = set()
    for term in re.split(_REFERENCE_JOIN, terms):
        digits = [value.lstrip("0") or "0" for value in re.findall(r"[0-9]+", term)]
        if any(len(value) > len(str(number)) for value in digits):
            return None
        first, last = int(digits[0]), int(digits[-1])
        if not 0 < first <= last < number or last - first + 1 > len(counts):
            return None
        for target in range(first, last + 1):
            if counts.get(target) != 1 or target in numbers:
                return None
            numbers.add(target)
    return numbers


def _associated_references(body: str, number: int, counts: Counter[int], start: int) -> list[int] | None:
    """Every mention must belong to a complete, unambiguous citation in this claim."""
    numbers: set[int] = set()
    parsed_end = start
    for mention in _REFERENCE_MENTION.finditer(body, start):
        if mention.start() < parsed_end:
            continue
        reference = _ASSOCIATED_REFERENCE.match(body, mention.start())
        targets = _reference_numbers(reference["terms"], number, counts) if reference else None
        if not targets or reference is None:
            return None
        numbers.update(targets)
        parsed_end = reference.end()
    return sorted(numbers) if numbers else None


def _reference_review_notice(entry: dict) -> str:
    if entry["kind"] == "dependent":
        return f"权利要求 {entry['number']} 的后文关联被引项待核，请人工核对原文"
    return f"权利要求 {entry['number']} 以独立对象起句，关联被引项及权项类型待核，请人工核对原文"


def _claim_body(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


def _claim_marks(text: str, issues: list[str]) -> list[tuple[int, int, int]]:
    # Each translation preserves code-point length, including both halves of CRLF.
    view = _CLAIM_SPACES.sub(" ", text.translate(_CLAIM_LAYOUT))
    marks: list[tuple[int, int, int]] = []
    step_number = 0
    citation_end = 0
    max_number_digits = len(str(len(view)))
    candidates = list(_CLAIM_MARK.finditer(view))
    for index, match in enumerate(candidates):
        if match.start() < citation_end:
            continue
        digits = (match[1] or match[2] or match[4]).lstrip("0")
        boundary = match.start()
        while boundary > 0 and view[boundary - 1] == " ":
            boundary -= 1
        line_start = boundary == 0 or view[boundary - 1] == "\n"
        before = boundary
        while before > 0 and view[before - 1] in " \n":
            before -= 1
        left = view[before - 1:before]
        sentence_start = left in _CLAIM_SENTENCE_END
        body_start = match.end()
        while body_start < len(view) and view[body_start] in " \n":
            body_start += 1
        plain = match[4] is not None
        if plain and marks and match.start() == marks[-1][2] and not line_start:
            # A spaced number at the start of this claim's subject is part of that subject.
            continue
        # Bound the look-ahead used to distinguish a heading from a number in prose.
        # Recognition here is provisional; _plan_claims checks the full original range.
        head_end = min(body_start + 512, len(view))
        claim_open = (
            _INDEPENDENT_OPEN.match(view, body_start, head_end)
            or _BARE_INDEPENDENT_OPEN.match(view, body_start, head_end)
            or (_DEPENDENT_OPEN.match(view, body_start, head_end) and _CLAIM_MENTION.search(view, body_start, head_end))
        )
        digit_initial = view[body_start:body_start + 1].isdecimal()
        decimal_form = match[3] == "." and body_start == match.end() and digit_initial
        next_number = bool(marks) and digits == str(marks[-1][0] + 1)
        end = candidates[index + 1].start() if index + 1 < len(candidates) else len(view)
        if marks and not sentence_start and (
            (decimal_form and _DECIMAL_TAIL.match(view, body_start, end))
            or (plain and _UNIT_TAIL.match(view, body_start, end))
        ):
            continue
        if marks and not claim_open and not decimal_form:
            starts_steps = left == ":" and digits == "1"
            continues_steps = step_number and digits == str(step_number + 1)
            if starts_steps or (continues_steps and not (sentence_start and digit_initial)):
                step_number = int(digits)
                continue
        if not line_start and not claim_open:
            after_sentence = sentence_start and (digit_initial or 0 < len(digits) <= max_number_digits)
            if not marks or not (after_sentence or digit_initial and next_number):
                continue
            issues.append(f"同行权利要求编号 {digits} 的起句不明确，请核对原文")
        # More digits than can identify any claim within the available text.
        if not digits or len(digits) > max_number_digits:
            issues.append("发现无法识别的权利要求编号，请回查原文")
            continue
        step_number = 0
        marks.append((int(digits), boundary, body_start))
        # Numerals in a complete dependent opening belong to its reference list,
        # even when the source wraps a parent number onto a line of its own.
        opening = _CLAIM_REFERENCE.match(view, body_start)
        tail = _CLAIM_REFERENCE_END.match(view, opening.end()) if opening else None
        if tail:
            citation_end = tail.end()
    return marks


def _plan_claims(text: str, issues: list[str]) -> list[dict]:
    marks = _claim_marks(text, issues)
    if not marks:
        issues.append("缺少可定位的权利要求，请核对原文")
        return []

    prefix = text[:marks[0][1]].strip().lstrip("\ufeff").strip()
    if prefix and _CLAIM_HEADER.fullmatch(prefix) is None:
        issues.append("首个编号前有未归属的权利要求文字，请核对原文")
    counts = Counter(number for number, _, _ in marks)
    claims = []
    previous = 0
    for index, (number, marker_start, body_start) in enumerate(marks):
        end = marks[index + 1][1] if index + 1 < len(marks) else len(text)
        entry = {"number": number, "start": marker_start if index else 0, "end": end, "kind": "unknown"}
        claims.append(entry)
        body = _claim_body(text[body_start:end])
        if number > previous + 1:
            issues.append(f"权利要求编号在 {previous} 与 {number} 之间有缺口，请核对原文")
        elif number < previous:
            issues.append(f"权利要求 {number} 编号倒序，请核对原文")
        previous = max(previous, number)
        if counts[number] > 1:
            issues.append(f"权利要求 {number} 编号重复，请核对原文")
            continue
        reference_start = 0
        if _DEPENDENT_OPEN.match(body):
            opening = _CLAIM_REFERENCE.match(body)
            parents = _reference_numbers(opening["terms"], number, counts) if opening else None
            # Parse the longest citation before looking for a predicate or a feature clause.
            # A comma inside an unfinished list must not act as the end of the opening.
            tail = _CLAIM_REFERENCE_END.match(body, opening.end()) if opening else None
            if not parents or tail is None or not any(char.isalnum() for char in body[tail.end():]):
                issues.append(f"权利要求 {number} 的引用项或从属范围不明确，请人工核对")
                continue
            entry.update(kind="dependent", parents=sorted(parents))
            reference_start = tail.end()
        elif _INDEPENDENT_OPEN.match(body) or _BARE_INDEPENDENT_OPEN.match(body):
            entry["kind"] = "independent"
        else:
            issues.append(f"权利要求 {number} 的独立或从属类型不明确，请人工核对")
            continue
        if _REFERENCE_MENTION.search(body, reference_start):
            entry["reference_pending"] = True
            entry["references"] = _associated_references(body, number, counts, reference_start)
    return claims


def _plan_sections(text: str, issues: list[str]) -> list[dict]:
    if not text.strip().strip("\ufeff").strip():
        issues.append("缺少可定位的说明书，请核对原文")
        return []
    headings = list(_DESCRIPTION_HEADING.finditer(text))
    starts = [0]
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        if heading.start() and text[heading.end():end].strip(" :：\r\n\t\u3000"):
            starts.append(heading.start())
    starts.append(len(text))
    # Keep a cover title or leading blank lines together with the first substantive chapter.
    prefix = _DESCRIPTION_HEADING.sub("", text[:starts[1]]).strip(" \ufeff\r\n\t\u3000:：")
    if len(starts) > 2 and (not prefix or prefix in {"说明书", "说明书正文", "发明说明书"}):
        del starts[1]
    sections = []
    for index, end in enumerate(starts[1:]):
        start = starts[index]
        for match in _SENTENCE_END.finditer(text, start, end):
            boundary = match.end()
            if boundary - start >= _SECTION_GROUP_SIZE and end - boundary >= _SECTION_GROUP_SIZE // 2:
                sections.append({"id": f"S{len(sections) + 1}", "start": start, "end": boundary})
                start = boundary
        sections.append({"id": f"S{len(sections) + 1}", "start": start, "end": end})
    return sections


def _derive_reading_plan(record: object) -> dict:
    issues: list[str] = []
    plan = {"claims": [], "sections": [], "issues": issues}
    if not isinstance(record, dict):
        issues.append("原件记录必须是 JSON 对象")
        return plan
    if record.get("kind", "technical") != "technical":
        issues.append("本篇未确认为技术文献，请核对材料分类")
        return plan

    for field, label in (("claims", "权利要求"), ("description", "说明书")):
        source = record.get(field)
        if not isinstance(source, str):
            issues.append(f"{label}原文必须是字符串")
        elif _TRUNCATION.search(source):
            issues.append(f"{label}末尾有截断迹象，请核对原件")
    claims, description = record.get("claims"), record.get("description")
    if isinstance(claims, str):
        plan["claims"] = _plan_claims(claims, issues)
    if isinstance(description, str):
        plan["sections"] = _plan_sections(description, issues)
    return plan


def reading_plan(record: object) -> dict:
    """Return source ranges and review notices, with associated reference answers kept internal."""
    plan = _derive_reading_plan(record)
    for entry in plan["claims"]:
        if entry.get("reference_pending"):
            entry["reference_verifiable"] = entry.pop("references") is not None
            plan["issues"].append(_reference_review_notice(entry))
    return plan


def review_reasons(record: dict) -> list[str]:
    """Derive mandatory review reasons from the original, before any draft exists."""
    plan = _derive_reading_plan(record)
    return list(dict.fromkeys([
        *record["warnings"], *plan["issues"],
        *(_reference_review_notice(entry) for entry in plan["claims"]
          if entry.get("reference_pending") and entry["references"] is None),
    ]))


def batch_review_plan(entries, originals, policy, additions, *, complete, host_snapshot_valid=True):
    base = {task_id: review_reasons(record) for task_id, record in originals.items()}
    mode = policy["mode"]
    sampled = set()
    if mode == "standard" and complete:
        pool = [task_id for task_id, reasons in base.items() if not reasons]
        pool.sort(key=lambda task_id: (fingerprint([policy["seed"], task_id]), task_id))
        sampled.update(pool[:(len(pool) + 9) // 10])
    complete = complete and host_snapshot_valid
    registered = {row["task_id"]: row["reason"] for row in policy["required"]}
    added = {row["task_id"]: row["reason"] for row in additions}
    tasks = {}
    for entry in entries:
        task_id = entry["task_id"]
        if entry["kind"] != "technical":
            continue
        reasons = base.get(task_id, [])
        mandatory = bool(reasons) or mode == "strict"
        selected = mandatory or task_id in sampled or task_id in registered or task_id in added
        tasks[task_id] = {
            "publication": entry["publication"], "mandatory": mandatory, "sampled": task_id in sampled,
            "registered": registered.get(task_id), "added": added.get(task_id),
            "selected": selected if complete or selected else None,
            "reasons": [*(["严格模式逐件复核"] if mode == "strict" else []), *reasons,
                        *(["标准模式固定样本"] if task_id in sampled else []),
                        *([registered[task_id]] if task_id in registered else []),
                        *([added[task_id]] if task_id in added else []),
                        *(["本件原文暂无必审信号"] if complete and not selected else [])],
        }
    return {"mode": mode, "version": policy["version"], "revision": len(additions), "complete": complete,
            "planned_count": sum(row["selected"] is True for row in tasks.values()) if complete else None,
            "tasks": tasks}


def _valid_batch_draft(record: object, draft: object, issues: list[str]) -> bool:
    if not isinstance(record, dict):
        return False
    if (not all(isinstance(record.get(key), str) and record[key].strip()
                for key in ("task_id", "run_id", "record_sha256"))
            or type(record.get("generation")) is not int or record["generation"] < 1):
        issues.append("原件记录的任务、运行、代次或指纹不合法")
        return False
    try:
        actual = fingerprint({key: value for key, value in record.items() if key != "record_sha256"})
    except (TypeError, ValueError, OverflowError, RecursionError):
        issues.append("原件记录不能计算指纹")
        return False
    if actual != record["record_sha256"]:
        issues.append("原件记录与其指纹不符")
        return False
    if draft is None:
        return False
    if not isinstance(draft, dict) or set(draft) != {*_BATCH_IDENTITY, "claims", "sections"}:
        issues.append("草稿必须包含任务绑定和两类条目，不接受自行声明的完成或核验状态")
        return False
    if any(type(draft[key]) is not type(record[key]) or draft[key] != record[key] for key in _BATCH_IDENTITY):
        issues.append("草稿的任务、运行、代次或原件指纹不符")
        return False
    return True


def _draft_entries(value: object, key: str, expected: set, label: str, issues: list[str]) -> dict:
    if not isinstance(value, list):
        issues.append(f"{label}草稿条目必须是数组")
        return {}
    key_type = int if key == "number" else str
    candidates: dict = defaultdict(list)
    for index, row in enumerate(value, start=1):
        if not isinstance(row, dict) or type(row.get(key)) is not key_type or row[key] not in expected:
            issues.append(f"{label}草稿第 {index} 条编号无效或越界")
        else:
            candidates[row[key]].append(row)
    entries = {}
    for identity, matches in candidates.items():
        if len(matches) > 1:
            issues.append(f"{label} {identity} 草稿条目重复")
        else:
            entries[identity] = matches[0]
    return entries


def _normalized_finding(value: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKC", value).casefold() if char.isalnum())


def _reading_terms(value: str) -> set[str]:
    """Use adjacent Han characters and words as traceable vocabulary, without inferring meaning."""
    text = _GENERIC_READING_TERMS.sub(" ", unicodedata.normalize("NFKC", value).casefold())
    terms = set()
    for word in _READING_WORD.findall(text):
        if "\u3400" <= word[0] <= "\u9fff":
            terms.update(word[index:index + 2] for index in range(len(word) - 1))
        elif len(word) >= 2 and word not in _GENERIC_ENGLISH_WORDS and any(char.isalpha() for char in word):
            terms.add(word)
    return terms


def _validated_entry(row: dict, entry: dict, source: str, publications: set[str]) -> tuple[tuple[str, ...], str]:
    """Check one entry's schema, local evidence and basic substance, without judging technical truth."""
    claim = "number" in entry
    kind = entry["kind"] if claim else "section"
    if claim and row.get("kind") != kind:
        return (), "独立或从属类型与原文不符"
    fields = _CLAIM_DRAFT_FIELDS[kind] if claim else ("finding",)
    keys = {*fields, "quote"}
    keys.update(("number", "kind") if claim else ("id",))
    reference_fields = []
    if kind == "dependent":
        reference_fields.append("parents")
    if entry.get("reference_pending"):
        if entry["references"] is None:
            return (), "原文关联引用无法唯一核实"
        reference_fields.append("references")
    keys.update(reference_fields)
    if set(row) != keys:
        return (), "字段缺失或包含不允许的字段"
    for reference_field in reference_fields:
        submitted = row[reference_field]
        if (not isinstance(submitted, list) or any(type(number) is not int for number in submitted)
                or sorted(submitted) != entry[reference_field]):
            return (), "被引权利要求编号与原文不符"
    quote = row["quote"]
    evidence = _normalized_finding(quote) if isinstance(quote, str) else ""
    if (not isinstance(quote, str) or len(evidence) < 4 or not any(char.isalpha() for char in evidence)
            or _CLAIM_HEADER.fullmatch(quote.strip().rstrip(":："))
            or _DESCRIPTION_HEADING.fullmatch(quote.strip().rstrip(":："))):
        return (), "引文必须是有内容的原文片段"
    local_start, local_end = entry["start"], entry["end"]
    first = source.find(quote, local_start, local_end)
    if first < 0 or source.find(quote, first + 1, local_end) >= 0:
        return (), "引文须在本条区间内连续且唯一出现"
    findings = []
    content_terms = []
    for field in fields:
        value = row[field]
        normalized = _QUOTE_INTRO.sub("", _normalized_finding(value)) if isinstance(value, str) else ""
        if (len(normalized) < (1 if field == "subject" else 3)
                or not any(char.isalpha() for char in normalized)
                or _VAGUE_FINDING.fullmatch(normalized)):
            return (), f"{field} 需要填写实质内容"
        prose = unicodedata.normalize("NFKC", value)
        if any(_normalized_finding(match[0]) not in publications for match in _PUBLICATION_MENTION.finditer(prose)):
            return (), f"{field} 引用了与本篇不符的公开号"
        findings.append(normalized)
        content_terms.append(_reading_terms(_PUBLICATION_MENTION.sub(" ", prose)))
    if len(findings) != len(set(findings)) or evidence in findings or "".join(findings) == evidence:
        return (), "需填写各字段的实质理解，不能单靠重复文字或引文"
    evidence_terms = _reading_terms(quote)
    feature_terms = content_terms[1:] if kind == "independent" else content_terms
    if not any(evidence_terms & terms for terms in feature_terms):
        return (), "归纳须保留与引文呼应的具体术语"
    if kind == "independent":
        source_terms = _reading_terms(source[local_start:local_end])
        if any(not source_terms & terms for terms in content_terms):
            return (), "主体、必要特征和关系都须对应本项原文的具体术语"
    return tuple(findings), ""


def check_reading(record: object, draft: object = None) -> dict:
    """Recompute text coverage from bound source ranges. No draft attests figures or independent review."""
    plan = _derive_reading_plan(record)
    issues = plan["issues"].copy()
    missing_claims: list[int] = []
    missing_sections: list[str] = []
    next_entry = None
    usable = _valid_batch_draft(record, draft, issues)
    publication = record.get("publication") if isinstance(record, dict) else None
    publication_key = _normalized_finding(publication) if isinstance(publication, str) else ""
    publications = {publication_key, _PUBLICATION_KIND_SUFFIX.sub("", publication_key)}
    seen: set[tuple[str, ...]] = set()
    for field, source_field, key, entry_kind, label, missing in (
        ("claims", "claims", "number", "claim", "权利要求", missing_claims),
        ("sections", "description", "id", "section", "说明书", missing_sections),
    ):
        planned = plan[field]
        entries = {}
        if usable and isinstance(draft, dict):
            entries = _draft_entries(draft[field], key, {item[key] for item in planned}, label, issues)
        source = record.get(source_field, "") if isinstance(record, dict) else ""
        for entry in planned:
            identity = entry[key]
            if identity in entries and entry.get("kind") != "unknown":
                signature, error = _validated_entry(entries[identity], entry, source, publications)
                if not error and signature in seen:
                    error = "归纳与前面条目重复，请按本条实际内容归纳"
                if not error:
                    seen.add(signature)
                    continue
                issues.append(f"{label} {identity} {error}")
            if entry.get("reference_pending"):
                issues.append(_reference_review_notice(entry))
            if identity not in missing:
                missing.append(identity)
            if next_entry is None:
                entry_position = {key: identity, "start": entry["start"], "end": entry["end"]}
                next_entry = {"kind": entry_kind, **entry_position}
    text_complete = bool(usable and not issues and not missing_claims and not missing_sections)
    return {"text_complete": text_complete, "issues": issues, "missing_claims": missing_claims,
            "missing_sections": missing_sections, "next_entry": next_entry, "figures": "pending"}
