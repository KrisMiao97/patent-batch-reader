#!/usr/bin/env python3
"""Build a v1 handoff from a checked v2 task, its fact table and reviewed evidence metadata."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import unicodedata

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from evidence_handoff import source_issues, source_path, validate
from reader_tools import FileReader
from workflow_v2 import (check, derived_roots, digest_bytes, ensure_outside_skill_dir, fingerprint,
                         physical_page, reject_reparse_ancestors, require_mapping,
                         resolve, rows, validate_file_ref, write_new)


def table_cells(line):
    cells = []
    parts = []
    # Match pairs of backslashes before pipes so only an unescaped pipe splits.
    for token in re.split(r"(\\\\|\\\||\|)", line.strip()[1:]):
        if token == "|":
            cells.append("".join(parts).strip())
            parts.clear()
        elif token:
            parts.append("|" if token == r"\|" else token)
    if parts:
        cells.append("".join(parts).strip())
    return cells


QUOTE_PREFIX = re.compile(r" {0,3}> ?")
LIST_PREFIX = re.compile(r" {0,3}([-*+]|\d{1,9}[.)])( +|$)")
FENCE_START = re.compile(r" {0,3}(\x60{3,}|~{3,})(.*)")
THEMATIC_BREAK = re.compile(r" {0,3}([-*_])(?: *\1){2,} *$")


def remove_container_prefix(line, container):
    kind, width = container
    if kind == "quote":
        match = QUOTE_PREFIX.match(line)
        return line[match.end():] if match else None
    return line[width:] if line.startswith(" " * width) else None


def container_line(line, current):
    """Keep the enclosing lists/quotes and discover new markers on this line."""
    containers = []
    rest = line
    for container in current:
        content = remove_container_prefix(rest, container)
        if content is None:
            break
        rest = content
        containers.append(container)
    while rest:
        quote = QUOTE_PREFIX.match(rest)
        item = LIST_PREFIX.match(rest) if not THEMATIC_BREAK.fullmatch(rest) else None
        if quote:
            containers.append(("quote", 0))
            rest = rest[quote.end():]
        elif item:
            # CommonMark list padding is 1–4 columns after the marker.
            # An empty first line or a further-indented block uses one
            # column of padding, regardless of the spaces after its marker.
            padding = len(item[2])
            has_first_content = bool(rest[item.end():].strip())
            width = item.end(1) + (padding if has_first_content and 1 <= padding <= 4 else 1)
            containers.append(("list", width))
            rest = rest[width:]
        else:
            break
    return containers, rest


def fence_continuation(line, containers):
    for container in containers:
        line = remove_container_prefix(line, container)
        if line is None:
            break
    return line


def without_fences(text):
    containers = []
    active = None
    for original in text.splitlines():
        line = original.expandtabs(4)
        if active is not None:
            fence, owner = active
            body = fence_continuation(line, owner)
            if body is not None or not line.strip():
                if body is not None and re.fullmatch(
                        r" {0,3}" + re.escape(fence[0]) + "{" + str(len(fence)) + r",} *", body):
                    active = None
                yield ""
                continue
            # Outdent ends the fence together with its list/quote. The line
            # itself may start a formal table, so it must be processed again.
            active = None
        if not line.strip():
            yield original
            continue
        containers, content = container_line(line, containers)
        match = FENCE_START.fullmatch(content)
        if match and (match[1][0] != chr(96) or chr(96) not in match[2]):
            active = (match[1], tuple(containers))
            yield ""
        else:
            yield original


def split_references(text):
    parts = []
    start = 0
    ticks = 0
    for match in re.finditer(r"\x60+|[,，、;；]", text):
        token = match[0]
        if token[0] == chr(96):
            if not ticks:
                ticks = len(token)
            elif len(token) == ticks:
                ticks = 0
        elif not ticks:
            parts.append(text[start:match.start()].strip())
            start = match.end()
    if ticks:
        raise ValueError("证据 ID 反引号没有闭合：" + text)
    return parts + [text[start:].strip()]


def evidence_references(text, evidence_ids):
    def uncode(value):
        match = re.fullmatch(r"(\x60+)(?!\x60)(.*?)\1", value)
        return match[2].strip() if match else value

    direct = text in evidence_ids
    try:
        raw_parts = split_references(text)
    except ValueError:
        if direct:
            return [text]
        raise
    parts = [part if part in evidence_ids else uncode(part) for part in raw_parts]
    separated = len(parts) > 1 and all(part in evidence_ids for part in parts)
    if direct:
        if separated:
            raise ValueError("证据 ID 分隔歧义，请使用不冲突的编号：" + text)
        return [text]
    if any(not ref for ref in parts):
        raise ValueError("证据 ID 不得为空：" + text)
    for part in parts:
        if part not in evidence_ids:
            if re.fullmatch(r"[^\s-]+?\d+\s*[-–—~～至]\s*[^\s-]*\d+", part):
                raise ValueError("未登记的疑似证据编号区间，请逐个列出 ID：" + part)
            raise ValueError("事实所需证据未在 v2 记录登记：" + part)
    return parts


def fact_table(text, evidence_ids):
    header = ["事实 ID", "对象", "比较字段", "事实值", "适用范围", "证据 ID"]
    lines = list(without_fences(text))
    found = {}
    matches = 0

    def table_line(line):
        return re.match(r"^ {0,3}\|", line) is not None

    def headers(line):
        return table_line(line) and [" ".join(cell.replace("**", "").split())
                                     for cell in table_cells(line)] == header

    for index, line in enumerate(lines):
        if not headers(line):
            continue
        matches += 1
        if index + 1 >= len(lines) or not table_line(lines[index + 1]):
            raise ValueError("六列事实表缺少合法 Markdown 分隔行")
        divider = table_cells(lines[index + 1])
        if len(divider) != 6 or any(re.fullmatch(r":?-{3,}:?", cell) is None for cell in divider):
            raise ValueError("六列事实表的 Markdown 分隔行无效")
        for line in lines[index + 2:]:
            if not table_line(line) or headers(line):
                break
            cells = table_cells(line)
            if len(cells) != 6 or any(not cell for cell in cells):
                raise ValueError("事实表含空列或无法解析：" + line)
            fact_id, subject, dimension, value, scope, references = cells
            if fact_id in found:
                raise ValueError("重复事实 ID：" + fact_id)
            found[fact_id] = dict(id=fact_id, subject=subject, dimension=dimension,
                                  value=value, scope=scope, evidence_ids=evidence_references(references, evidence_ids))
    if not matches:
        raise ValueError("未找到六列关键事实表")
    if not found:
        raise ValueError("关键事实表为空；不能将空表视作覆盖完成")
    return found


CHINESE_DIGITS = dict(zip("零一二三四五六七八九", range(10)), 〇=0, 两=2)
CHINESE_UNITS = {"十": 10, "百": 100, "千": 1000}
EDITION_ZH = re.compile(r"第\s*([^第版]{1,40})版")
EDITION_EN = re.compile(r"(?<![a-z0-9])(?:version\b\s*[:#]?\s*|v\s*(?=\d))([^\s(){}\[\]，,;；/]+)")

UNFINISHED_EDITION = re.compile(
    r"第\s*版|第\s*[0-9零〇一二两三四五六七八九十百千]+(?:\.[0-9]+)*\s*(?=$|[/、,;；()\[\]])"
    r"|(?<![a-z0-9])(?:v|version\b\s*[:#]?)\s*(?=$|[/、,;；()\[\]])"
)


def edition_number(token):
    token = "".join(token.split())
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", token):
        return tuple(int(number) for number in token.split("."))
    if token and all(ch in CHINESE_DIGITS for ch in token):
        return (int("".join(str(CHINESE_DIGITS[ch]) for ch in token)),)
    if token and re.fullmatch(r"(?:[一二两三四五六七八九]千)?"
                    r"(?:零?[一二两三四五六七八九]百)?"
                    r"(?:零?[一二两三四五六七八九]?十)?"
                    r"(?:零?[一二两三四五六七八九])?", token):
        total, digit = 0, None
        for ch in token:
            if ch in CHINESE_UNITS:
                total += (1 if digit is None and ch == "十" else digit) * CHINESE_UNITS[ch]
                digit = None
            else:
                digit = CHINESE_DIGITS[ch] or None
        return (total + (digit or 0),)
    raise ValueError("无法完整解析版次修饰 " + token)


def version_parts(label):
    value = " ".join(unicodedata.normalize("NFKC", label).casefold().split())
    code = re.search(r"(?<![a-z0-9])([abcuys]\d{0,2})(?![a-z0-9])", value)
    markers = [*EDITION_ZH.findall(value), *EDITION_EN.findall(value)]
    editions = {edition_number(token) for token in markers}
    if len(editions) > 1:
        raise ValueError("记录了多个不一致版次 " + label)
    unconsumed = EDITION_EN.sub(" ", EDITION_ZH.sub(" ", value))
    if UNFINISHED_EDITION.search(unconsumed):
        raise ValueError("未完整解析版次修饰 " + label)
    date = re.search(r"(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})", value)
    return (value, code[1] if code else None, next(iter(editions), None),
            tuple(map(int, date.groups())) if date else None)


def versions_agree(a, b):
    left, right = version_parts(a), version_parts(b)
    if left[0] == right[0]:
        return True
    comparable = [(x, y) for x, y in zip(left[1:], right[1:]) if x is not None and y is not None]
    # Where both sides share a kind/edition/date, let a richer label supplement
    # a shorter one, but never allow two different comparable components.
    return bool(comparable) and all(x == y for x, y in comparable)


LOCATOR_PAGE = re.compile(r"(?:\b(?:pdf\s*)?(?:physical\s+)?pages?\b|(?:pdf\s*)?物理页)"
                          r"\s*[:#]?\s*", re.I)
PRINTED_PREFIX = re.compile(r"\b(?:printed|official|labelled|labeled)\s+$", re.I)
PAGE_VALUE = re.compile(r"(?:第\s*)?([0-9]{1,9})(?![0-9A-Za-z])(?:\s*页(?!码))?")
PAGE_RANGE = re.compile(r"\s*(?:[-–—~至到]|\bto\b)\s*", re.I)
PAGE_LIST = re.compile(r"\s*(?:[,、](?:\s*(?:[和与及]|and\b))?|[和与及&]|and\b)\s*", re.I)
REVERSED_PAGE = re.compile(r"第\s*([0-9]{1,9})\s*物理页")
OTHER_LOCATION = re.compile(
    r"""^[\s(（\[;；:：,，、.。]*"""
    r"""(?:[【\[]|图|附图|(?:印刷|公报)(?:页|第)|(?:说\s*明\s*书|摘要|段号|段落|权利要求|权项)|"""
    r"""(?:fig(?:ure)?|claim|para(?:graph)?|section|chapter|abstract|printed|official|labelled|labeled)\b)""",
    re.I,
)


def next_page_value(text, offset):
    prefix = LOCATOR_PAGE.match(text, offset)
    return PAGE_VALUE.match(text, prefix.end() if prefix is not None else offset)


def page_clause(text, offset):
    """Parse the whole page expression, not just its first numeric prefix."""
    first = PAGE_VALUE.match(text, offset)
    if first is None:
        raise ValueError(text)
    while True:
        start = end = int(first[1])
        stop = first.end()
        span = PAGE_RANGE.match(text, stop)
        if span is not None:
            last = next_page_value(text, span.end())
            if last is None:
                raise ValueError(text)
            end, stop = int(last[1]), last.end()
        yield start, end
        join = PAGE_LIST.match(text, stop)
        tail = text[stop:].strip()
        if join is not None:
            first = next_page_value(text, join.end())
            if first is not None:
                continue
            # Text may name the next independently marked location, not a
            # page number under this prefix. In particular, do not count Fig. 3.
            other = text[join.end():]
            if OTHER_LOCATION.match(other):
                return
            raise ValueError(text)
        if not tail or OTHER_LOCATION.match(tail) or LOCATOR_PAGE.match(tail):
            return
        # Beyond a punctuation-only ending, an unparsed additional number
        # or a trailing range operator is unsafe to silently discard.
        if PAGE_RANGE.match(tail) or re.search(r"[0-9零〇一二两三四五六七八九十百千/\\]", tail):
            raise ValueError(text)
        return


def explicit_location_ranges(locations):
    for raw in locations:
        loc = REVERSED_PAGE.sub(r"物理页 \1", unicodedata.normalize("NFKC", raw))
        for match in LOCATOR_PAGE.finditer(loc):
            if PRINTED_PREFIX.search(loc[:match.start()]):
                continue
            if PAGE_VALUE.match(loc, match.end()) is None and re.fullmatch(r"pages?\s*[:#]?\s*", match[0], re.I):
                # Ordinary prose may say "page"; validate an explicit physical
                # qualifier or a bare page label followed by a number.
                if not re.match(r"\S*[0-9]", loc[match.end():]):
                    continue
            yield from page_clause(loc, match.end())


def locator_pages(prior, base):
    locator = prior.get("locator")
    if locator is None:
        return set()
    ref = locator["map"]
    path = resolve(base, ref["path"])
    raw = path.read_bytes()
    if digest_bytes(raw) != ref["sha256"].lower():
        raise ValueError("定位映射在构建期间变化：" + prior["evidence_id"])
    by_id = {entry["id"]: entry for entry in json.loads(raw)["entries"]}
    if "entry_ids" in locator:
        return {physical_page(by_id[key]) for key in locator["entry_ids"]}
    page = locator.get("page")
    if page is None:
        page = physical_page(by_id[locator["entry_id"]])
    return {page} if type(page) is int and page > 0 else set()


def rendered_page(carrier, carrier_path, original_sha, base, checked_manifests, eid):
    from materials import RENDER_ENGINE, verify_render_cache

    try:
        ref = validate_file_ref(carrier.get("render_manifest"), "render_manifest")
        manifest = base / ref["path"]
        reject_reparse_ancestors(manifest)
        manifest = manifest.resolve(strict=True)
        if manifest.name != "manifest.json":
            raise ValueError("render_manifest 必须指向 render-pages 的 manifest.json")
        cache_key = (manifest, ref["sha256"].lower(), original_sha)
        if cache_key not in checked_manifests:
            raw = manifest.read_bytes()
            if digest_bytes(raw) != ref["sha256"].lower():
                raise ValueError("render_manifest 字节不符")
            meta = require_mapping(json.loads(raw), "render_manifest")
            identity = require_mapping(meta.get("identity"), "render_manifest.identity")
            if identity.get("source_sha256") != original_sha:
                raise ValueError("渲染时冻结的父 PDF 指纹与当前原件不一致")
            if identity.get("engine") != RENDER_ENGINE or identity.get("schema_version") != 1:
                raise ValueError("不是可验证的 render-pages 渲染清单")
            recorded_pages = identity.get("pages")
            total = meta.get("total_pages")
            if (type(total) is not int or not isinstance(recorded_pages, list) or not recorded_pages
                    or any(type(v) is not int or not 1 <= v <= total for v in recorded_pages)
                    or sorted(set(recorded_pages)) != recorded_pages or manifest.parent.name != fingerprint(identity)):
                raise ValueError("render_manifest 页号或缓存身份不符")
            verified = verify_render_cache(manifest.parent, identity, total)
            if manifest.read_bytes() != raw:
                raise ValueError("render_manifest 在校验期间变化")
            checked_manifests[cache_key] = verified["pages"]
        matches = [v for v in checked_manifests[cache_key] if v["sha256"] == carrier["sha256"].lower()]
        selected = carrier.get("render_page")
        if selected is not None:
            if type(selected) is not int:
                raise ValueError("render_page 必须为物理页整数")
            matches = [v for v in matches if v["page"] == selected]
        elif len(matches) > 1:
            matches = [v for v in matches if carrier_path == manifest.parent / v["path"]]
        if len(matches) != 1:
            raise ValueError("不能将页图字节唯一绑定到渲染页")
        return matches[0]["page"]
    except (ValueError, TypeError, OSError, KeyError) as exc:
        raise ValueError(f"无法核验渲染父版本（render_manifest），请保留待核或回源重新渲染：{eid}；{exc}") from exc


def build(manifest, task_id, catalog, source_root, selected):
    manifest = Path(manifest).resolve(strict=True)
    task_rows = [row for row in rows(manifest) if row.get("task_id") == task_id]
    if len(task_rows) != 1:
        raise ValueError("任务 ID 不存在或重复：" + task_id)
    task = task_rows[0]
    result = check(manifest)
    relevant = [issue for issue in result["issues"] if issue["task_id"] in (None, task_id)]
    if relevant:
        raise ValueError("v2 来源、引文或分析记录需先处理：" + json.dumps(relevant, ensure_ascii=False))
    if task.get("inclusion") != "included" or not task.get("analysis"):
        raise ValueError("须选择已纳入并有分析记录的任务")
    analysis_path = (manifest.parent / task["analysis"]["path"]).resolve(strict=True)
    analysis_bytes = analysis_path.read_bytes()
    if hashlib.sha256(analysis_bytes).hexdigest() != task["analysis"]["sha256"]:
        raise ValueError("分析内容已变化，请重新绑定记录")
    analysis = analysis_bytes.decode("utf-8-sig")
    registered = {item["evidence_id"]: item for item in task.get("evidence", [])}
    facts = fact_table(analysis, registered)
    if selected is None:
        selected_ids = list(facts)
    else:
        selected_ids = list(dict.fromkeys(selected))
        missing = sorted(set(selected_ids) - set(facts))
        if missing:
            raise ValueError("事实 ID 不存在：" + ", ".join(missing))
    needed = list(dict.fromkeys(ref for fid in selected_ids for ref in facts[fid]["evidence_ids"]))
    data = json.loads(Path(catalog).read_text(encoding="utf-8-sig"))
    sources, entries = validate(data)
    missing_metadata = [eid for eid in needed if eid not in entries]
    if missing_metadata:
        raise ValueError("证据目录缺少需核验的出处/性质/条件：" + ", ".join(missing_metadata))
    needed_sources = {entries[eid]["source_id"] for eid in needed}
    source_root = Path(source_root).resolve(strict=True)
    actual_problems = source_issues({sid: sources[sid] for sid in needed_sources}, source_root)
    if actual_problems:
        raise ValueError("原件校验不通过：" + json.dumps(actual_problems, ensure_ascii=False))
    definitions = {s["source_id"]: s for s in task.get("sources", [])}
    roots = derived_roots(definitions)
    used_sources = set()
    reader = FileReader()
    checked_manifests = {}
    packed_entries = []
    for eid in needed:
        prior, item = registered[eid], entries[eid]
        carrier_id = prior["source_id"]
        original_id = roots[carrier_id]
        carrier_path = resolve(manifest.parent, definitions[carrier_id]["path"])
        original_path = resolve(manifest.parent, definitions[original_id]["path"])
        bound_id = original_id if original_path.suffix.lower() == ".pdf" else carrier_id
        source = sources[item["source_id"]]
        bound = definitions[bound_id]
        catalog_path = (source_root / source_path(source["path"])).resolve()
        if (item["source_id"] != bound_id or source["sha256"] != bound["sha256"].lower()
                or catalog_path != resolve(manifest.parent, bound["path"])):
            raise ValueError("交接证据与 v2 原件来源不一致：" + eid)
        recorded_version = bound.get("version")
        if not isinstance(recorded_version, str) or not recorded_version.strip():
            recorded_version = task.get("version")
        if isinstance(recorded_version, str) and recorded_version.strip():
            try:
                compatible = versions_agree(recorded_version, source["version"])
            except ValueError as exc:
                raise ValueError(f"交接目录版次待核：{eid}，{exc}") from exc
            if not compatible:
                raise ValueError("交接目录版次与 v2 记录不一致或无法对应：" + eid)
        if original_path.suffix.lower() == ".pdf":
            publications = {task[k] for k in ("publication_id", "publication_number", "publication")
                            if isinstance(task.get(k), str) and task[k].strip()}
            if publications and source["publication"] not in publications:
                raise ValueError("PDF 交接目录公开号与 v2 身份不一致：" + eid)
        current = carrier_id
        while current is not None:
            item_source = definitions[current]
            actual = reader.digest(resolve(manifest.parent, item_source["path"]))
            if actual != item_source["sha256"].lower():
                raise ValueError("派生载体或原件字节已变化：" + eid)
            current = item_source.get("derived_from")
        if reader.digest(carrier_path) != prior["source_sha256"].lower():
            raise ValueError("交接证据与 v2 载体指纹不一致：" + eid)
        pages = locator_pages(prior, manifest.parent)
        output_entry = dict(item)
        quote_hint = output_entry.pop("source_quote", None)
        if "quote" in prior:
            text = reader.text(carrier_path)
            if text[prior["start"]:prior["end"]] != prior["quote"]:
                raise ValueError("派生载体或原文连续引文已变化：" + eid)
            if "source_quote" in item and quote_hint != prior["quote"]:
                raise ValueError("目录原句与 v2 连续引文不一致：" + eid)
            output_entry["source_quote"] = prior["quote"]
        else:
            if quote_hint is not None and (not isinstance(quote_hint, str) or quote_hint.strip()):
                raise ValueError("无 v2 连续引文的图证不得填写 source_quote：" + eid)
            visual = item.get("visual_review")
            figures = task["progress"]["figures"]
            materials = [material for material in task.get("required_materials", [])
                         if material.get("source_id") == prior["source_id"]]
            if figures == "partial" and len(materials) > 1:
                raise ValueError("部分核图时，图片来源须唯一对应一条必要图件记录：" + eid)
            checked = any(material.get("checked") is True for material in materials)
            if (item.get("media_kind") != "image" or not isinstance(visual, dict)
                    or visual.get("checked") is not True or not isinstance(visual.get("observation"), str)
                    or not visual["observation"].strip() or not isinstance(visual.get("reviewer"), str)
                    or not visual["reviewer"].strip() or not checked or figures not in {"partial", "complete"}):
                raise ValueError("无连续引文：图像证据须明确类型、实际观察者与判断，并有 v2 已核图件记录：" + eid)
            if original_path.suffix.lower() == ".pdf" and carrier_id != original_id:
                page = rendered_page(definitions[carrier_id], carrier_path, reader.digest(original_path),
                                     manifest.parent, checked_manifests, eid)
                if pages and pages != {page}:
                    raise ValueError("渲染页与 v2 定位物理页不一致：" + eid)
                pages = {page}
        try:
            ranges = list(explicit_location_ranges(item["locations"]))
        except ValueError as exc:
            raise ValueError(f"交接目录物理页写法待核：{eid}，{exc}") from exc
        if any(start <= 0 or end < start or pages and (end - start >= len(pages)
               or any(page not in pages for page in range(start, end + 1)))
               for start, end in ranges):
            raise ValueError("交接目录物理页与 v2 或渲染记录不一致：" + eid)
        used_sources.add(item["source_id"])
        packed_entries.append(output_entry)
    result = {
        "schema_version": 1,
        "sources": [row for row in data["sources"] if row["id"] in used_sources],
        "evidence": packed_entries,
        "reading_context": {
            "task_id": task_id, "scope": task["context"]["scope"],
            "progress": task["progress"], "analysis_sha256": task["analysis"]["sha256"],
            "analysis_text": analysis,
            "required_materials": task.get("required_materials", []),
            "blockers": task.get("blockers", []),
            "selection": "all_recorded_facts" if selected is None else "explicit_fact_ids",
            "facts": [facts[fid] for fid in selected_ids],
            "unselected_fact_ids": [fid for fid in facts if fid not in selected_ids],
            "note": "此覆盖仅指所选已登记事实。分析为原作者记录；未知、缺件和未查范围参见原始阅读状态、必要图件和阻塞说明。接收方仍须核对条件和语义。",
        },
    }
    validate(result)
    actual_problems = source_issues({sid: sources[sid] for sid in used_sources}, source_root)
    if actual_problems:
        raise ValueError("交接原件在构建期间变化：" + json.dumps(actual_problems, ensure_ascii=False))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--source-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--fact-id", action="append", default=None, help="限定事实 ID，可重复；省略交接全部已记录事实")
    args = parser.parse_args()
    try:
        ensure_outside_skill_dir(args.output)
        result = build(args.manifest, args.task_id, args.catalog, args.source_root, args.fact_id)
        write_new(args.output, (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except (ValueError, KeyError, OSError, TypeError) as exc:
        print(json.dumps({"status": "invalid", "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({"status": "built", "output": str(args.output),
                      "facts": len(result["reading_context"]["facts"]),
                      "evidence": len(result["evidence"])}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
