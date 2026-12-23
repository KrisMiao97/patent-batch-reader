"""Versioned research records, dependency impact and immutable checkpoints."""
import errno
import hashlib
import json
import os
import re
import stat
import tempfile
import unicodedata
from collections import Counter, defaultdict, deque
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timezone
from html import escape, unescape
from itertools import combinations, pairwise
from pathlib import Path
from typing import NamedTuple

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
CARD_RULES_VERSION = 1
CARD_EVIDENCE_LEVELS = ("test_data", "simulation", "worked_example", "mechanism_stated", "bare_claim", "none_disclosed")
CARD_IDENTITY_RELATIONS = ("same_family_embedded_cn", "divisional_notice", "date_conflict", "unknown")
DISPOSITION_ROLES = ("self_check", "coordinator_backcheck", "independent_review")
DISPOSITION_OUTCOMES = ("resolved", "accepted_with_limit", "unresolved")
DEFECT_CODES = (
    "description_truncated", "claims_truncated", "empty_table_placeholder", "foreign_english_tail",
    "identity_conflict", "claim_parse_issue", "claim_reference_pending", "claim_duplicate_number",
    "claim_unknown_kind", "empty_text",
)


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


def write_new(path: Path | str, raw: bytes, *, sync: bool = True,
              before_publish: Callable[[tuple[int, int]], None] | None = None) -> None:
    """Publish a complete new file; refuse overwrites, including racing writers."""
    path = ensure_outside_skill_dir(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".reader-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            if sync:
                os.fsync(stream.fileno())
            staged = os.fstat(stream.fileno()) if before_publish is not None else None
        ensure_outside_skill_dir(path)
        if before_publish is not None and staged is not None:
            before_publish((staged.st_dev, staged.st_ino))
        # Windows rename refuses an existing target; POSIX rename would replace it.
        if os.name == "nt":
            os.rename(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def sync_directory(path: Path) -> None:
    """Sync directory metadata where POSIX and the filesystem support it."""
    if os.name != "posix":
        return
    unsupported = {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        if exc.errno in unsupported:
            return
        raise
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in unsupported:
                raise
    finally:
        os.close(fd)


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


_CARD_HEADING_GROUPS = {
    "FIELD": ("field", r"技术领域|technical field|field of (?:the )?invention"),
    "BG": ("background", r"背景技术|现有技术|background(?: of (?:the )?invention)?"),
    "SUMMARY": ("summary", r"发明内容|实用新型内容|发明概要|summary(?: of (?:the )?invention)?"),
    "DRAWINGS": ("drawings", r"附图说明|brief description of (?:the )?drawings"),
    "IMPL": (
        "implementation",
        (r"具体实施方式|具体实施例|实施方式|实施例(?:[ \t]*[0-9０-９一二三四五六七八九十]+)?"
         r"|detailed description(?: of (?:the )?(?:preferred )?embodiments?)?|embodiment\s+[0-9]+"),
    ),
}
_CARD_HEADING = re.compile(
    r"(?:\A|(?<=[\r\n。！？；.!?]))[ \t\u3000]*(?:\[[0-9０-９]{1,8}\][ \t\u3000]*)?"
    r"(?:" + "|".join(f"(?P<{key}>{value[1]})" for key, value in _CARD_HEADING_GROUPS.items()) + r")"
    r"(?=[：:\s]|本(?:发明|实用新型|申请|实施例)|如图|现有|\Z)[ \t\u3000]*[：:]?",
    re.IGNORECASE,
)
_EMPTY_CARD_TEXT = re.compile(
    r"(?:(?:发明|实用新型|专利)?说明书(?:正文)?|(?:发明|专利)?名称|权利要求书?|"
    r"无|空|暂缺|空白|暂无|无内容|无数据|未提供|不适用|截断|缺失|占位(?:符)?|"
    r"n/?a|null|none|nil|todo|tbd|description|claims|placeholder|[-—.。/…/]+)",
    re.IGNORECASE,
)
_UNNUMBERED_CLAIM = re.compile(r"(?m)^[^\S\r\n]*(?=\S)")
_FINAL_CLAIM_STUB = re.compile(r"(?m)(?:^|(?<=[。！？]))[ \t]*(?:权利要求[ \t]*)?"
                               r"\(?[ \t]*[0-9]{1,12}[\s.、:()，,；;。！？!?…\[\]【】—-]*\Z")
_STUB_LOSS = re.compile(
    r"残缺|截断|不完整|悬空|缺文|"
    r"(?:缺少|缺失|未见|未提供|未给出?|没有|无)(?:该项|该权项|该权利要求|末项|末尾权项|权项|权利要求|实质|必要|的)*"
    r"(?:正文|文字|内容|限定)|仅(?:有|留|剩|存|保留)(?:该项|本项|权项|权利要求|原位|其)?(?:项号|编号|号码)",
)
_STUB_FIGURE_LIMIT = re.compile(
    r"(?:未(?:见|核(?:验|查|对)?|提供|取得)|缺少|无|没有)(?:相关|必要|该|本件|的)*(?:附图|图件|图像)|"
    r"(?:附图|图件|图像)(?:的?(?:显示|资料|内容))?(?:仍|尚)?(?:缺失|残缺|不完整|待核|未核(?:验|查|对)?|未提供)",
)
_STUB_DOUBT = re.compile(r"是否|能否|并非|未发生|没有残缺|无残缺|(?:正文|权利要求|权项)(?:齐全|全文完整|完整无缺)")
_STUB_DENIAL = re.compile(r"(?:并?未(?:曾|被)?|没有(?:被)?|无|并非(?:被)?|非|不存在)(?:截断|残缺|缺失|缺文|悬空|不完整)")


def _stub_scope_explained(value: object, entry: dict) -> bool:
    if not isinstance(value, str):
        return False
    number = re.escape(unicodedata.normalize("NFKC", entry["raw_number"]))
    subject = rf"权利要求|权项|项号|第\s*{number}\s*项|(?<!\d){number}\s*号权项"
    mention = re.compile(r"(?:权利要求|权项|项号)\s*第?\s*([0-9]{1,12})|第\s*([0-9]{1,12})\s*项")
    only_number = rf"仅(?:有|留|剩|存|保留)\s*(?:第\s*)?{number}(?!\d)"
    text = unicodedata.normalize("NFKC", value)
    if _STUB_DENIAL.search(re.sub(r"\s+", "", text)):
        return False
    for clause in re.split(r"[，,。；;！？!?\n]|但(?:是)?|另外|而且", text):
        clause = _STUB_FIGURE_LIMIT.sub("", clause)
        named = {int(match[1] or match[2]) for match in mention.finditer(clause)}
        if (not re.search(r"附图|图件|图像", clause) and not _STUB_DOUBT.search(clause) and re.search(subject, clause)
                and (not named or named == {entry["number"]}) and (_STUB_LOSS.search(clause) or re.search(only_number, clause))):
            return True
    return False


def _stub_defect(defect: dict, entry: dict) -> bool:
    start, end = defect.get("start"), defect.get("end")
    return (defect["code"] == "claims_truncated" and defect["field"] == "claims"
            and type(start) is int and type(end) is int
            and max(start, entry["span"][0]) < min(end, entry["span"][1]))


def _card_source(record: dict, field: str) -> str:
    value = record.get(field)
    return value.removeprefix("\ufeff") if isinstance(value, str) else ""


def _technical_prose(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).casefold()
    text = _GENERIC_READING_TERMS.sub(" ", _PUBLICATION_MENTION.sub(" ", text))
    return " ".join(
        word for word in _READING_WORD.findall(text)
        if word not in _GENERIC_ENGLISH_WORDS and any(char.isalpha() for char in word)
    )


def _is_substantive(value: object, title: str = "", *, minimum: int = 2) -> bool:
    if not isinstance(value, str):
        return False
    normalized = _normalized_finding(value)
    technical = _technical_prose(value)
    return (
        sum(char.isalpha() for char in technical) >= minimum
        and not _VAGUE_FINDING.fullmatch(normalized)
        and not _EMPTY_CARD_TEXT.fullmatch(normalized)
        and not _CARD_HEADING.fullmatch(value.strip(" ：:\r\n\t"))
        and normalized != _normalized_finding(title)
    )


def _section_content(text: str, start: int, end: int, title: str) -> list[tuple[int, int]]:
    """Keep source offsets while ignoring headings, cover titles and placeholder lines."""
    parts = []
    for match in re.finditer(r"[^\r\n]+", text[start:end]):
        line = match[0].strip()
        if not _is_substantive(line, title):
            continue
        left = start + match.start() + len(match[0]) - len(match[0].lstrip())
        parts.append((left, left + len(line)))
    return parts


def _card_sections(text: str, title: str) -> tuple[list[dict], list[int] | None]:
    headings = list(_CARD_HEADING.finditer(text))
    prefixes = {"PREAMBLE": "preamble", "BODY": "body"}
    categories = {key: value[0] for key, value in _CARD_HEADING_GROUPS.items()} | prefixes
    boundaries = [(match.start(), match.end(), match.lastgroup or "BODY") for match in headings]
    if not boundaries:
        boundaries.append((0, 0, "BODY"))
    elif boundaries[0][0] > 0:
        boundaries.insert(0, (0, 0, "PREAMBLE"))
    sections = []
    counts: Counter[str] = Counter()
    effective: list[list[tuple[int, int]]] = []
    for index, (start, content_start, label) in enumerate(boundaries):
        end = boundaries[index + 1][0] if index + 1 < len(boundaries) else len(text)
        parts = _section_content(text, content_start, end, title)
        effective.append(parts)
        counts[label] += 1
        sections.append({"id": f"S_{label}#{counts[label]}", "category": categories[label], "index": counts[label],
                         "start": start, "end": end, "substantial": bool(parts)})
    bodies = [(section["category"], parts) for section, parts in zip(sections, effective, strict=True) if parts]
    if not bodies:
        return sections, None
    implementations = [parts for kind, parts in bodies if kind == "implementation"]
    intervals = implementations[-1] if implementations else [span for _, parts in bodies for span in parts]
    length = sum(right - left for left, right in intervals)
    if length < 1200:
        tail = implementations[-1] if implementations else bodies[-1][1]
        return sections, [tail[0][0], tail[-1][1]]

    remaining = length * (50 if implementations else 60) // 100
    for left, right in intervals:
        if remaining < right - left:
            target = left + remaining
            # A long unpunctuated sentence cannot make the whole document count as its tail.
            backtrack = min(150, (length * (50 if implementations else 40) // 100) * 15 // 100)
            start = target
            # The final implementation must still reach its latter half.
            lower = target if implementations else max(left, target - backtrack)
            upper = min(right, target + backtrack) if implementations else target
            for boundary in (r"[。！？!?][”’」』）】)]*|(?<!\d)\.(?!\S)", r"[；;，,]"):
                splits = [match.end() for match in re.compile(boundary).finditer(text, lower, upper)
                          if match.end() < intervals[-1][1]]
                if splits:
                    start = splits[0] if implementations else splits[-1]
                    break
            return sections, [start, intervals[-1][1]]
        remaining -= right - left
    return sections, None


def _expanded_claim_numbers(terms: str, available: set[int], *, join_pattern: str = _REFERENCE_JOIN) -> list[int] | None:
    """Require actual membership, also for ranges crossing missing numbers."""
    targets: set[int] = set()
    for part in re.split(join_pattern, terms):
        tokens = [raw.lstrip("0") or "0" for raw in re.findall(r"[0-9]+", part)]
        if not tokens or len(tokens) > 2 or any(len(raw) > 12 for raw in tokens):
            return None
        first, last = int(tokens[0]), int(tokens[-1])
        if not 0 < first <= last or last - first + 1 > len(available):
            return None
        targets.update(range(first, last + 1))
    return sorted(targets) if targets and targets <= available else None


def _card_claim_ranges(text: str, title: str) -> tuple[list[tuple[int | None, int, int]], list[str]]:
    issues: list[str] = []
    numbered = _claim_marks(text, issues)
    intervals: list[tuple[int | None, int, int]] = list(numbered)
    line_candidates = []
    for match in _UNNUMBERED_CLAIM.finditer(text):
        start, body = match.span()
        line = _claim_body(re.split(r"[\r\n]", text[body:body + 512], maxsplit=1)[0])
        if ((_INDEPENDENT_OPEN.match(line) or _BARE_INDEPENDENT_OPEN.match(line)
             or _CLAIM_REFERENCE.match(line))
                and (start == 0 or text[:start].rstrip().endswith(tuple(_CLAIM_SENTENCE_END)))):
            line_candidates.append((None, start, body))
    number_starts = {start for _, start, _ in numbered}
    number_bodies = {body for _, _, body in numbered}
    intervals.extend(mark for mark in line_candidates if mark[1] not in number_starts and mark[2] not in number_bodies)
    if stub := _FINAL_CLAIM_STUB.search(text.translate(_CLAIM_LAYOUT)):
        start = stub.start()
        number = re.search(r"[0-9]+", stub[0])
        if number is not None and not any(left <= start < body for _, left, body in numbered):
            intervals.append((int(number[0]), start, len(text)))
    intervals.sort(key=lambda item: item[1])
    prefix_end = intervals[0][1] if intervals else len(text)
    prefix = _CLAIM_HEADER.sub("", text[:prefix_end].strip(), count=1)
    if _is_substantive(prefix, title):
        intervals.insert(0, (None, 0, 0))
    return intervals, issues


def _card_defect(defects: list[dict], code: str, field: str, span: list[int], detail: str) -> None:
    defects.append({
        "id": f"CD{len(defects) + 1:02d}", "rules_version": CARD_RULES_VERSION, "code": code,
        "kind": "confirmed_missing" if code == "empty_text" else "suspect", "severity": "high",
        "field": field, "start": span[0], "end": span[1], "detail": detail,
    })


def _card_claim_entries(text: str, title: str, defects: list[dict], source_defects: list[dict]) -> list[dict]:
    marks, parse_issues = _card_claim_ranges(text, title)
    counts = Counter(number for number, _, _ in marks if number is not None)
    available = set(counts)
    unique_indices = {number: index for index, (number, _, _) in enumerate(marks)
                      if number is not None and counts.get(number, 0) == 1}
    claims: list[dict] = []
    primary_refs = {}
    previous_number = 0
    for index, (number, start, body_start) in enumerate(marks):
        end = marks[index + 1][1] if index + 1 < len(marks) else len(text)
        span = [start, end]
        raw = re.search(r"[0-9０-９]+", text[start:body_start])
        entry = {
            "entry_index": index, "raw_number": raw[0] if raw else "", "number": number, "span": span,
            "kind": "unknown", "parents": [], "references": [], "reference_pending": False,
            "pending_reason": None,
        }
        claims.append(entry)
        if number is None or number > previous_number + 1 or number < previous_number:
            _card_defect(defects, "claim_parse_issue", "claims", span, "编号缺失、跳号或倒序，请核对本项原文")
        if number is not None:
            previous_number = max(previous_number, number)
        if number is not None and counts.get(number, 0) > 1:
            _card_defect(defects, "claim_duplicate_number", "claims", span, "同一编号出现多次，本项按出现位置区分")
        body = _claim_body(text[body_start:end])
        opening = _CLAIM_REFERENCE.match(body)
        tail = _CLAIM_REFERENCE_END.match(body, opening.end()) if opening else None
        if opening and tail:
            primary_refs[index] = _expanded_claim_numbers(opening["terms"], available)
        elif _DEPENDENT_OPEN.match(body):
            primary_refs[index] = None
        if index in primary_refs:
            parents = primary_refs[index]
            if parents and all(unique_indices.get(parent, index) < index for parent in parents):
                entry.update(kind="dependent", parents=parents)
        elif _INDEPENDENT_OPEN.match(body) or _BARE_INDEPENDENT_OPEN.match(body):
            entry["kind"] = "independent"
        rest = body[tail.end():] if tail else body
        if _REFERENCE_MENTION.search(rest) or (index in primary_refs and entry["kind"] == "unknown"):
            references = _associated_references(rest, number, counts, 0) if number is not None else None
            if index in primary_refs and entry["kind"] == "unknown":
                references = primary_refs[index]
            entry.update(references=references, reference_pending=True,
                         pending_reason="从属或后文关联引用需要回查原文")
    # A backward link can still be part of a cycle if another entry points forward.
    for entry in claims:
        index = entry["entry_index"]
        pending = deque(primary_refs.get(index) or ())
        visited: set[int] = set()
        while pending:
            parent_index = unique_indices.get(pending.popleft())
            if parent_index == index:
                entry.update(kind="unknown", parents=[], references=primary_refs[index],
                             reference_pending=True, pending_reason="权项存在循环引用")
                break
            if parent_index is not None and parent_index not in visited:
                visited.add(parent_index)
                pending.extend(primary_refs.get(parent_index) or ())
        left, right = entry["span"]
        fragment = text[left:right].translate(_CLAIM_LAYOUT).strip()
        if (entry["kind"] == "unknown" and index == len(claims) - 1
                and _FINAL_CLAIM_STUB.fullmatch(fragment)):
            entry["empty_stub"] = True
            if not any(_stub_defect(defect, entry) for defect in source_defects):
                _card_defect(defects, "claims_truncated", "claims", entry["span"], "末尾仅存权项编号，原件缺该项正文")
        elif entry["kind"] == "unknown":
            _card_defect(defects, "claim_unknown_kind", "claims", entry["span"], "不能确定本项的独立或从属类型")
        if entry["reference_pending"]:
            _card_defect(defects, "claim_reference_pending", "claims", entry["span"], entry["pending_reason"])
    for issue in parse_issues:
        _card_defect(defects, "claim_parse_issue", "claims", [0, len(text)], issue)
    if not any(
        _section_content(text, body, entry["span"][1], title)
        for entry, (_, _, body) in zip(claims, marks, strict=True)
    ):
        _card_defect(defects, "empty_text", "claims", [0, len(text)], "权利要求无可读正文")
    return claims


def card_reading_plan(record: dict) -> dict:
    """Derive all card ranges from the stored source without changing slice plans."""
    title = record.get("title", "")
    title = title if isinstance(title, str) else ""
    defects: list[dict] = []
    source_defects = deepcopy(record.get("source_defects", []))
    claims = _card_claim_entries(_card_source(record, "claims"), title, defects, source_defects)
    description = _card_source(record, "description")
    sections, tail = _card_sections(description, title)
    if tail is None:
        _card_defect(defects, "empty_text", "description", [0, len(description)], "说明书无可读正文")
    return {
        "rules_version": CARD_RULES_VERSION, "claims": claims, "claim_count": len(claims),
        "independent_indices": [entry["entry_index"] for entry in claims if entry["kind"] == "independent"],
        "dependent_indices": [entry["entry_index"] for entry in claims if entry["kind"] == "dependent"],
        "unknown_indices": [entry["entry_index"] for entry in claims if entry["kind"] == "unknown"],
        "sections": sections, "tail_span": tail, "claim_defects": defects, "source_defects": source_defects,
        "all_defects": source_defects + defects, "identity_facts": deepcopy(record.get("identity_facts", [])),
    }


_CARD_PROSE_FIELDS = ("problem", "core_route", "mechanism", "conditions_and_params")
_CARD_KEYS = {
    "format", "card_rules_version", *_BATCH_IDENTITY, *_CARD_PROSE_FIELDS, "section_notes", "claim_notes",
    "facts", "embodiments_and_tail", "claimed_effects", "identity_notes", "anomaly_responses", "conclusion_scope",
}
_FACT_ID = re.compile(r"F(?:0[1-9]|[1-9][0-9]+)", re.ASCII)
_READER_DEFECT_ID = re.compile(r"R(?:0[1-9]|[1-9][0-9]+)", re.ASCII)
_HEX_SHA256 = re.compile(r"[0-9a-f]{64}")
_QUOTE_FIELDS = {"quote", "quote_span"}
_QUOTE_SUMMARY = {"summary", *_QUOTE_FIELDS}
_TAIL_NOTE = re.compile(r"无(?:新增|另外|额外)(?:的)?(?:发现|内容|方案|参数)|未(?:见|发现)(?:新|其他|新增)")


def _text_value(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _card_bindings_ok(record: dict, draft: dict) -> bool:
    if (not all(_text_value(record.get(key)) for key in ("task_id", "run_id", "record_sha256"))
            or type(record.get("generation")) is not int or record["generation"] < 1
            or not _HEX_SHA256.fullmatch(record["record_sha256"])
            or record.get("kind", "technical") != "technical"):
        return False
    try:
        expected = fingerprint({key: value for key, value in record.items() if key != "record_sha256"})
    except (TypeError, ValueError, OverflowError, RecursionError):
        return False
    return expected == record["record_sha256"] and all(
        type(draft.get(key)) is type(record[key]) and draft[key] == record[key] for key in _BATCH_IDENTITY
    )


def _card_rows(value: object, label: str, issues: list[str], *, required: bool = False) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value) or (required and not value):
        issues.append(f"{label} 必须是{'非空' if required else ''}对象数组")
        return []
    return value


def _has_keys(value: object, keys: set[str], optional: set[str] | None = None) -> bool:
    return isinstance(value, dict) and keys <= value.keys() <= keys | (optional or set())


def _quote_in(source: str, bounds: list[int] | None, quote: object, span: object, title: str) -> bool:
    return _is_substantive(quote, title) and _exact_quote_span(source, bounds, quote, span)


def _exact_quote_span(source: str, bounds: list[int] | None, quote: object, span: object) -> bool:
    if (bounds is None or not isinstance(span, list) or len(span) != 2
            or any(type(offset) is not int for offset in span)):
        return False
    left, right = span
    return bounds[0] <= left < right <= min(len(source), bounds[1]) and source[left:right] == quote


def _claim_location(loc: str, claims: list[dict]) -> list[dict]:
    index = re.fullmatch(r"C#([0-9]{1,12})", loc, re.IGNORECASE)
    if index:
        ordinal = int(index[1])
        return [claims[ordinal]] if ordinal < len(claims) else []
    number = re.fullmatch(r"权(?:利要求)?\s*第?\s*([0-9]{1,12})\s*项?", loc)
    return [entry for entry in claims if number and entry["number"] == int(number[1])]


def _fact_intervals(plan: dict, loc: str) -> tuple[str, list[list[int]]]:
    sections = [
        [section["start"], section["end"]] for section in plan["sections"]
        if section["substantial"] and section["id"] == loc
    ]
    if sections:
        return "description", sections
    return "claims", [entry["span"] for entry in _claim_location(loc, plan["claims"])]


def _valid_card_claim(note: dict, entry: dict, source: str, title: str) -> bool:
    kind = entry["kind"]
    fields = {"independent": ("subject", "features", "relation"), "dependent": ("addition",), "unknown": ("note",)}
    required = {"entry_index", "kind", *_QUOTE_FIELDS, *fields[kind]}
    if kind == "dependent":
        required.update(("parents", "is_key"))
    if not _has_keys(note, required, {"references"} if kind == "independent" else None) or note["kind"] != kind:
        return False
    if entry.get("empty_stub") is True:
        quote = note["quote"]
        fragment = quote.translate(_CLAIM_LAYOUT).strip() if isinstance(quote, str) else ""
        number = re.search(r"[0-9]+", fragment) if _FINAL_CLAIM_STUB.fullmatch(fragment) else None
        return (number is not None and int(number[0]) == entry["number"]
                and _exact_quote_span(source, entry["span"], quote, note["quote_span"])
                and _stub_scope_explained(note["note"], entry))
    if not all(_is_substantive(note[key], title, minimum=1 if key == "subject" else 2) for key in fields[kind]):
        return False
    for key in ("parents", "references"):
        if key in note:
            numbers = note[key]
            if (not isinstance(numbers, list) or any(type(number) is not int for number in numbers)
                    or sorted(numbers) != entry[key]):
                return False
    return ("is_key" not in note or type(note["is_key"]) is bool) and _quote_in(
        source, entry["span"], note["quote"], note["quote_span"], title,
    )


def _publication_keys(publication: object) -> set[str]:
    key = _normalized_finding(publication) if isinstance(publication, str) else ""
    return {key, _PUBLICATION_KIND_SUFFIX.sub("", key)}


def _publication_mentions(value: str) -> list[str]:
    return [match[0] for match in _PUBLICATION_MENTION.finditer(unicodedata.normalize("NFKC", value))]


def _card_has_foreign_publication(value: object, allowed: set[str], path: tuple = ()) -> bool:
    if isinstance(value, str):
        if len(path) == 3 and path[0] == "identity_notes" and path[2] in {"table_pub", "embedded_pub"}:
            return False  # These two values are checked against the matching identity fact below.
        return any(_normalized_finding(mention) not in allowed for mention in _publication_mentions(value))
    if isinstance(value, dict):
        return any(
            _card_has_foreign_publication(key, allowed) or _card_has_foreign_publication(item, allowed, (*path, key))
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_card_has_foreign_publication(item, allowed, (*path, index)) for index, item in enumerate(value))
    return False


_TEST_CONDITION = re.compile(
    r"(?:工况|条件|负载|载荷|环境|转速|流量|压差|恒温|恒压|在.{1,35}(?:下|时)|"
    r"under\s+|at\s+\d|load(?:ed)?|temperature|pressure)", re.IGNORECASE,
)
_TEST_OBSERVED = re.compile(r"实测|测得|测量|记录到|观察到|试验结果|测试结果|measured|observed|recorded", re.IGNORECASE)
_TEST_NEGATIVE = re.compile(
    r"(?:未\s*(?:(?:做|作|开展|进行|实施|完成|取得|得到|观察到|测得|检测到|测量|验证|达到)"
    r"|实测|测试|试验|实验|检测)|无(?:实测|测试|试验|测量|数据)|没有(?:进行|实测|测试|试验|数据)|"
    r"no\s+(?:test|measurement|data)|not\s+(?:been\s+)?(?:tested|measured|observed))", re.IGNORECASE,
)
_TEST_TARGET = re.compile(
    r"目标值|仅为目标|设定值|设计目标|设计值|预期|拟定|额定值|(?:目标|设计|设定)为|"
    r"设(?:定|为)\s*[+-]?[0-9]|(?:target|expected|set)\s+value", re.IGNORECASE,
)
_TEST_ACTION = re.compile(r"实测|试验结果|测试结果|实验结果|测量值|measured|(?:test|trial)\s+result", re.IGNORECASE)
_TEST_MODALITY = re.compile(
    r"未能|尚未|尚待|无法\s*(?:实测|测试|试验|验证)|是否|能否|可否|待验证|待确认|"
    r"应\s*(?:不\s*)?(?:低于|高于|达到|小于|大于|满足|当|为)",
)
_VERIFY_EVIDENCE_CLAIM = "verify_evidence_claim"
_VERIFY_EMPTY_CLAIM_STUB = "verify_empty_claim_stub"
_SELECTED_REVIEW_ITEM = "selected_review_item"
_EXTERNAL_REVIEW = {
    _VERIFY_EVIDENCE_CLAIM: ("实测或仿真证据", "宣称含实测或仿真数据，须经主控回查或独立复核处置确认"),
    _VERIFY_EMPTY_CLAIM_STUB: ("残缺权项", "含末尾残缺权项号，须经主控回查或独立复核处置确认受限范围"),
    _SELECTED_REVIEW_ITEM: ("入选抽审", "入选批次抽审或原件风险必审队列，须经主控回查或独立复核处置销项"),
}
_TEST_BOUNDARY = re.compile(r"[。！？；;\r\n]")
_TEST_NUMBER = re.compile(rf"(?<![\d.])[+-]?\d+(?:\.\d+)?\s*(?:{_CLAIM_UNIT}|毫秒|rpm|dB|N·m|N|W|J|kW)(?![a-z])",
                          re.IGNORECASE)
_TEST_METRIC = re.compile(
    r"响应|振动|误差|位移|温度|压力|压降|泄漏|流量|效率|能耗|电流|电压|功率|速度|转速|扭矩|力|厚度|距离|"
    r"延迟|用时|精度|强度|噪声|磨损|行程|开度|频率"
    r"|response|vibration|error|displacement|leakage|efficiency|noise|flow|pressure|speed|current",
    re.IGNORECASE,
)
_EFFECT_METHOD = re.compile(r"仿真|有限元|模拟|建模|求解|算例|计算|公式|代入|推导|simulation|model|solver|equation|calculation",
                            re.IGNORECASE)
_EFFECT_INPUT = re.compile(r"输入|初始|边界|假设|设定|代入|给定|取值|参数|input|initial|boundary|assum", re.IGNORECASE)
_EFFECT_OUTPUT = re.compile(r"输出|结果|得到|算得|求得|预测|解得|output|result|yield|predict", re.IGNORECASE)
_EFFECT_REVIEWED = re.compile(r"已核|已读|所读|所核|核查范围|本件(?:原文|文字)|说明书|权利要求|reviewed|examined", re.IGNORECASE)
_EFFECT_ABSENT = re.compile(
    r"未(?:见|发现|披露|提供|公开|记载)|无(?:实测|披露|数据|试验|测试)|没有|not\s+(?:disclosed|found)|no\s+",
    re.IGNORECASE,
)


def _test_is_non_observational(text: str) -> bool:
    text = unicodedata.normalize("NFKC", text)
    compact = re.sub(r"\s+", "", text)
    return any(pattern.search(view) for pattern in (_TEST_NEGATIVE, _TEST_TARGET, _TEST_MODALITY)
               for view in (text, compact))


def _has_test_observation(quote: str) -> bool:
    quote = unicodedata.normalize("NFKC", quote)
    if _test_is_non_observational(quote):
        return False
    for sentence in _TEST_BOUNDARY.split(quote):
        condition = False
        for clause in re.split(r"[，,]", sentence):
            observed = _TEST_OBSERVED.search(clause)
            if observed and (condition or _TEST_CONDITION.search(clause) or _TEST_ACTION.search(clause)):
                result = clause[observed.end():]
                if _TEST_NUMBER.search(result) and _TEST_METRIC.search(clause):
                    return True
            condition = bool(_TEST_CONDITION.search(clause))
    return False


def _test_observation_context(source: str, span: list[int]) -> bool:
    left, right = span
    start = 0
    for boundary in _TEST_BOUNDARY.finditer(source, 0, left):
        start = boundary.end()
    boundary = _TEST_BOUNDARY.search(source, right)
    context = source[start:boundary.start() if boundary else len(source)]
    return not _test_is_non_observational(context)


def _card_effect_ok(row: dict, record: dict, title: str) -> bool:
    if not _has_keys(row, {"effect", "evidence_level", "evidence_quote", "evidence_span"}):
        return False
    effect, level, quote, span = (row[key] for key in ("effect", "evidence_level", "evidence_quote", "evidence_span"))
    if not _text_value(effect) or level not in CARD_EVIDENCE_LEVELS or not isinstance(quote, str):
        return False
    if level == "none_disclosed":
        return span is None and not quote.strip() and bool(_EFFECT_REVIEWED.search(effect) and _EFFECT_ABSENT.search(effect))
    matches = [source for field in ("description", "claims") if
               _quote_in(source := _card_source(record, field), [0, len(source)], quote, span, title)]
    if not matches:
        return False
    if level == "test_data":
        return _has_test_observation(quote) and all(_test_observation_context(source, span) for source in matches)
    if level in {"simulation", "worked_example"}:
        denied = re.search(r"(?:未(?:做|作|开展|进行|实施|完成)|无|没有)\s*(?:仿真|模拟|计算|算例)", quote)
        return bool(not denied and _EFFECT_METHOD.search(quote) and _EFFECT_INPUT.search(quote)
                    and _EFFECT_OUTPUT.search(quote))
    return True


def _card_identities_ok(rows: list[dict], plan: dict, record: dict) -> bool:
    facts = {fact["fact_id"]: fact for fact in plan["identity_facts"]}
    seen = set()
    keys = {"fact_id", "relation", "table_pub", "embedded_pub", "date_note"}
    family = record.get("biblio", {}).get("family", "")
    if record.get("biblio_meta", {}).get("family", {}).get("suspect_reason"):
        family = ""
    family_publications = set(map(_normalized_finding, _publication_mentions(family)))
    for row in rows:
        if not _has_keys(row, keys) or not all(isinstance(row[key], str) for key in keys - {"embedded_pub"}):
            return False
        identity = row["fact_id"]
        fact = facts.get(identity)
        if (fact is None or identity in seen or row["table_pub"] != fact["table_pub"]
                or row["embedded_pub"] != fact["embedded_publication"]):
            return False
        allowed = {"filing_date_mismatch": {"date_conflict"},
                   "divisional_notice": {"divisional_notice"}}.get(fact["conflict_type"], {"unknown"})
        embedded = _normalized_finding(fact["embedded_publication"] or "")
        if fact["conflict_type"] == "embedded_pub_mismatch" and embedded.startswith("cn") and embedded in family_publications:
            allowed.add("same_family_embedded_cn")
        if row["relation"] not in allowed:
            return False
        seen.add(identity)
    return True


def _card_anomaly_ids(rows: list[dict], plan: dict, issues: list[str]) -> set[str]:
    expected = {defect["id"]: defect for defect in plan["all_defects"]}
    stubs = [entry for entry in plan["claims"] if entry.get("empty_stub")]
    seen: set[str] = set()
    keys = {"defect_id", "code", "detail", "impact", "limited_scope"}
    for row in rows:
        if not _has_keys(row, keys) or not all(_text_value(row[key]) for key in keys):
            issues.append("anomaly_responses 有缺字段或内容为空")
            continue
        identity = row["defect_id"]
        defect = expected.get(identity)
        expected_code = defect["code"] if defect else ("reader_found" if _READER_DEFECT_ID.fullmatch(identity) else None)
        if (identity in seen or row["code"] != expected_code
                or not all(_is_substantive(row[key]) for key in ("detail", "impact", "limited_scope"))):
            issues.append(f"anomaly_responses [{identity}] 无效或重复")
            continue
        if defect and any(_stub_defect(defect, entry)
                          and not all(_stub_scope_explained(row[key], entry) for key in ("impact", "limited_scope"))
                          for entry in stubs):
            issues.append(f"anomaly_responses [{identity}] 须说明残缺权项对判断和适用范围的影响")
            continue
        seen.add(identity)
    return seen


def _card_risk_signals(draft: dict, quotations: list[tuple[str, str, str, list[int]]], record: dict) -> list[dict]:
    measures: Counter[str] = Counter()
    for prose, quote, field, span in quotations:
        prose_terms = _reading_terms(prose)
        quote_terms = _reading_terms(quote)
        if prose_terms and quote_terms and not prose_terms & quote_terms:
            measures["low_term_overlap"] += 1
        if len(_normalized_finding(prose)) >= 12 and _normalized_finding(prose) in _normalized_finding(quote):
            measures["verbatim_copy"] += 1
        if field == "description" and span[1] <= len(_card_source(record, field)) * 0.35:
            measures["early_quote_cluster"] += 1
    descriptions = {
        "low_term_overlap": "部分归纳与对应原文引文的具体术语缺少词面交集",
        "verbatim_copy": "部分归纳疑似直接复写引文",
        "early_quote_cluster": "说明书引文多集中于前段",
    }
    thresholds = {"low_term_overlap": 1, "verbatim_copy": 1, "early_quote_cluster": 3}
    task_id = draft["task_id"]
    return [
        {"risk_id": f"RS-{task_id}-{code}", "code": code, "task_id": task_id, "detail": detail}
        for code, detail in descriptions.items()
        if measures[code] >= thresholds[code]
        and (code != "early_quote_cluster" or measures[code] * 4 >= 3 * sum(
            field == "description" for _, _, field, _ in quotations
        ))
    ]


def _card_fact_retirements(draft: dict, previous: dict | None, facts: list[str],
                           plan: dict, sources: dict, issues: list[str]) -> None:
    rows = _card_rows(draft.get("retired_fact_ids", []), "retired_fact_ids", issues)
    keys = {"fact_id", "loc", "quote_span"}
    retired = {}
    for row in rows:
        identity, loc, span = row.get("fact_id"), row.get("loc"), row.get("quote_span")
        if (not _has_keys(row, keys) or not isinstance(identity, str) or not _FACT_ID.fullmatch(identity)
                or identity in retired or identity in facts or not isinstance(loc, str) or not loc.strip()
                or not isinstance(span, list) or len(span) != 2 or any(type(offset) is not int for offset in span)):
            issues.append("retired_fact_ids 无效、重复或复用了退役编号")
            continue
        field, intervals = _fact_intervals(plan, loc)
        if not any(left <= span[0] < span[1] <= min(right, len(sources[field])) for left, right in intervals):
            issues.append(f"retired_fact_ids [{identity}] 原证据位置无效")
            continue
        retired[identity] = row
    if previous is not None:
        previous_rows = previous.get("retired_fact_ids", [])
        if rows[:len(previous_rows)] != previous_rows:
            issues.append("retired_fact_ids 不得删改或重排既有退役记录")
        for fact in previous.get("facts", []):
            identity = fact["fact_id"]
            if identity not in facts and retired.get(identity) != {key: fact[key] for key in keys}:
                issues.append(f"facts [{identity}] 移除后须留原证据位置于 retired_fact_ids")


def _external_review_risk(task_id: str, code: str) -> dict:
    return {"risk_id": f"RS-{task_id}-{code}", "code": code, "task_id": task_id, "detail": _EXTERNAL_REVIEW[code][1]}


def check_card(record: dict, draft: object, *, plan: dict | None = None, previous_draft: dict | None = None) -> dict:
    """Derive text coverage and evidentiary limits from a bound, decoded card object."""
    plan = card_reading_plan(record) if plan is None else plan
    sections = {section["id"]: section for section in plan["sections"] if section["substantial"]}
    claims = plan["claims"]
    issues: list[str] = []
    uncovered_sections = list(sections)
    uncovered_claims = list(range(len(claims)))
    fact_ids: list[str] = []
    quotations: list[tuple[str, str, str, list[int]]] = []
    levels: set[str] = set()
    anomaly_ids: set[str] = set()
    previous_facts = {row["fact_id"]: row for row in (previous_draft or {}).get("facts", [])}
    if not _has_keys(draft, _CARD_KEYS, {"retired_fact_ids"}) or not isinstance(draft, dict):
        issues.append("精读卡须使用固定 18 个字段，可选 retired_fact_ids")
    elif (draft["format"] != "card" or type(draft["card_rules_version"]) is not int
          or draft["card_rules_version"] != CARD_RULES_VERSION or not _card_bindings_ok(record, draft)):
        issues.append("精读卡格式、规则版本或任务、运行、代次、原件指纹绑定无效")
    else:
        title = record.get("title", "")
        title = title if isinstance(title, str) else ""
        sources = {key: _card_source(record, key) for key in ("description", "claims")}
        free_fields = {key: value for key, value in draft.items() if key not in _BATCH_IDENTITY}
        if _card_has_foreign_publication(free_fields, _publication_keys(record.get("publication"))):
            issues.append("精读卡自由文本含本篇之外的公开号")
        for key in _CARD_PROSE_FIELDS:
            if not _text_value(draft[key]):
                issues.append(f"{key} 须填非空文字")

        section_ids = []
        for note in _card_rows(draft["section_notes"], "section_notes", issues):
            identity = note.get("section_id")
            section = sections.get(identity) if isinstance(identity, str) else None
            if (section and _has_keys(note, {"section_id", *_QUOTE_SUMMARY})
                    and _is_substantive(note["summary"], title)
                    and _quote_in(sources["description"], [section["start"], section["end"]],
                                  note["quote"], note["quote_span"], title)):
                section_ids.append(identity)
                quotations.append((note["summary"], note["quote"], "description", note["quote_span"]))
            else:
                issues.append("section_notes 含无效章节、归纳或引文偏移")
        if section_ids != list(sections):
            issues.append("section_notes 须逐一按原文顺序覆盖全部实质章节")
        uncovered_sections = [identity for identity in sections if section_ids.count(identity) != 1]

        claim_indices = []
        for note in _card_rows(draft["claim_notes"], "claim_notes", issues):
            index = note.get("entry_index")
            if (type(index) is int and 0 <= index < len(claims)
                    and _valid_card_claim(note, claims[index], sources["claims"], title)):
                claim_indices.append(index)
                summary = " ".join(note[key] for key in ("features", "relation", "addition", "note") if key in note)
                quotations.append((summary, note["quote"], "claims", note["quote_span"]))
            else:
                issues.append("claim_notes 含无效权项、结构或引文偏移")
        if claim_indices != list(range(len(claims))):
            issues.append("claim_notes 须逐一按出现顺序覆盖全部权项")
        uncovered_claims = [index for index in range(len(claims)) if claim_indices.count(index) != 1]

        for fact in _card_rows(draft["facts"], "facts", issues, required=True):
            keys = {"fact_id", "category", "statement", "loc"}
            identity = fact.get("fact_id")
            if (not _has_keys(fact, keys | _QUOTE_FIELDS)
                    or not all(_text_value(fact[key]) for key in keys)
                    or not isinstance(identity, str) or not _FACT_ID.fullmatch(identity)
                    or identity in fact_ids or not _is_substantive(fact["statement"], title)):
                issues.append("facts 含无效、未说明或重复的事实 ID")
                continue
            field, intervals = _fact_intervals(plan, fact["loc"])
            if not any(_quote_in(sources[field], span, fact["quote"], fact["quote_span"], title) for span in intervals):
                issues.append(f"facts [{identity}] 引文未命中指定原文位置")
                continue
            old = previous_facts.get(identity)
            if old is not None:
                start, end = fact["quote_span"]
                old_start, old_end = old["quote_span"]
                overlap = sources[field][max(start, old_start):min(end, old_end)]
                if old["loc"] != fact["loc"] or sum(char.isalnum() for char in overlap) < 2:
                    issues.append(f"facts [{identity}] 已换证据位置，请使用新的事实 ID")
                    continue
            fact_ids.append(identity)
            quotations.append((fact["statement"], fact["quote"], field, fact["quote_span"]))

        _card_fact_retirements(draft, previous_draft, fact_ids, plan, sources, issues)

        tail = draft["embodiments_and_tail"]
        if (isinstance(tail, dict) and _has_keys(tail, _QUOTE_SUMMARY)
                and (_is_substantive(tail["summary"], title)
                     or isinstance(tail["summary"], str) and _TAIL_NOTE.search(tail["summary"]))
                and _quote_in(sources["description"], plan["tail_span"], tail["quote"], tail["quote_span"], title)):
            quotations.append((tail["summary"], tail["quote"], "description", tail["quote_span"]))
        else:
            issues.append("embodiments_and_tail 须说明并引用实质尾段")

        for effect in _card_rows(draft["claimed_effects"], "claimed_effects", issues, required=True):
            if _card_effect_ok(effect, record, title):
                levels.add(effect["evidence_level"])
            else:
                issues.append("claimed_effects 的陈述、证据等级或原文引文无效")

        if not _card_identities_ok(_card_rows(draft["identity_notes"], "identity_notes", issues), plan, record):
            issues.append("identity_notes 未按程序身份事实的方向、值或关系登记")
        anomaly_ids = _card_anomaly_ids(_card_rows(draft["anomaly_responses"], "anomaly_responses", issues), plan, issues)
        conclusion = draft["conclusion_scope"]
        if (not isinstance(conclusion, dict) or not _has_keys(conclusion, {"confirmed", "limited_or_unconfirmed"})
                or not _is_substantive(conclusion["confirmed"], title)
                or not _text_value(conclusion["limited_or_unconfirmed"])):
            issues.append("conclusion_scope 须写明已证实内容及受限范围")
        elif any(entry.get("empty_stub") and not _stub_scope_explained(conclusion["limited_or_unconfirmed"], entry)
                 for entry in claims):
            issues.append("conclusion_scope 须保留末尾权项正文残缺的判断范围")

    needed_anomalies = list(dict.fromkeys(
        [defect["id"] for defect in plan["all_defects"]]
        + [row["defect_id"] for row in (previous_draft or {}).get("anomaly_responses", [])]
    ))
    missing_anomalies = [identity for identity in needed_anomalies if identity not in anomaly_ids]
    if missing_anomalies:
        issues.append("缺少异常逐条回应：" + "、".join(missing_anomalies))
    empty_source = any(defect["code"] == "empty_text" for defect in plan["all_defects"])
    if not sections or not claims or empty_source:
        issues.append("原件缺少有效文字，无法完成精读覆盖")
    issues = list(dict.fromkeys(issues))
    missing = [*uncovered_sections, *uncovered_claims, *missing_anomalies]
    next_entry = None
    if uncovered_sections:
        next_entry = {"kind": "section", **sections[uncovered_sections[0]]}
    elif uncovered_claims:
        next_entry = {**claims[uncovered_claims[0]], "kind": "claim"}
    elif missing_anomalies:
        next_entry = {"kind": "anomaly", "defect_id": missing_anomalies[0]}
    source_integrity = "no_detected_defect"
    if any(defect["kind"] == "confirmed_missing" for defect in plan["all_defects"]):
        source_integrity = "defective"
    elif plan["all_defects"] or plan["identity_facts"] or record.get("warnings"):
        source_integrity = "unknown"
    limited = ["figures_unreviewed"]
    if "test_data" not in levels:
        limited.append("no_test_data")
    if source_integrity != "no_detected_defect" or any(_READER_DEFECT_ID.fullmatch(x) for x in anomaly_ids):
        limited.append("source_limits")
    if not isinstance(draft, dict) or issues:
        limited.append("incomplete_card")
    risks = _card_risk_signals(draft, quotations, record) if isinstance(draft, dict) and quotations else []
    if levels & {"test_data", "simulation"}:
        risks.append(_external_review_risk(record["task_id"], _VERIFY_EVIDENCE_CLAIM))
    if any(entry.get("empty_stub") for entry in claims) and _text_value(record.get("task_id")):
        risks.append(_external_review_risk(record["task_id"], _VERIFY_EMPTY_CLAIM_STUB))
    return {
        "valid": not issues, "reading_coverage": "incomplete" if issues else "complete",
        "source_integrity": source_integrity, "conclusion_scope_status": "limited" if len(limited) > 1 else "full_text_only",
        "issues": issues, "missing": missing, "next_entry": next_entry, "risk_signals": risks,
        "limited_reasons": limited, "fact_ids": fact_ids, "claim_count": len(claims),
    }


def _clone_shingles(value: str, title: str) -> set[str]:
    text = _normalized_finding(_technical_prose(value))
    heading = _normalized_finding(_technical_prose(title))
    if len(heading) >= 4:
        text = text.replace(heading, "")
    if len(text) < 48:
        return set()
    windows = {text[index:index + 4] for index in range(len(text) - 3)}
    return windows if len(windows) >= 20 else set()


def _card_technical_text(card: dict) -> str:
    prose = [card.get(key, "") for key in _CARD_PROSE_FIELDS]
    for field, keys in (
        ("section_notes", ("summary",)), ("claim_notes", ("features", "addition", "relation")),
        ("facts", ("statement",)),
    ):
        for row in card.get(field, []):
            prose.extend(row.get(key, "") for key in keys)
    return " ".join(prose)


def _similarity(left: set[str], right: set[str]) -> float:
    return len(left & right) / len(left | right)


def cross_card_clone_risks(records_by_id: dict[str, dict], cards_by_id: dict[str, dict]) -> list[dict]:
    """Compare technical prose and source text independently on a stable task order."""
    candidates = {}
    for task_id in sorted(records_by_id.keys() & cards_by_id.keys()):
        record = records_by_id[task_id]
        title = record.get("title", "")
        card = _clone_shingles(_card_technical_text(cards_by_id[task_id]), title)
        source = _clone_shingles(_card_source(record, "claims") + " " + _card_source(record, "description"), title)
        if card and source:
            candidates[task_id] = card, source
    risks = []
    for first, second in combinations(candidates, 2):
        left_card, left_source = candidates[first]
        right_card, right_source = candidates[second]
        card_similarity = _similarity(left_card, right_card)
        if card_similarity < 0.86:
            continue
        source_similarity = _similarity(left_source, right_source)
        if source_similarity <= 0.30:
            risks.append({
                "risk_id": f"RS-clone-{first}-{second}", "code": "card_clone_suspect", "task_ids": [first, second],
                "card_similarity": round(card_similarity, 6), "source_similarity": round(source_similarity, 6),
                "detail": "不同原件的精读卡技术表述高度雷同，须分别回查",
            })
    return risks


_DISPOSITION_KEYS = {
    "task_id", "risk_id", "record_sha256", "draft_sha256", "reviewer_role", "checked_loc", "outcome", "limit_note",
}


def validate_dispositions(
    dispositions_data: object, *, tasks_by_id: dict[str, dict], records_by_id: dict[str, dict],
    drafts_by_id: dict[str, dict], expected_risks: list[dict],
) -> dict:
    """Verify each expected risk against the current task, record and stored draft."""
    issues: list[str] = []
    expected: set[tuple[str, str]] = set()
    needs_external_review: dict[tuple[str, str], str] = {}
    for risk in expected_risks:
        task_ids = risk.get("task_ids", [risk.get("task_id")])
        for task_id in task_ids:
            pair = (task_id, risk["risk_id"])
            expected.add(pair)
            code = risk.get("code")
            if code in _EXTERNAL_REVIEW:
                needs_external_review[pair] = _EXTERNAL_REVIEW[code][0]
    rows = _card_rows([] if dispositions_data is None else dispositions_data, "dispositions", issues)
    entries = defaultdict(list)
    for row in rows:
        if (set(row) != _DISPOSITION_KEYS or not all(isinstance(row[key], str) for key in _DISPOSITION_KEYS)
                or not _text_value(row["checked_loc"])
                or row["reviewer_role"] not in DISPOSITION_ROLES or row["outcome"] not in DISPOSITION_OUTCOMES
                or not _HEX_SHA256.fullmatch(row["record_sha256"]) or not _HEX_SHA256.fullmatch(row["draft_sha256"])
                or (row["outcome"] == "accepted_with_limit" and not _is_substantive(row["limit_note"]))):
            issues.append("dispositions 含无效字段、角色、处置状态或复查位置")
            continue
        entries[(row["task_id"], row["risk_id"])].append(row)
    expired = set()
    done = set()
    counts = dict.fromkeys(DISPOSITION_ROLES, 0)
    accepted = []
    for pair, matched in entries.items():
        task_id, risk_id = pair
        if len(matched) != 1:
            issues.append(f"处置重复 [{task_id}/{risk_id}]")
            continue
        if pair not in expected or task_id not in tasks_by_id:
            issues.append(f"处置未对应当前风险 [{task_id}/{risk_id}]")
            continue
        row = matched[0]
        if pair in needs_external_review and row["reviewer_role"] not in {"coordinator_backcheck", "independent_review"}:
            issues.append(f"{needs_external_review[pair]}须主控回查或独立复核 [{task_id}/{risk_id}]")
            continue
        record = records_by_id.get(task_id)
        draft = drafts_by_id.get(task_id)
        task = tasks_by_id[task_id]
        if (record is None or draft is None or row["record_sha256"] != record.get("record_sha256")
                or row["record_sha256"] != task.get("record_sha256", record.get("record_sha256"))
                or row["draft_sha256"] != task.get("draft_sha256", fingerprint(draft))):
            expired.add(pair)
            issues.append(f"处置已过期 [{task_id}/{risk_id}]")
            continue
        counts[row["reviewer_role"]] += 1
        accepted.append(row)
        if row["outcome"] != "unresolved":
            done.add(pair)
    unresolved = expected - done
    for task_id, risk_id in sorted(unresolved - expired):
        issues.append(f"处置缺失或未结 [{task_id}/{risk_id}]")
    return {
        "valid": not issues, "issues": issues, "unresolved_risk_ids": sorted({risk for _, risk in unresolved}),
        "expired_risk_ids": sorted({risk for _, risk in expired}), "role_counts": counts,
        "entries_sha256": fingerprint(sorted(accepted, key=lambda row: (row["task_id"], row["risk_id"]))),
    }


_APPENDIX_START = "<!-- patent-batch-appendix:start -->"
_APPENDIX_END = "<!-- patent-batch-appendix:end -->"
_APPENDIX_CELL_ESCAPES = {
    ord(char): f"&#{ord(char)};" for char in "\\|[]()*_`~!#\r\n\t"
}


def _appendix_cell(value: object) -> str:
    text = "—" if value is None or value == "" else str(value)
    return escape(text, quote=True).translate(_APPENDIX_CELL_ESCAPES)


def _appendix_row(values) -> str:
    return "| " + " | ".join(map(_appendix_cell, values)) + " |"


def _appendix_tables(snapshot: dict) -> list[tuple[str, tuple, list]]:
    technical = []
    identities = []
    for task in snapshot["technical_tasks"]:
        task_id = task["task_id"]
        plan, checked, draft = task.get("plan") or {}, task.get("card_check") or {}, task.get("draft") or {}
        defects = list(dict.fromkeys(
            [item["id"] for item in plan.get("all_defects", [])]
            + [item["defect_id"] for item in draft.get("anomaly_responses", [])]
        ))
        facts = checked.get("fact_ids", [])
        fact_range = facts[0] if len(facts) == 1 else (f"{facts[0]}–{facts[-1]}" if facts else "")
        levels = {item["evidence_level"] for item in draft.get("claimed_effects", [])}
        technical.append((task_id, (
            task["seq"], task["publication"], task["version"], task["title"], task["biblio"].get("filing_date"),
            checked.get("claim_count", plan.get("claim_count")), checked.get("reading_coverage"),
            checked.get("source_integrity"), "、".join(defects),
            "、".join(level for level in CARD_EVIDENCE_LEVELS if level in levels),
            fact_range, checked.get("conclusion_scope_status"),
        )))
        for fact in plan.get("identity_facts", []):
            identities.append((None, (
                fact["fact_id"], fact["table_pub"], task["version"], fact["embedded_publication"],
                fact["application_number"], fact["filing_date_table"], fact["filing_date_embedded"],
                fact["parent_application"], fact["parent_filing_date"], fact["conflict_type"], fact["detail"],
            )))
    designs = [
        (task["task_id"], (task["seq"], task["publication"], task["version"], task["title"],
                           task["biblio"].get("applicant"), task["biblio"].get("filing_date")))
        for task in snapshot["design_tasks"]
    ]
    sources = [
        (None, (Path(issue["path"]).name if _text_value(issue.get("path")) else None,
                issue.get("sheet"), issue.get("row"),
                "未映射组" if issue.get("row") == 0 else issue.get("code"),
                issue.get("detail")))
        for issue in snapshot["source_issues"]
    ]
    return [
        ("技术件逐件索引", ("序号", "公开号", "版次", "标题", "申请日", "权项数", "阅读覆盖", "原件完整性",
                           "异常 ID", "证据等级", "事实 ID 范围", "结论范围"), technical),
        ("HK/WO 有向身份与日期冲突对照",
         ("事实 ID", "表内公开号", "版次", "内嵌公开号", "申请号", "表内申请日", "内嵌申请日",
          "母案申请号", "母案申请日", "冲突类型", "事实说明"), identities),
        ("外观设计另列", ("序号", "公开号", "版次", "标题", "申请人", "申请日"), designs),
        ("源表错行与未映射组", ("源文件", "工作表", "行号", "问题类型", "说明"), sources),
    ]


def _render_appendix(tables: list[tuple[str, tuple, list]]) -> str:
    lines = [_APPENDIX_START, ""]
    for label, columns, rows in tables:
        lines.extend((f"### {label}", "", _appendix_row(columns), _appendix_row(["---"] * len(columns))))
        lines.extend(_appendix_row(values) for _, values in rows)
        lines.append("")
    lines.append(_APPENDIX_END)
    return "\n".join(lines) + "\n"


def render_batch_appendix(snapshot: dict) -> str:
    """Render the unique Markdown appendix from an ordered, verified snapshot."""
    return _render_appendix(_appendix_tables(snapshot))


_REPORT_NOTE_HEADING = re.compile(r"(?:#{1,6}[ \t]+)?(?:《核查范围附注》|核查范围附注)(?:[ \t]+#+)?[ \t]*")
_REPORT_FENCE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_REPORT_LINK_START = re.compile(r"(!?)\[([^\]\n]*)\]\(")
_REPORT_LINK_DEF = re.compile(r"^[ \t]*\[[^\]\n]+\]:[^\n]*(?:\n[ \t]+[^\n]+)*", re.MULTILINE)
_REPORT_REF_LINK = re.compile(r"(!?)\[([^\]\n]*)\]\[([^\]\n]*)\]")
_REPORT_RAW_HTML = re.compile(r"<(?:/?[A-Za-z][\w:-]*(?=[\s/>]|\Z)|[!?])")
_REPORT_CONTAINER = re.compile(r"^[ \t]*(?:>[ \t]?|(?:[-+*]|[0-9]{1,9}[.)])[ \t]+)")
_REPORT_QUOTE_PREFIX = re.compile(r"^ {0,3}>[ \t]?")
_REPORT_LIST_PREFIX = re.compile(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])([ \t]+)")
_REPORT_TABLE_PIPE = re.compile(r"(?<!\\)(?:\\\\)*\|")
_REPORT_TABLE_STOP = re.compile(r"^ {0,3}(?:#{1,6}(?:\s|$)|(?:-\s*){3,}$|(?:\*\s*){3,}$|(?:_\s*){3,}$)")
_REPORT_ENTITY = re.compile(r"&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")
_REPORT_HEADING = re.compile(r"^(?:#{1,6}(?:\s|$)|[-=_]{2,}$)")
_REPORT_QUOTE = re.compile(r"“([^”]*)”")
_REPORT_FACT = re.compile(r"(?<![A-Z0-9])F(?:0[1-9]|[1-9][0-9]+)(?![A-Z0-9])", re.IGNORECASE | re.ASCII)
_REPORT_SECTION = re.compile(r"\bS_(?:PREAMBLE|FIELD|BG|SUMMARY|DRAWINGS|IMPL|BODY)#[0-9]+", re.IGNORECASE)
_REPORT_CLAIM_JOIN = rf"(?:{_REFERENCE_JOIN}|与)"
_REPORT_CLAIM_TERMS = rf"(?P<terms>{_REFERENCE_TERM}(?:{_REPORT_CLAIM_JOIN}\s*{_REFERENCE_TERM})*)"
_REPORT_CLAIM = re.compile(
    rf"(?:权\s*利\s*要\s*求|权\s*项|权|\bclaims?\s+)\s*{_REPORT_CLAIM_TERMS}|(?P<ordinal>\bC#[0-9]{{1,12}})",
    re.IGNORECASE,
)
_REPORT_SHORTHAND = re.compile(r"[ \t]*[/\-—–][ \t]*(?P<suffix>[0-9]{1,16}(?:[A-Z][0-9]?)?)(?![A-Z0-9])",
                               re.IGNORECASE)
_REPORT_ALL = re.compile(
    r"(?:全(?:部|文|量)?\s*覆盖|覆盖(?:全部|所有)(?:技术|文献|专利|各)?|逐件(?:在|纳入|进入)正文|"
    r"(?:正文\s*[:=]|覆盖(?:率)?\s*(?:达(?:到)?|为|是|[:=])?)\s*100(?:\.0+)?\s*%|"
    r"100(?:\.0+)?\s*%\s*(?:的\s*)?覆盖|"
    r"all\s+(?:technical\s+)?(?:documents?|patents?)\s+(?:are\s+)?covered)", re.IGNORECASE,
)
_REPORT_EQUAL_COUNT = re.compile(r"(?<![0-9/])([0-9]{1,9})\s*/\s*([0-9]{1,9})(?![0-9/])")
_REPORT_FULL_NEGATION = re.compile(
    r"(?:未(?:曾|能)?(?:实现|达到|做到|完成)?|尚未|非|并非|不是|没有|不(?:算|能|是|构成|代表)|no|not)"
    r"\s*(?:(?:本报告|已|正文|全文|实现|达到|做到|完成|全覆盖|覆盖率?|为|是)\s*)*"
    r"(?:[:=]?\s*100(?:\.0+)?\s*%\s*)?(?:[:=(]\s*)?$", re.IGNORECASE,
)
_REPORT_IDENTITY_LABEL = re.compile(
    r"(?:(?P<table>表[内中]|表格|源表|原表)|(?P<embedded>(?:说明书(?:首部|首页|内)?的?)?内嵌|正文))"
    r"(?:标注的?|所列的?|的)?\s*(?:公开\s*(?:\(公告\))?\s*号|公告号|号)"
    r"[\s为是:=()\[\]【】]*",
)
_REPORT_IDENTITY_DIRECTION = re.compile(r"表[内中]|表格|源表|原表|内嵌|正文")
_REPORT_IDENTITY_COMBINED = re.compile(
    r"(?:表[内中]|表格|源表|原表)\s*(?:和|与|及|、)\s*(?:内嵌|正文)"
    r"|(?:内嵌|正文)\s*(?:和|与|及|、)\s*(?:表[内中]|表格|源表|原表)",
)
_REPORT_IDENTITY_REFERENCE = re.compile(r"(?:见|参见|参照)\s*附录(?:对照表)?\s*(ID\d+)", re.IGNORECASE)
_REPORT_MACHINE_HOST = re.compile(r"(?<![a-z0-9_])(?:formal_ready|host_verified)\s*[:=]\s*true(?![a-z0-9_])",
                                  re.IGNORECASE)
_REPORT_MACHINE_LOCAL = re.compile(r"(?<![a-z0-9_])formal_ready\s*[:=]\s*false(?![a-z0-9_])", re.IGNORECASE)
_REPORT_FALSE_HOST = re.compile(
    r"通过(?:了)?\s*宿主(?:正式)?(?:验收|核验)|宿主(?:正式)?(?:验收|核验)(?:已经|已)?通过|"
    r"(?:完成|通过|进行|执行|开展)(?:了)?\s*(?:宿主)?(?:正式)?(?:独立)?盲核|"
    r"(?:独立)?盲核(?:已经|已)?(?:完成|通过)|已经?(?:进行|完成)?(?:独立)?盲核|"
    r"(?:独立)?盲核\s*(?:[:=]|共|完成|实际|\s)*[1-9][0-9]*\s*(?:件|篇|次)?|"
    r"(?:host\s*verification\s*passed|independent\s*blind\s*review\s*completed)", re.IGNORECASE,
)
_REPORT_NEGATED = re.compile(
    r"(?:未曾|从未|未|没有|尚无|并无|不能|不曾|不代表|不等于|无|并非|非|不是)(?:能|有|获|获得|声称|声明|表示|"
    r"已经|已|经|满足|任何|证据|表明|证明|进行|执行|开展|通过|完成|宿主|正式|独立|盲核|验收|核验|\s)*$"
    r"|(?<![a-z])(?:no|not|never)\s*(?:been\s*|yet\s*)?$", re.IGNORECASE,
)


def _report_without_format_chars(text: str) -> str:
    return "".join(char for char in text if unicodedata.category(char) != "Cf")


def _decode_body_text(raw: str) -> str:
    return unicodedata.normalize("NFKC", _report_without_format_chars(unescape(raw)))


def _report_emphasis(text: str) -> str:
    text = re.sub(r"\*+|__+|`+|~{2,}", "", text)
    return re.sub(r"(?<![A-Za-z0-9_])_(?![\s_])([^\n]+?)(?<![\s_])_(?![A-Za-z0-9_])", r"\1", text)


def _report_unwrap(line: str) -> str:
    while match := _REPORT_CONTAINER.match(line):
        line = line[match.end():]
    return line


def _report_unquote(line: str) -> tuple[int, str]:
    depth = 0
    while quote := _REPORT_QUOTE_PREFIX.match(line):
        depth += 1
        line = line[quote.end():]
    return depth, line


def _report_indented(line: str) -> bool:
    while line:
        indent = re.match(r"[ \t]*", line)
        if indent and len(indent[0].expandtabs(4)) >= 4 and line.strip():
            return True
        if quote := _REPORT_QUOTE_PREFIX.match(line):
            line = line[quote.end():]
        elif item := _REPORT_LIST_PREFIX.match(line):
            marker_width = len(line[:item.start(1)].expandtabs(4))
            if len(item[0].expandtabs(4)) - marker_width >= 5:
                return True
            line = line[item.end():]
        else:
            break
    return False


def _report_table_cells(line: str) -> list[str]:
    body = line.strip()
    pipes = [match.end() - 1 for match in _REPORT_TABLE_PIPE.finditer(body)]
    if not pipes:
        return []
    cells = [body[left + 1:right] for left, right in pairwise([-1, *pipes, len(body)])]
    return cells[int(not cells[0]):len(cells) - int(not cells[-1])]


def _report_table_lines(lines: list[str]) -> set[int]:
    tables: set[int] = set()
    for index, (header, delimiter) in enumerate(pairwise(lines)):
        if index in tables:
            continue
        depth, header_text = _report_unquote(header)
        separator_depth, separator_text = _report_unquote(delimiter)
        item = _REPORT_LIST_PREFIX.match(header_text)
        if (separator_depth != depth or _REPORT_LIST_PREFIX.match(separator_text)
                or item and len(separator_text) - len(separator_text.lstrip(" ")) < item.end()):
            continue
        if item:
            header_text = header_text[item.end():]
        if _REPORT_TABLE_STOP.match(header_text):
            continue
        cells = _report_table_cells(header_text)
        separators = _report_table_cells(separator_text)
        if not cells or len(cells) != len(separators) or not all(
                re.fullmatch(r":?-+:?", cell.strip()) for cell in separators):
            continue
        tables.update((index, index + 1))
        for row in range(index + 2, len(lines)):
            row_depth, row_text = _report_unquote(lines[row])
            if (not row_text.strip() or row_depth != depth or _REPORT_LIST_PREFIX.match(row_text)
                    or _REPORT_TABLE_STOP.match(row_text)):
                break
            tables.add(row)
    return tables


def _report_setext_lines(lines: list[str]) -> set[int]:
    result = set()
    table_lines = _report_table_lines(lines)
    paragraph_start = 0
    for index, (line, underline) in enumerate(pairwise(lines)):
        content = _report_unwrap(line).strip()
        if not content or _REPORT_HEADING.match(content) or index in table_lines:
            paragraph_start = index + 1
        elif re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", _report_unwrap(underline)):
            result.update(range(paragraph_start, index + 2))
            paragraph_start = index + 2
    return result


def _body_publications(value: str) -> list[str]:
    return _publication_mentions(_decode_body_text(value))


def _strip_inline_links(text: str) -> tuple[str, list[str]]:
    visible = []
    hidden = []
    end = 0
    for match in _REPORT_LINK_START.finditer(text):
        if match.start() < end:
            continue
        depth = 1
        for token in re.finditer(r"[\x5c][^\n]|[()\n]", text[match.end():]):
            if token[0] == "\n":
                break
            if token[0] == "(":
                depth += 1
            elif token[0] == ")":
                depth -= 1
                if depth == 0:
                    visible.append(text[end:match.start()])
                    if not match[1]:
                        visible.append(match[2])
                    end = match.end() + token.end()
                    hidden.append(text[match.start() if match[1] else match.end():end - 1])
                    break
    visible.append(text[end:])
    return "".join(visible), hidden


class _ReportProjection(NamedTuple):
    text: str
    hidden_publications: list[str]
    unsupported_structure: bool
    broken_markup: bool


def _visible_report(body: str) -> _ReportProjection:
    """Accept a narrow Markdown subset and retain only display text for assertions."""
    hidden: list[str] = []
    visible: list[str] = []
    fence = ""
    comment_open = False
    pending_line = ""
    decoded = unescape(body)
    scan = _report_without_format_chars(decoded)
    unsupported = ("<!--" in scan or "-->" in scan or decoded != body or scan != decoded
                   or _REPORT_ENTITY.search(body) is not None)
    for line in scan.splitlines():
        indented = not fence and not comment_open and _report_indented(line)
        marker = _REPORT_FENCE.match(_report_unwrap(line)) if not (comment_open or indented) else None
        if fence:
            hidden.append(line)
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = ""
            continue
        if marker:
            fence = marker[1]
            hidden.append(line)
            visible.append("")
            continue
        if indented:
            unsupported = True
            hidden.append(line)
            visible.append("")
            continue
        remainder = line
        parts = []
        while comment_open or "<!--" in remainder:
            if not comment_open:
                before, _, remainder = remainder.partition("<!--")
                parts.append(before)
            region, end, remainder = remainder.partition("-->")
            hidden.append(region)
            comment_open = not end
            if comment_open:
                break
        parts.append(remainder)
        pending_line += "".join(parts)
        if not comment_open:
            visible.append(pending_line)
            pending_line = ""
    if pending_line:
        visible.append(pending_line)
    setext = _report_setext_lines(visible)
    unsupported |= bool(setext)
    text = "\n".join(visible)
    definitions = [match[0] for match in _REPORT_LINK_DEF.finditer(text)]
    hidden.extend(definitions)
    labels = {definition.lstrip().partition("]:")[0][1:].strip().casefold() for definition in definitions}
    text = _REPORT_LINK_DEF.sub("\n", text)
    text, link_targets = _strip_inline_links(text)
    hidden.extend(link_targets)

    def resolve_reference(match):
        if (match[3] or match[2]).strip().casefold() not in labels:
            return match[0]
        hidden.append(match[0] if match[1] else match[3])
        return "" if match[1] else match[2]

    text = _REPORT_REF_LINK.sub(resolve_reference, text)
    malformed_link = re.search(r"\]\(", text)
    markup = _REPORT_RAW_HTML.search(text)
    unsupported |= markup is not None
    boundary = min((match.start() for match in (malformed_link, markup) if match), default=None)
    if boundary is not None:
        # Raw HTML is outside the supported subset. Its content cannot count, even when a tag is unclosed.
        hidden.append(text[boundary:])
        text = text[:boundary]
    return _ReportProjection(
        text, [mention for region in hidden for mention in _body_publications(region)],
        unsupported, bool(fence or boundary is not None),
    )


def _split_batch_report(report: str) -> tuple[str, str, str, bool, list[str]]:
    lines = report.split("\n")
    start_lines = [index for index, line in enumerate(lines) if line == _APPENDIX_START]
    end_lines = [index for index, line in enumerate(lines) if line == _APPENDIX_END]
    issues = []
    headings = [index for index, line in enumerate(lines) if _REPORT_NOTE_HEADING.fullmatch(line)]
    if len(start_lines) != 1 or len(end_lines) != 1 or report.count(_APPENDIX_START) != 1 or report.count(_APPENDIX_END) != 1:
        issues.append("appendix_boundary_invalid")
    elif start_lines[0] >= end_lines[0]:
        issues.append("appendix_boundary_reversed")
    if issues:
        before = min(start_lines + end_lines + headings, default=len(lines))
        return "\n".join(lines[:before]), "", "", False, issues

    start, end = start_lines[0], end_lines[0]
    prefix = "\n".join(lines[:start])
    appendix = "\n".join(lines[start:end + 1]) + "\n"
    note_heading_valid = (len(headings) == 1 and headings[0] > end
                          and not any(line.strip() for line in lines[end + 1:headings[0]]))
    note_start = headings[0] + 1 if note_heading_valid else end + 1
    return prefix, appendix, "\n".join(lines[note_start:]).rstrip("\n"), note_heading_valid, issues


def _appendix_coverage(appendix: str, tables: list[tuple[str, tuple, list]]) -> set[str]:
    """Credit only canonical rows at their canonical positions in the appropriate table."""
    covered = set()
    lines = appendix.splitlines()
    for label, columns, rows in tables:
        heading = f"### {label}"
        if lines.count(heading) != 1:
            continue
        start = lines.index(heading) + 2
        if lines[start:start + 2] != [_appendix_row(columns), _appendix_row(["---"] * len(columns))]:
            continue
        for index, (identity, values) in enumerate(rows, start=start + 2):
            if identity and index < len(lines) and lines[index] == _appendix_row(values):
                covered.add(identity)
    return covered


def _report_body_units(text: str) -> list[tuple[str, bool]]:
    units: list[tuple[str, bool]] = []
    running = []
    lines = text.splitlines()
    setext = _report_setext_lines(lines)
    running_depth = 0
    for index, line in enumerate(lines):
        depth, quoted_text = _report_unquote(line)
        stripped = _report_unwrap(line).strip()
        heading = index in setext or _REPORT_HEADING.match(stripped)
        list_item = _REPORT_LIST_PREFIX.match(quoted_text)
        if running and (not stripped or heading or list_item or depth > running_depth or stripped.startswith("|")):
            units.append((" ".join(running), False))
            running.clear()
        if stripped:
            stripped = "".join(part if offset % 2 else _report_emphasis(part)
                               for offset, part in enumerate(re.split(r"(“[^”]*”)", stripped)))
            if heading or stripped.startswith("|"):
                units.append((stripped, bool(heading)))
            else:
                if not running:
                    running_depth = depth
                running.append(stripped)
    if running:
        units.append((" ".join(running), False))
    return units


def _report_ranges(task: dict, loc: str) -> tuple[str, list[list[int]]]:
    return _fact_intervals(task.get("plan") or {"claims": [], "sections": []}, loc)


def _report_quote_ok(task: dict, locator: tuple, quote: str) -> bool:
    def normal(value: str) -> str:
        # Normalize layout only; technical symbols and the words within the excerpt stay intact.
        return re.sub(r"\s+", "", value)

    content = normal(quote)
    if not content:
        return False
    kind, key, field, ranges = locator
    source = _card_source(task["record"], field)
    if kind == "fact":
        fact = next((item for item in task["draft"]["facts"] if item["fact_id"] == key), None)
        if fact is None or content not in normal(fact["quote"]):
            return False
        ranges = [fact["quote_span"]]
    if len(ranges) != 1:
        return False
    left, right = ranges[0]
    original = normal(source[left:right])
    prefix = normal(source[max(0, left - 12):left])
    offset = original.find(content)
    while offset >= 0:
        before = (prefix + original[:offset])[-16:]
        if not re.search(
            r"(?:未曾|并未|未|非|无|没有|不得|不能|不(?:是|会|能|得)?|never|not)(?:与|将|对|向|在|被|予以)?$",
            before, re.IGNORECASE,
        ):
            return True
        offset = original.find(content, offset + 1)
    return False


def _report_locators(segment: str, task: dict, stats: dict, issues: list[str]) -> list[tuple]:
    locators = []
    plan = task.get("plan") or {"claims": [], "sections": []}
    facts = {row["fact_id"]: row for row in (task.get("draft") or {}).get("facts", [])}
    for match in _REPORT_FACT.finditer(segment):
        fact_id = match[0].upper()
        if fact_id not in facts:
            issues.append(f"unknown_fact_id [{task['task_id']}/{fact_id}]")
            continue
        field, ranges = _report_ranges(task, facts[fact_id]["loc"])
        locators.append((match.end(), ("fact", fact_id, field, ranges)))
    for match in _REPORT_SECTION.finditer(segment):
        key = match[0].upper()
        field, ranges = _report_ranges(task, key)
        if not ranges:
            issues.append(f"unknown_section_id [{task['task_id']}/{key}]")
            continue
        locators.append((match.end(), ("section", key, field, ranges)))
    available = {claim["number"] for claim in plan["claims"] if claim["number"] is not None}
    for match in _REPORT_CLAIM.finditer(segment):
        if match["ordinal"]:
            ranges = [claim["span"] for claim in _claim_location(match["ordinal"], plan["claims"])]
            size = bool(ranges)
        else:
            references = _expanded_claim_numbers(match["terms"], available, join_pattern=_REPORT_CLAIM_JOIN)
            size = len(references or ())
            ranges = [claim["span"] for claim in plan["claims"] if references and claim["number"] in references]
        if size:
            stats["checked_claim_refs"] += size
            locators.append((match.end(), ("claim", match[0], "claims", ranges)))
        else:
            issues.append(f"unknown_claim_reference [{task['task_id']}/{match[0].strip()}]")
    return sorted(locators)


def _report_analysis(segment: str, task: dict, stats: dict, issues: list[str]) -> bool:
    # The prose and references are checked outside the quoted text.
    rendered = _REPORT_QUOTE.sub(lambda match: " " * len(match[0]), segment).translate(_CLAIM_LAYOUT)
    locators = _report_locators(rendered, task, stats, issues)
    last = None
    for match in _REPORT_QUOTE.finditer(segment):
        preceding = [locator for end, locator in locators if end <= match.start()]
        locator = preceding[-1] if preceding else (locators[0][1] if len(locators) == 1 else None)
        if locator and _report_quote_ok(task, locator, match[1]):
            stats["checked_quotes"] += 1
        else:
            issues.append(f"quote_mismatch [{task['task_id']}]")
        last = match
    unquoted = segment if last is None else _REPORT_QUOTE.sub("", segment)
    if "“" in unquoted or "”" in unquoted:
        issues.append(f"quote_boundary_invalid [{task['task_id']}]")
    if not locators:
        return False
    prose = _REPORT_CLAIM.sub("", _REPORT_SECTION.sub("", _REPORT_FACT.sub("", rendered)))
    title = task["title"]
    if title:
        prose = prose.replace(_decode_body_text(title), "")
    prose = re.sub(r"(?:原文(?:记载|显示|说明|证明)|如上|下述|如下|见附录|见原文|相关内容|技术方案|"
                   r"具有特点|可以参考|值得关注|较为重要|存在差异|效果较好|实质分析|本件|该专利)", "", prose)
    prose_terms = _reading_terms(prose)
    if not _is_substantive(prose, title, minimum=5) or not prose_terms:
        return False
    # Ground the analysis in at least one cited fact or source range.
    for _, (kind, identity, field, ranges) in locators:
        if kind == "fact":
            relevant = [
                fact["statement"] + " " + fact["quote"] for fact in task["draft"]["facts"] if fact["fact_id"] == identity
            ]
        else:
            source = _card_source(task["record"], field)
            relevant = [source[left:right] for left, right in ranges]
        if any(prose_terms & _reading_terms(piece) for piece in relevant):
            return True
    return False


def _report_identity_direction(units: list[str], pairs: set[tuple[str, str]],
                               fact_references: set[tuple[str, str]]) -> list[str]:
    conflict_publications = {publication for pair in pairs if pair[0] != pair[1] for publication in pair}
    conflict_publications.update(table for table, _ in fact_references)
    issues = []
    for unit in units:
        text = _report_emphasis(_decode_body_text(_REPORT_QUOTE.sub("", unit)))
        combined_direction = False
        for sentence in re.split(r"[。！？!?；;\n]", text):
            mentions = [_normalized_finding(match[0]) for match in _PUBLICATION_MENTION.finditer(sentence)]
            combined_direction |= _REPORT_IDENTITY_COMBINED.search(sentence) is not None
            if not (conflict_publications.intersection(mentions)
                    and (combined_direction or _REPORT_IDENTITY_DIRECTION.search(sentence))):
                continue
            labels = list(_REPORT_IDENTITY_LABEL.finditer(sentence))
            references = [match[1].upper() for match in _REPORT_IDENTITY_REFERENCE.finditer(sentence)]
            if (not labels and len(mentions) == len(references) == 1
                    and (mentions[0], references[0]) in fact_references):
                continue
            assignments = {}
            for label in labels:
                publication = _PUBLICATION_MENTION.match(sentence, label.end())
                if publication and label.lastgroup not in assignments:
                    assignments[label.lastgroup] = _normalized_finding(publication[0])
            if (len(labels) != 2 or assignments.keys() != {"table", "embedded"}
                    or Counter(mentions) != Counter(assignments.values())):
                issues.append("ambiguous_identity_direction")
            elif (assignments["table"], assignments["embedded"]) not in pairs:
                issues.append("identity_direction_mismatch")
            combined_direction = False
    return issues


def _record_unbound_references(text: str, issues: list[str], *, ambiguous: bool = False) -> None:
    state = "ambiguous" if ambiguous else "unbound"
    references = _REPORT_QUOTE.sub("", text).translate(_CLAIM_LAYOUT)
    if _REPORT_CLAIM.search(references):
        issues.append(f"{state}_claim_reference")
    if _REPORT_FACT.search(references):
        issues.append(f"{state}_fact_id")
    if "“" in text or "”" in text:
        issues.append(f"{state}_quote")


def _report_assertion_clauses(visible: str):
    normalized = _report_emphasis(_decode_body_text(visible))
    for clause in re.split(r"[。；;，,！？!?]|\n[ \t]*\n+|但是|然而|却", normalized):
        yield clause
        compact = re.sub(r"\s+", "", clause)
        if compact != clause:
            yield compact


def _asserts_body_full_coverage(visible: str) -> bool:
    for clause in _report_assertion_clauses(visible):
        assertions = list(_REPORT_ALL.finditer(clause))
        if bare := re.fullmatch(r"[# \t]*(?:正文\s*)?100(?:\.0+)?\s*%[ \t]*", clause):
            assertions.append(bare)
        assertions.extend(match for match in _REPORT_EQUAL_COUNT.finditer(clause)
                          if 0 < int(match[1]) == int(match[2]))
        if any(not _REPORT_FULL_NEGATION.search(clause[max(0, match.start() - 120):match.start()]) for match in assertions):
            return True
    return False


def _report_body_check(projection: _ReportProjection, technical: list[dict],
                       designs: list[dict]) -> tuple[set[str], dict, dict]:
    body_issues: list[str] = []
    reference_issues: list[str] = []
    stats = {"checked_claim_refs": 0, "checked_quotes": 0}
    visible = projection.text
    if projection.hidden_publications:
        body_issues.append("hidden_publication")
    if projection.unsupported_structure:
        body_issues.append("unsupported_markdown_structure")
    if projection.broken_markup:
        body_issues.append("unsupported_body_markup")
    by_pub = {_normalized_finding(task["publication"]): task for task in technical}
    registered = {_normalized_finding(task["publication"]) for task in technical + designs}
    identity_pairs = {
        (_normalized_finding(fact["table_pub"]), _normalized_finding(fact["embedded_publication"]))
        for task in technical for fact in (task.get("plan") or {}).get("identity_facts", [])
        if fact["embedded_publication"]
    }
    identity_references = {
        (_normalized_finding(fact["table_pub"]), fact["fact_id"].upper())
        for task in technical for fact in (task.get("plan") or {}).get("identity_facts", [])
    }
    identity_only = {embedded for _, embedded in identity_pairs}
    unknown = list(dict.fromkeys(
        pub for pub in _body_publications(visible) if _normalized_finding(pub) not in registered | identity_only
    ))
    if unknown:
        body_issues.append("unknown_or_versionless_publication")
    shorthand = []
    checked = set()
    units = _report_body_units(visible)
    body_issues.extend(_report_identity_direction([unit for unit, _ in units], identity_pairs, identity_references))
    for unit, heading in units:
        matching_text = _REPORT_QUOTE.sub(lambda match: " " * len(match[0]), unit).translate(_CLAIM_LAYOUT)
        mentions = list(_PUBLICATION_MENTION.finditer(matching_text))
        _record_unbound_references(unit[:mentions[0].start()] if mentions else unit, reference_issues)
        for index, match in enumerate(mentions):
            key = _normalized_finding(match[0])
            end = mentions[index + 1].start() if index + 1 < len(mentions) else len(unit)
            segment = unit[match.end():end]
            abbreviated = _REPORT_SHORTHAND.match(matching_text, match.end())
            if abbreviated:
                suffix = _normalized_finding(abbreviated["suffix"])
                candidates = [
                    task["publication"] for candidate, task in by_pub.items()
                    if candidate.startswith(key[:2]) and candidate.endswith(suffix)
                ]
                shorthand.append({"text": unit[match.start():abbreviated.end()], "candidates": candidates})
                _record_unbound_references(segment, reference_issues, ambiguous=True)
                continue
            if (index > 0 and _normalized_finding(mentions[index - 1][0]) != key
                    and re.fullmatch(r"[\s、,，;；()/与和及或]+", unit[mentions[index - 1].end():match.start()])):
                _record_unbound_references(segment, reference_issues, ambiguous=True)
            elif key in by_pub:
                if _report_analysis(segment, by_pub[key], stats, reference_issues) and not heading:
                    checked.add(by_pub[key]["task_id"])
            else:
                _record_unbound_references(segment, reference_issues)
                if key in identity_only and key not in registered and (
                    _REPORT_FACT.search(segment) or _REPORT_CLAIM.search(segment) or _REPORT_SECTION.search(segment)
                ):
                    body_issues.append("identity_publication_cannot_bind_technology")
    if shorthand:
        body_issues.append("publication_shorthand")
    if not checked:
        body_issues.append("no_substantive_body_coverage")
    if len(checked) < len(technical) and _asserts_body_full_coverage(visible):
        body_issues.append("false_body_full_coverage")
    return checked, {
        "issues": list(dict.fromkeys(body_issues)), "unknown_publications": unknown, "shorthand_diagnostics": shorthand,
    }, {"issues": list(dict.fromkeys(reference_issues)), **stats}


def _report_denominator(snapshot: dict) -> tuple[dict, bool]:
    technical = snapshot["technical_tasks"]
    designs = snapshot["design_tasks"]
    rows = set()
    unmapped = []
    issues = []
    for issue in snapshot["source_issues"]:
        row = issue.get("row")
        if type(row) is int and row > 0 and issue.get("code") in {"invalid_source_row", "identity_conflict"}:
            rows.add((str(issue.get("path")), str(issue.get("sheet")), row))
        elif type(row) is int and row == 0:
            unmapped.append(issue)
        else:
            issues.append("unallocated_source_issue")
    count, lower = snapshot.get("candidate_count"), snapshot.get("candidate_count_lower_bound")
    known = snapshot.get("count_known")
    expected = len(technical) + len(designs) + len(rows)
    structural = (
        type(known) is not bool or type(lower) is not int or lower < 0
        or (count is not None and (type(count) is not int or count < 0)) or (known is True and count is None)
        or snapshot.get("sources_verified", True) is not True
    )
    if structural:
        issues.append("unverified_source_or_invalid_count")
    if known is not True or unmapped:
        issues.append("unknown_denominator")
    if lower != expected or (known is True and count != expected):
        issues.append("candidate_count_mismatch")
    if snapshot.get("draft_mode") != "card" or snapshot.get("card_rules_version") != CARD_RULES_VERSION or not technical:
        issues.append("card_mode_or_technical_scope_required")
    return {
        "issues": list(dict.fromkeys(issues)), "stats": {
            "candidate_count": count, "candidate_count_lower_bound": lower, "count_known": known,
            "technical_count": len(technical), "design_count": len(designs), "source_error_row_count": len(rows),
            "unmapped_group_count": len(unmapped),
        },
    }, structural


def _asserts_report_marker(text: str, *patterns: re.Pattern) -> bool:
    for clause in _report_assertion_clauses(text):
        for pattern in patterns:
            if any(not _REPORT_NEGATED.search(clause[max(0, match.start() - 120):match.start()])
                   for match in pattern.finditer(clause)):
                return True
    return False


def _report_honesty(body: str, note: str, note_heading_valid: bool, complete: int, counts: dict, *,
                    host_verified: bool) -> list[str]:
    result = []
    if not note_heading_valid or not 3 <= sum(bool(line.strip()) for line in note.splitlines()) <= 5:
        result.append("invalid_scope_note")
    projection = _visible_report(note)
    if projection.unsupported_structure:
        result.append("unsupported_markdown_structure")
    if projection.hidden_publications or projection.broken_markup or projection.text != note:
        result.append("invalid_scope_note_markup")
    if not host_verified:
        if any(_asserts_report_marker(value, _REPORT_FALSE_HOST, _REPORT_MACHINE_HOST)
               for value in (body, projection.text)):
            result.append("false_verification_claim")
        if not _asserts_report_marker(projection.text, _REPORT_MACHINE_LOCAL):
            result.append("missing_formal_ready_false")
    text = _decode_body_text(projection.text)
    read_counts = re.findall(r"本地[^\n。；;]{0,28}?(?:逐件)?(?:实读|精读|读完|阅读)\s*"
                             r"(?:了|技术件|技术文献|共|[:：=]|\s)*([0-9]+)\s*(?:件|篇)", text)
    if not read_counts or any(raw != str(complete) for raw in read_counts):
        result.append("incorrect_local_read_count")
    if not re.search(r"(?:图件|附图|图像)\s*(?:未核(?:验|查|实|对)?|未检查|未审阅|未审)|"
                     r"(?:未核(?:验|查|实|对)?|未检查)\s*(?:图件|附图|图像)", text):
        result.append("missing_figures_limit")
    if not host_verified and not re.search(r"(?:无|未取得|未获得|没有)\s*宿主\s*(?:逐篇|强)?\s*隔离\s*(?:凭证|证明|回执)", text):
        result.append("missing_host_limit")
    for key, label in (
        ("self_check", "自查"), ("coordinator_backcheck", "主控回查"), ("independent_review", "独立复核|独立审查|盲核"),
    ):
        numbers = re.findall(rf"(?:{key}|{label})\s*(?:[:=]|共|实际|累计|完成|\s)*([0-9]+)", text)
        if not numbers or any(raw != str(counts[key]) for raw in numbers):
            result.append(f"incorrect_role_count [{key}]")
    return result


def _report_snapshot_shape(value: object) -> bool:
    if (not isinstance(value, dict) or not _text_value(value.get("run_id"))
            or not isinstance(value.get("batch_sha256"), str) or not _HEX_SHA256.fullmatch(value["batch_sha256"])
            or type(value.get("host_verified")) is not bool or type(value.get("card_rules_version")) is not int):
        return False
    for key in ("technical_tasks", "design_tasks", "source_issues", "cross_card_risks"):
        if not isinstance(value.get(key), list) or any(not isinstance(row, dict) for row in value[key]):
            return False
    ids = set()
    publications = set()
    for task in value["technical_tasks"] + value["design_tasks"]:
        if (not all(_text_value(task.get(key)) for key in ("task_id", "publication", "version"))
                or not isinstance(task.get("title"), str) or not isinstance(task.get("biblio"), dict)
                or type(task.get("seq")) is not int or task["seq"] < 1):
            return False
        publication = _normalized_finding(task["publication"])
        kind = _PUBLICATION_KIND_SUFFIX.search(publication)
        if (task["task_id"] in ids or publication in publications or not kind
                or kind[0] != _normalized_finding(task["version"])):
            return False
        ids.add(task["task_id"])
        publications.add(publication)
    for task in value["technical_tasks"]:
        if (not isinstance(task.get("record"), dict)
                or any(task.get(key) is not None and not isinstance(task[key], dict)
                       for key in ("draft", "plan", "card_check"))
                or not isinstance(task.get("record_sha256"), str)
                or not _HEX_SHA256.fullmatch(task["record_sha256"])
                or (task.get("draft") is not None and (not isinstance(task.get("draft_sha256"), str)
                                                       or not _HEX_SHA256.fullmatch(task["draft_sha256"])))):
            return False
    return True


def verify_batch_report(
    *, snapshot: dict, report_bytes: bytes, dispositions: object | None = None,
    anchor_verified: bool = False, require_body_all_tech: bool = False,
) -> dict:
    """Verify a local report against a trusted snapshot without touching the filesystem."""
    anchor = "externally_pinned" if anchor_verified is True else "current_sources_only"
    dimensions: dict[str, dict] = {
        "denominator": {"issues": [], "stats": {}},
        "reading_coverage": {"issues": [], "unread_tasks": []},
        "body_vs_appendix": {
            "issues": [], "body_covered_tech": [], "body_missing_tech": [], "appendix_covered_tech": [],
            "appendix_missing_tech": [], "appendix_covered_design": [], "appendix_missing_design": [],
            "unknown_publications": [], "shorthand_diagnostics": [],
        },
        "claims_and_quotes": {"issues": [], "checked_claim_refs": 0, "checked_quotes": 0},
        "anomalies_and_honesty": {"issues": [], "role_counts": dict.fromkeys(DISPOSITION_ROLES, 0)},
    }
    receipt: dict = {}
    warnings: list[str] = []
    structural = False
    if not _report_snapshot_shape(snapshot):
        dimensions["denominator"]["issues"].append("invalid_snapshot")
        structural = True
    else:
        dimensions["denominator"], structural = _report_denominator(snapshot)
        technical, designs = snapshot["technical_tasks"], snapshot["design_tasks"]
        tech_ids = [task["task_id"] for task in technical]
        design_ids = [task["task_id"] for task in designs]
        unread = [task["task_id"] for task in technical if (
            not task.get("draft") or not (task.get("card_check") or {}).get("valid")
            or task["card_check"].get("reading_coverage") != "complete"
        )]
        dimensions["reading_coverage"] = {"issues": ["unread_technical_tasks"] if unread else [], "unread_tasks": unread}
        body_check = dimensions["body_vs_appendix"]
        body_check.update(body_missing_tech=tech_ids, appendix_missing_tech=tech_ids, appendix_missing_design=design_ids)
        try:
            report = report_bytes.decode("utf-8-sig").replace("\r\n", "\n")
        except (AttributeError, UnicodeDecodeError):
            report = ""
        if not report or any(char in report for char in ("\x00", "\r")):
            body_check["issues"].append("invalid_report_bytes")
            structural = True
        else:
            body, appendix, note, note_heading_valid, boundary_issues = _split_batch_report(report)
            tables = _appendix_tables(snapshot)
            canonical_appendix = _render_appendix(tables)
            in_appendix = _appendix_coverage(appendix, tables) if not boundary_issues else set()
            projection = _visible_report(body)
            in_body, body_results, dimensions["claims_and_quotes"] = _report_body_check(projection, technical, designs)
            body_check.update(
                **body_results,
                body_covered_tech=[task_id for task_id in tech_ids if task_id in in_body],
                body_missing_tech=[task_id for task_id in tech_ids if task_id not in in_body],
                appendix_covered_tech=[task_id for task_id in tech_ids if task_id in in_appendix],
                appendix_missing_tech=[task_id for task_id in tech_ids if task_id not in in_appendix],
                appendix_covered_design=[task_id for task_id in design_ids if task_id in in_appendix],
                appendix_missing_design=[task_id for task_id in design_ids if task_id not in in_appendix],
            )
            if "unsupported_body_markup" in body_results["issues"]:
                in_appendix.clear()
                body_check.update(appendix_covered_tech=[], appendix_missing_tech=tech_ids,
                                  appendix_covered_design=[], appendix_missing_design=design_ids)
            body_check["issues"].extend(boundary_issues)
            if appendix != canonical_appendix:
                body_check["issues"].append("appendix_mismatch")
            if require_body_all_tech and body_check["body_missing_tech"]:
                body_check["issues"].append("body_all_technical_required")
            structural = structural or bool(boundary_issues)
            if dispositions is not None and (
                not isinstance(dispositions, list)
                or any(not isinstance(row, dict) or row.keys() != _DISPOSITION_KEYS for row in dispositions)
            ):
                structural = True
            if body_check["body_missing_tech"] and not require_body_all_tech:
                warnings.append("body_partial_coverage")

            task_by_id = {task["task_id"]: task for task in technical}
            expected_risks = [*snapshot["cross_card_risks"]]
            review_tasks = snapshot.get("review_plan", {}).get("tasks", {})
            for task in technical:
                task_id = task["task_id"]
                if review_tasks.get(task_id, {}).get("selected") is True:
                    expected_risks.append(_external_review_risk(task_id, _SELECTED_REVIEW_ITEM))
                expected_risks.extend((task.get("card_check") or {}).get("risk_signals", []))
                noted = {
                    note["fact_id"] for note in (task.get("draft") or {}).get("identity_notes", [])
                }
                if any(fact["fact_id"] not in noted for fact in (task.get("plan") or {}).get("identity_facts", [])):
                    dimensions["anomalies_and_honesty"]["issues"].append(
                        f"undisposed_identity [{task['task_id']}]",
                    )
                for defect in (task.get("plan") or {}).get("all_defects", []):
                    expected_risks.append({"task_id": task["task_id"], "risk_id": defect["id"]})
                for row in (task.get("draft") or {}).get("anomaly_responses", []):
                    if row.get("code") == "reader_found":
                        expected_risks.append({"task_id": task["task_id"], "risk_id": row["defect_id"]})
            disposition = validate_dispositions(
                dispositions, tasks_by_id=task_by_id,
                records_by_id={task_id: task["record"] for task_id, task in task_by_id.items()},
                drafts_by_id={task_id: task["draft"] for task_id, task in task_by_id.items() if task.get("draft")},
                expected_risks=expected_risks,
            )
            honesty = dimensions["anomalies_and_honesty"]
            honesty["role_counts"] = disposition["role_counts"]
            honesty["issues"].extend(disposition["issues"])
            honesty["issues"].extend(_report_honesty(
                projection.text, note, note_heading_valid, len(technical) - len(unread), honesty["role_counts"],
                host_verified=snapshot["host_verified"],
            ))
            records = [
                {key: task[key] for key in ("task_id", "record_sha256", "draft_sha256")}
                for task in technical if task.get("draft") and _text_value(task.get("draft_sha256"))
            ]
            receipt = {
                "records": records, "record_sha256_list": [row["record_sha256"] for row in records],
                "draft_sha256_list": [row["draft_sha256"] for row in records],
                "dispositions_sha256": disposition["entries_sha256"], "appendix_sha256": digest_bytes(appendix.encode()),
                "report_sha256": digest_bytes(report_bytes), "batch_sha256": snapshot["batch_sha256"],
                "run_id": snapshot["run_id"], "card_rules_version": CARD_RULES_VERSION, "role_counts": honesty["role_counts"],
            }
    blocking = []
    for dimension in dimensions.values():
        dimension["passed"] = not dimension["issues"]
        blocking.extend(dimension["issues"])
    can_issue = not structural and not blocking
    tier = {"delivery_tier": "local_verified_report", "formal_ready": False, "scope_anchor_status": anchor}
    return {
        "can_issue": can_issue, "exit_code": 0 if can_issue else 2 if structural else 1, **tier,
        "dimensions": dimensions, "blocking_issues": list(dict.fromkeys(blocking)), "warnings": warnings,
        "receipt_payload": {**receipt, **tier} if can_issue else {},
    }
