"""Local PDF/DOCX/text extraction, candidate preflight flags and verified cache."""
import csv
import errno
import hashlib
import importlib
import importlib.metadata
import io
import json
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from html import unescape
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple
from urllib.parse import unquote
from xml.parsers import expat

import workflow_v2
from workflow_v2 import (
    canonical,
    digest_bytes,
    ensure_outside_skill_dir,
    fingerprint,
    is_reparse,
    read_json,
    reject_reparse_ancestors,
)

ENGINE = "reader-materials-2.1"
MAX_BYTES = 128 * 1024 * 1024
MAX_PDF_PAGES = 1000
MAX_TEXT_BYTES = 16 * 1024 * 1024
MAX_IMAGE_BYTES = 64 * 1024 * 1024
MAX_IMAGES = 512
MAX_STREAM_BYTES = 16 * 1024 * 1024
PREFLIGHT_BACKENDS = ("pypdf", "pymupdf", "pypdfium2")
PDFIUM_XREF_REVISION = "-pdfium-xref-1"
NOTICE_CODES = {"pdf_layout_unverified", "docx_page_mapping_unavailable", "tables_flattened",
                "figure_identity_unmapped", "pdf_native_stream_limits", "docx_headers_footers_omitted"}



class ExtractionLimit(ValueError):
    pass


class BackendUnavailable(ValueError):
    def __init__(self, reasons):
        super().__init__("no requested PDF text backend is installed; no packages are installed automatically")
        self.reasons = reasons


def probe_preflight_backend(name):
    if name == "pymupdf":
        try:
            module = importlib.import_module("pymupdf")
        except ModuleNotFoundError as exc:
            if exc.name != "pymupdf":
                raise
            # Do not mistake an unrelated fitz distribution for PyMuPDF.
            importlib.metadata.version("PyMuPDF")
            module = importlib.import_module("fitz")
        version = f"{module.VersionBind} / MuPDF {module.VersionFitz}"
    else:
        module = importlib.import_module(name)
        version = (module.__version__ if name == "pypdf"
                   else f"{module.PYPDFIUM_INFO} / PDFium {module.PDFIUM_INFO}")
    return version, module


def select_preflight_backend(preferred):
    if preferred not in ("auto", *PREFLIGHT_BACKENDS):
        raise ValueError("unknown PDF text backend: " + preferred)
    reasons = {}
    for name in PREFLIGHT_BACKENDS if preferred == "auto" else (preferred,):
        try:
            version, module = probe_preflight_backend(name)
            return name, version, module
        except importlib.metadata.PackageNotFoundError as exc:
            if name != "pymupdf":
                raise
            reasons[name] = str(exc)
        except ModuleNotFoundError as exc:
            if exc.name not in ({name, "fitz"} if name == "pymupdf" else {name}):
                raise ValueError(f"{name} is installed but cannot import a dependency: {exc}") from exc
            reasons[name] = str(exc)
        except (ImportError, OSError, RuntimeError, AttributeError) as exc:
            raise ValueError(f"{name} cannot be loaded: {exc}") from exc
    raise BackendUnavailable(reasons)


def guard_pdfium_document(adapter, pdf):
    if adapter.raw.FPDF_GetSecurityHandlerRevision(pdf) != -1:
        raise ValueError("encrypted PDF requires an authorized decrypted copy")
    valid_xref = getattr(adapter.raw, "FPDF_DocumentHasValidCrossReferenceTable", None)
    if valid_xref is None:
        raise ValueError("PDFium cannot verify the cross-reference table with this backend version")
    if not valid_xref(pdf.raw):
        raise ValueError("damaged PDF cross-reference table; implicit repair is not accepted")


def probe_pdf_page_count(path):
    """Best-effort count only; bounded to one short-size PDF and no text extraction."""
    try:
        if path.stat().st_size > 16 * 1024 * 1024:
            return None
        with path.open("rb") as stream:
            if not stream.read(5).startswith(b"%PDF-"):
                return None
            stream.seek(max(0, path.stat().st_size - 1024))
            if not stream.read(1024).rstrip(b"\x00\t\n\f\r ").endswith(b"%%EOF"):
                return None
        name, _, adapter = select_preflight_backend("auto")
        if name == "pypdf":
            with path.open("rb") as stream, pypdf_configuration(adapter, MAX_STREAM_BYTES, MAX_STREAM_BYTES):
                pdf = adapter.PdfReader(stream, strict=True)
                count = None if pdf.is_encrypted else pdf.trailer["/Root"]["/Pages"]["/Count"]
        elif name == "pymupdf":
            with adapter.open(str(path), filetype="pdf") as pdf:
                count = None if (pdf.is_repaired or pdf.needs_pass or pdf.is_encrypted or
                                 pdf.xref_get_key(-1, "Encrypt")[0] != "null") else pdf.page_count
        else:
            with closing(adapter.PdfDocument(path)) as pdf:
                guard_pdfium_document(adapter, pdf)
                count = len(pdf)
        return int(count) if isinstance(count, int) and 0 < count <= 100000 else None
    except Exception:
        # This preview never treats an unavailable page count as zero pages read.
        return None


def converter_for(path, preferred="auto"):
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        name, version, adapter = select_preflight_backend(preferred)
        engine = ENGINE + PDFIUM_XREF_REVISION if name == "pypdfium2" else ENGINE
        return {"engine": engine, "adapter": name, "version": version,
                "normalization": "page-text-formfeed-v1"}, adapter
    if preferred != "auto":
        raise ValueError("--backend only applies to PDF")
    if suffix == ".docx":
        return dict(DOCX_CONVERTER), None
    if suffix in {".txt", ".md"}:
        return {"engine": ENGINE, "adapter": "utf8", "version": "1",
                "normalization": "bom-only-preserve-newlines-v1"}, None
    raise ValueError("supported: PDF, DOCX, UTF-8 TXT/MD; convert legacy DOC externally and register its provenance")


class OutputBudget:
    def __init__(self, options):
        self.options = options
        self.text_bytes = self.images = self.image_bytes = 0

    def add_text(self, text):
        left = self.options["max_text_bytes"] - self.text_bytes
        if len(text) > left:
            raise ExtractionLimit("cumulative text byte limit exceeded")
        size = len(text.encode("utf-8"))
        if size > left:
            raise ExtractionLimit("cumulative text byte limit exceeded")
        self.text_bytes += size

    def check_image(self, size=0):
        if self.images >= self.options["max_images"]:
            raise ExtractionLimit("image count limit exceeded")
        if size < 0 or self.image_bytes + size > self.options["max_image_bytes"]:
            raise ExtractionLimit("cumulative image byte limit exceeded")

    def add_image(self, size):
        self.check_image(size)
        self.image_bytes += size
        self.images += 1


def check_image_dimensions(width, height):
    if not (0 < width <= 16384 and 0 < height <= 16384 and width * height <= 16_000_000):
        raise ExtractionLimit("embedded image pixel limit exceeded")


def length_check(size, limit, label):
    if size > limit:
        raise ExtractionLimit(label + " exceeds limit; no partial extraction cached")


def check_pdf_count(count, limit):
    if not 0 < count <= limit:
        raise ExtractionLimit("page limit exceeded" if count > limit else "PDF contains no pages")


def pypdf_configuration(adapter, limit, image_limit):
    apply = getattr(adapter, "apply_configuration", None)
    current = getattr(adapter, "get_configuration", None)
    if not apply or not current:
        return nullcontext()
    config = current()
    stream_limits = ("maximum_declared_stream_length", "array_based_stream_maximum_output_length",
                     "zlib_maximum_output_length", "lzw_maximum_output_length",
                     "run_length_maximum_output_length", "brotli_maximum_output_length",
                     "jbig2_maximum_output_length", "flate_maximum_buffer_size", "image_maximum_buffer_size")
    return apply(**{key: min(getattr(config, key), max(limit, image_limit))
                    for key in stream_limits if hasattr(config, key)})


def pypdf_stream(stream, limit):
    raw = getattr(stream, "_data", None)
    if raw is not None:
        length_check(len(raw), limit, "encoded PDF stream")
        filters = stream.get("/Filter")
        if filters in ("/FlateDecode", "/Fl", ["/FlateDecode"], ["/Fl"]):
            decoder = zlib.decompressobj()
            expanded = decoder.decompress(raw, max(1, limit + 1))
            length_check(len(expanded), limit, "decoded PDF stream")
            if decoder.unconsumed_tail:
                raise ExtractionLimit("decoded PDF stream exceeds limit")
    if not hasattr(stream, "get_data"):
        raise ValueError("invalid PDF stream object")
    length = len(stream.get_data())
    length_check(length, limit, "decoded PDF stream")
    return length


def pypdf_precheck_images(resources, budget, stream_limit, visited, depth=0):
    if depth > 32:
        raise ExtractionLimit("nested PDF form depth exceeds limit")
    if resources is None:
        return
    objects = resources.get_object().get("/XObject")
    if objects is None:
        return
    for ref in objects.get_object().values():
        obj = ref.get_object()
        key = id(obj)
        if key in visited:
            continue
        visited.add(key)
        if obj.get("/Subtype") == "/Image":
            check_image_dimensions(int(obj.get("/Width", 0)), int(obj.get("/Height", 0)))
            budget.check_image(len(getattr(obj, "_data", b"")))
        elif obj.get("/Subtype") == "/Form":
            pypdf_stream(obj, stream_limit)
            pypdf_precheck_images(obj.get("/Resources"), budget, stream_limit, visited, depth + 1)


def extract_pypdf(adapter, raw, options, budget):
    limit = options["max_page_stream_bytes"]
    with pypdf_configuration(adapter, limit, options["max_image_bytes"]):
        pdf = adapter.PdfReader(io.BytesIO(raw), strict=True)
        if pdf.is_encrypted:
            raise ValueError("encrypted PDF requires an authorized decrypted copy")
        check_pdf_count(len(pdf.pages), options["max_pages"])
        for page in pdf.pages:
            contents = page.get("/Contents")
            if contents is not None:
                contents = contents.get_object()
                total = 0
                for ref in contents if isinstance(contents, list) else [contents]:
                    total += pypdf_stream(ref.get_object(), limit - total)
            pypdf_precheck_images(page.get("/Resources"), budget, limit, set())
            try:
                text = page.extract_text() or ""
            except Exception as exc:
                if isinstance(exc, MemoryError) or exc.__class__.__name__ == "LimitReachedError":
                    raise ExtractionLimit(str(exc)) from exc
                # A malformed content stream is not recoverable via a second backend.
                raise ValueError(f"pypdf text extraction failed: {exc}") from exc

            def images():
                for key in page.images.keys():
                    budget.check_image()
                    picture = page.images[key]
                    yield Path(picture.name).suffix.lower(), picture.data
            yield text, images()


def extract_pymupdf(adapter, raw, options, budget):
    limit = options["max_page_stream_bytes"]
    with adapter.open(stream=raw, filetype="pdf") as pdf:
        if pdf.needs_pass or pdf.is_encrypted or pdf.xref_get_key(-1, "Encrypt")[0] != "null":
            raise ValueError("encrypted PDF requires an authorized decrypted copy")
        if pdf.is_repaired or not pdf.is_pdf:
            raise ValueError("damaged or invalid PDF; implicit repair is not accepted")
        check_pdf_count(pdf.page_count, options["max_pages"])
        for page in pdf:
            total = 0
            for xref in page.get_contents():
                length_check(len(pdf.xref_stream_raw(xref) or b""), limit, "encoded PDF page stream")
                total += len(pdf.xref_stream(xref) or b"")
                length_check(total, limit, "decoded PDF page stream")

            def images():
                for xref, _, width, height, *_ in page.get_images(full=True):
                    budget.check_image()
                    check_image_dimensions(width, height)
                    budget.check_image(len(pdf.xref_stream_raw(xref) or b""))
                    data = pdf.extract_image(xref)
                    if not data or not data.get("image"):
                        raise ValueError(f"cannot extract image xref {xref}")
                    yield "." + data["ext"].lower(), data["image"]
            yield page.get_text(), images()


def extract_pypdfium2(adapter, raw, options, budget):
    with closing(adapter.PdfDocument(raw)) as pdf:
        guard_pdfium_document(adapter, pdf)
        check_pdf_count(len(pdf), options["max_pages"])
        for page_index in range(len(pdf)):
            with closing(pdf[page_index]) as page:
                with closing(page.get_textpage()) as tp:
                    length_check(tp.count_chars(), options["max_text_bytes"] - budget.text_bytes,
                                 "PDFium character count")
                    text = tp.get_text_bounded(errors="replace")

                def images():
                    for image in page.get_objects(filter=[adapter.raw.FPDF_PAGEOBJ_IMAGE]):
                        check_image_dimensions(*image.get_px_size())
                        size = adapter.raw.FPDFImageObj_GetImageDataRaw(image, None, 0)
                        budget.check_image(size)
                        if not size:
                            raise ValueError("PDFium image has no raw stream")
                        filters = image.get_filters()
                        ext = {("DCTDecode",): ".jpg", ("JPXDecode",): ".jp2"}.get(tuple(filters), ".bin")
                        yield ext, bytes(image.get_data())
                yield text, images()


WORD_NS = ("http://schemas.openxmlformats.org/wordprocessingml/2006/main",
           "http://purl.oclc.org/ooxml/wordprocessingml/main")
DRAWING_NS = ("http://schemas.openxmlformats.org/drawingml/2006/main",
              "http://purl.oclc.org/ooxml/drawingml/main")
REL_NS = ("http://schemas.openxmlformats.org/officeDocument/2006/relationships",
          "http://purl.oclc.org/ooxml/officeDocument/relationships")
PACKAGE_REL_NS = ("http://schemas.openxmlformats.org/package/2006/relationships",
                  "http://purl.oclc.org/ooxml/package/relationships")
VML_NS = "urn:schemas-microsoft-com:vml"
OFFICE_NS = "urn:schemas-microsoft-com:office:office"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
CHOICE_NAMESPACES = frozenset((*WORD_NS, *DRAWING_NS, *REL_NS, VML_NS, OFFICE_NS,
    "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
    "http://purl.oclc.org/ooxml/drawingml/wordprocessingDrawing",
    "http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing",
    "http://schemas.microsoft.com/office/word/2010/wordprocessingShape",
    "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup",
    "http://schemas.microsoft.com/office/word/2010/wordml",
))
LEGACY_DOCX_CONVERTER = {"engine": ENGINE, "adapter": "stdlib-docx", "version": "1",
                         "normalization": "xml-paragraph-lf-v1"}
RETIRED_DOCX_CONVERTERS = (
    {"engine": ENGINE + "-docx-anchors-1", "adapter": "stdlib-docx", "version": "2",
     "normalization": "xml-selected-paragraph-lf-v2"},
    {"engine": ENGINE + "-docx-anchors-2", "adapter": "stdlib-docx", "version": "3",
     "normalization": "xml-selected-paragraph-lf-v3"},
    {"engine": ENGINE + "-docx-anchors-3", "adapter": "stdlib-docx", "version": "4",
     "normalization": "xml-selected-paragraph-lf-v4"},
    {"engine": ENGINE + "-docx-anchors-4", "adapter": "stdlib-docx", "version": "5",
     "normalization": "xml-selected-paragraph-lf-v5"},
)
DOCX_ENGINE = ENGINE + "-docx-anchors-5"
DOCX_CONVERTER = {"engine": DOCX_ENGINE, "adapter": "stdlib-docx", "version": "6",
                  "normalization": "xml-selected-paragraph-lf-v6"}
DOCX_REFRESH = "旧代 DOCX 缓存不能用于派发，请重新运行当前版本 preflight"
DOCX_BODY = "word/document.xml"
DOCX_STORY = re.compile(r"word/(header|footer|footnotes|endnotes|comments)[^/]*\.xml")
DOCX_MEDIA = re.compile(r"word/media/[^/]+")
DOCX_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".emf", ".wmf",
                       ".webp", ".svg", ".ico", ".jp2", ".jxr", ".eps", ".bin"}
MAX_DOCX_MEMBERS = 4096
MAX_DOCX_NODES = 400_000
MAX_DOCX_XML_NAMES = 32 * 1024 * 1024
MAX_DOCX_XML_ATTRIBUTES = 32 * 1024 * 1024
MAX_DOCX_TAGS = 16 * 1024 * 1024
MAX_LEGACY_MANIFEST_BYTES = 128 * 1024 * 1024
MAX_LABEL_CHARS = 1024
MAX_LABELS = 30_000
PARA_LABEL = re.compile(r"\s*\[(\d{4,})\]")
MAX_DOCX_DEPTH = 96
MAX_DOCX_PARAGRAPHS = 30_000
MAX_DOCX_REFERENCES = 16_000
MAX_DOCX_DIAGNOSTICS = 128
MAX_DOCX_ANCHORS = 8
MAX_DOCX_CONTEXT = 120
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_DOCX_LOCATOR_BYTES = 16 * 1024 * 1024


def qualified(namespaces, local):
    return tuple(f"{{{uri}}}{local}" for uri in namespaces)


WORD_TAGS = {tag: local for local in (
    "p", "t", "tab", "br", "cr", "tbl", "tc", "txbxContent", "altChunk", "ins", "del",
    "hdr", "ftr", "r", "pPr", "rPr", "pStyle", "rStyle", "jc", "spacing", "ind",
    "tabs", "rFonts", "sz", "szCs", "lang", "color", "b", "bCs", "i", "iCs",
    "u", "position", "kern", "noProof", "rtl", "snapToGrid", "contextualSpacing",
    "fldSimple", "fldChar", "instrText", "object", "tr", "tblGrid", "gridCol", "gridBefore",
    "gridAfter", "trPr", "tcPr", "gridSpan", "hMerge", "vMerge", "numPr", "styles", "style",
    "name", "basedOn", "drawing", "pict", "widowControl", "keepNext", "keepLines",
    "pageBreakBefore", "outlineLvl", "pBdr", "shd", "textAlignment", "suppressAutoHyphens",
    "top", "bottom", "left", "right", "between", "bar")
    for tag in qualified(WORD_NS, local)}
BLIP_TAGS = qualified(DRAWING_NS, "blip")
REL_IMAGE_TYPES = {uri + "/image" for uri in REL_NS}
REL_TAGS = qualified(PACKAGE_REL_NS, "Relationship")
MC_CHOICE = MC + "Choice"
MC_FALLBACK = MC + "Fallback"
MC_ALTERNATE = MC + "AlternateContent"


def word_attr(node, local):
    return next((node.attrib[key] for key in qualified(WORD_NS, local) if key in node.attrib), None)


def picture_refs(tag, attrs):
    if tag in BLIP_TAGS:
        keys = [(key, False) for key in qualified(REL_NS, "embed")]
        keys += [(key, True) for key in qualified(REL_NS, "link")]
    elif tag == f"{{{VML_NS}}}imagedata":
        keys = [(key, False) for key in (*qualified(REL_NS, "id"), f"{{{OFFICE_NS}}}relid")]
    else:
        return ()
    return tuple(dict.fromkeys((attrs[key], linked) for key, linked in keys if key in attrs))


ZIP_END = struct.Struct("<4s4H2LH")
ZIP_CENTRAL = struct.Struct("<4s6H3L5H2L")
ZIP_LOCAL = struct.Struct("<4s5H3L2H")


def check_docx_directory(raw):
    end = raw.rfind(b"PK\x05\x06", max(0, len(raw) - ZIP_END.size - 65535))
    if end < 0 or end + ZIP_END.size > len(raw):
        raise ValueError("DOCX has no complete ZIP directory")
    _, disk, directory_disk, disk_count, count, size, cursor, comment = ZIP_END.unpack_from(raw, end)
    if (disk or directory_disk or disk_count != count or cursor + size != end
            or end + ZIP_END.size + comment != len(raw)):
        raise ValueError("invalid or unsupported DOCX ZIP directory layout")
    length_check(count, MAX_DOCX_MEMBERS, "DOCX declared member count")
    actual = 0
    while cursor < end:
        if cursor + ZIP_CENTRAL.size > end:
            raise ValueError("truncated DOCX ZIP directory entry")
        record = ZIP_CENTRAL.unpack_from(raw, cursor)
        if record[0] != b"PK\x01\x02":
            raise ValueError("invalid DOCX ZIP directory entry")
        cursor += ZIP_CENTRAL.size + sum(record[10:13])
        actual += 1
        length_check(actual, MAX_DOCX_MEMBERS, "DOCX actual member count")
    if cursor != end or actual != count:
        raise ValueError("DOCX ZIP directory counts or byte sizes disagree")
    return end - size


def docx_compressed_member(raw, info, boundary):
    offset = info.header_offset
    if not 0 <= offset <= boundary - ZIP_LOCAL.size:
        raise ValueError("invalid DOCX ZIP member offset")
    sign, _, flags, method, _, _, _, _, _, name_size, extra_size = ZIP_LOCAL.unpack_from(raw, offset)
    start_name = offset + ZIP_LOCAL.size
    start_data = start_name + name_size + extra_size
    end_data = start_data + info.compress_size
    if (sign != b"PK\x03\x04" or flags != info.flag_bits or method != info.compress_type
            or flags & 1 or method not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
            or end_data > boundary):
        raise ValueError("invalid or unsupported DOCX ZIP member layout")
    codec = "utf-8" if flags & 0x800 else "cp437"
    if raw[start_name:start_name + name_size].decode(codec) != info.orig_filename:
        raise ValueError("DOCX ZIP local and central member names disagree")
    return start_data, end_data


def unsafe_docx_name(name):
    return chr(92) in name or re.search(r"[:%\x00-\x1f]", name)


def safe_zip_members(archive):
    members = archive.infolist()
    length_check(len(members), MAX_DOCX_MEMBERS, "DOCX member count")
    length_check(sum(info.file_size for info in members), MAX_BYTES, "DOCX declared expanded bytes")
    result, names = {}, set()
    for info in members:
        name = info.orig_filename
        plain = name.removesuffix("/")
        key = plain.casefold()
        if (not plain or key in names or unsafe_docx_name(name)
                or any(part in {"", ".", ".."} for part in plain.split("/"))):
            raise ValueError("invalid or duplicate DOCX ZIP member")
        names.add(key)
        if not info.is_dir():
            result[name] = info
    return result


def image_target(story, target):
    # Resolve against the source part, including a package-absolute /word/media target.
    if (not target or target.startswith("/" * 2)
            or unsafe_docx_name(target) or re.search(r"[?#\s]", target)):
        raise ValueError("unsafe DOCX image relationship target")
    parts = [] if target.startswith("/") else story.split("/")[:-1]
    for part in target.removeprefix("/").split("/"):
        if not part:
            raise ValueError("unsafe DOCX image relationship target")
        if part == "..":
            if not parts:
                raise ValueError("DOCX image relationship target escapes package")
            parts.pop()
        elif part != ".":
            parts.append(part)
    return "/".join(parts)


class BranchContent(NamedTuple):
    image: bool
    unresolved: bool
    text: bool
    field: bool
    field_result: bool
    page_result: bool
    drawing: bool
    unbalanced: bool

    @property
    def readable(self):
        return self.text or self.field_result


class ComplexField(NamedTuple):
    instructions: list[str]
    page: bool | None = None


class DocxPackage:
    def __init__(self, raw, archive, directory):
        self.raw = raw
        self.members = safe_zip_members(archive)
        offsets = sorted(info.header_offset for info in archive.infolist())
        if len(set(offsets)) != len(offsets):
            raise ValueError("duplicate DOCX ZIP member offsets")
        self.boundaries = dict(zip(offsets, [*offsets[1:], directory]))
        self.bytes = self.nodes = self.paragraphs = self.references = 0
        self.tag_bytes = self.name_bytes = self.attr_bytes = 0
        self.diagnostics = []
        self.omitted_diagnostics = 0
        self.choice_supported = {}

    def diagnose(self, code, story, **details):
        if len(self.diagnostics) < MAX_DOCX_DIAGNOSTICS - 1:
            self.diagnostics.append({"code": code, "part": story, **details})
        else:
            self.omitted_diagnostics += 1

    def chunks(self, name, limit):
        info = self.members[name]
        start, end = docx_compressed_member(self.raw, info, self.boundaries[info.header_offset])
        decoder = zlib.decompressobj(-15) if info.compress_type == zipfile.ZIP_DEFLATED else None
        total, crc = 0, 0

        def accept(data):
            nonlocal total, crc, limit
            self.bytes += len(data)
            total += len(data)
            limit -= len(data)
            length_check(self.bytes, MAX_BYTES, "DOCX actual expanded bytes")
            if limit < 0:
                raise ExtractionLimit("DOCX member exceeds output byte limit")
            if total > info.file_size:
                raise ValueError("DOCX ZIP member expands beyond its declared length")
            crc = zlib.crc32(data, crc)
            return data

        def decompress(data):
            budget = min(MAX_BYTES - self.bytes, limit, info.file_size - total)
            result = decoder.decompress(data, min(64 * 1024, budget + 1))
            if decoder.unused_data:
                raise ValueError("unexpected bytes after DOCX ZIP compressed stream")
            return result

        # ZipExtFile stops at the declared uncompressed length. Reading the raw
        # stream lets the bounds and CRC cover the actual output instead.
        for pos in range(start, end, 64 * 1024):
            data = self.raw[pos:min(end, pos + 64 * 1024)]
            if decoder is None:
                yield accept(data)
            else:
                while data:
                    yield accept(decompress(data))
                    data = decoder.unconsumed_tail
        if decoder is not None:
            while not decoder.eof:
                data = decompress(b"")
                if not data:
                    raise ValueError("truncated DOCX ZIP compressed stream")
                yield accept(data)
        if total != info.file_size or crc != info.CRC:
            raise ValueError("DOCX ZIP member length or CRC mismatch")

    def xml(self, name):
        # Expat declarations are rejected at parse time in the XML's own encoding.
        builder = ET.TreeBuilder()
        parser = expat.ParserCreate(namespace_separator="}")
        namespaces, pending, frames = {}, [], []

        def expanded(name):
            return "{" + name if "}" in name else name

        def charge(values, field, maximum, label):
            used = getattr(self, field)
            for value in values:
                length_check(used + len(value), maximum, label)
                used += len(value.encode("utf-8"))
                length_check(used, maximum, label)
            setattr(self, field, used)

        def start(raw_tag, raw_attrs):
            self.nodes += 1
            length_check(self.nodes, MAX_DOCX_NODES, "DOCX XML node count")
            length_check(len(frames) + 1, MAX_DOCX_DEPTH, "DOCX XML depth")
            charge((raw_tag,), "tag_bytes", MAX_DOCX_TAGS, "DOCX XML tags")
            charge((raw_tag,), "name_bytes", MAX_DOCX_XML_NAMES, "DOCX XML expanded names")
            charge(raw_attrs, "name_bytes", MAX_DOCX_XML_NAMES, "DOCX XML expanded names")
            charge(raw_attrs.values(), "attr_bytes", MAX_DOCX_XML_ATTRIBUTES, "DOCX XML attributes")
            tag = expanded(raw_tag)
            attrs = {expanded(key): value for key, value in raw_attrs.items()}
            if WORD_TAGS.get(tag) == "p":
                self.paragraphs += 1
                length_check(self.paragraphs, MAX_DOCX_PARAGRAPHS, "DOCX paragraph count")
            self.references += len(picture_refs(tag, attrs))
            length_check(self.references, MAX_DOCX_REFERENCES, "DOCX image reference count")
            frame = []
            for prefix, uri in pending:
                frame.append((prefix, namespaces.get(prefix)))
                namespaces[prefix] = uri
            pending.clear()
            frames.append(frame)
            node = builder.start(tag, attrs)
            if tag == MC_CHOICE:
                required = attrs.get("Requires", "").split()
                self.choice_supported[node] = bool(required) and all(
                    namespaces.get(prefix) in CHOICE_NAMESPACES for prefix in required)

        def end(tag):
            builder.end(expanded(tag))
            for prefix, previous in reversed(frames.pop()):
                if previous is None:
                    namespaces.pop(prefix)
                else:
                    namespaces[prefix] = previous

        def forbidden(*args):
            raise ValueError("DOCTYPE and ENTITY declarations are forbidden in DOCX XML")

        def namespace(prefix, uri):
            charge((prefix or "", uri or ""), "name_bytes", MAX_DOCX_XML_NAMES, "DOCX XML expanded names")
            pending.append((prefix, uri))

        parser.StartNamespaceDeclHandler = namespace
        parser.StartElementHandler = start
        parser.EndElementHandler = end
        parser.CharacterDataHandler = builder.data
        parser.StartDoctypeDeclHandler = forbidden
        parser.EntityDeclHandler = forbidden
        parser.ExternalEntityRefHandler = forbidden
        parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
        try:
            for data in self.chunks(name, MAX_BYTES):
                parser.Parse(data, False)
            parser.Parse(b"", True)
        except (expat.ExpatError, LookupError) as exc:
            raise ValueError(f"invalid DOCX XML: {exc}") from exc
        return builder.close()

    def relationships(self, stories, media):
        by_part = {}
        relationship_parts = {str(PurePosixPath(story).parent / "_rels" /
                                  (PurePosixPath(story).name + ".rels")): story for story in stories}
        for name in self.members:
            if not name.lower().endswith(".rels"):
                continue
            root = self.xml(name)
            if root.tag not in qualified(PACKAGE_REL_NS, "Relationships"):
                raise ValueError("invalid DOCX relationships XML")
            story = relationship_parts.get(name)
            ids, images = set(), {}
            for node in root.iter():
                if node.tag not in REL_TAGS:
                    continue
                key = node.get("Id")
                if not key or key in ids:
                    raise ValueError("missing or duplicate DOCX relationship Id")
                ids.add(key)
                if story is None or node.get("Type") not in REL_IMAGE_TYPES:
                    continue
                mode = node.get("TargetMode", "Internal")
                if mode == "External":
                    images[key] = (None, "external")
                elif mode == "Internal":
                    target = image_target(story, node.get("Target", ""))
                    images[key] = (target, None) if target in media else (None, "missing_or_non_media")
                else:
                    raise ValueError("invalid DOCX image relationship mode")
            if story is not None:
                by_part[story] = images
        return by_part


    def branches(self, root, relations):
        selected, ambiguous, omitted, salvage, drawings, discarded = {}, set(), set(), set(), set(), {}
        field_issues = {}

        def inspect(node, fields, simple_page=None):
            inherited_page = bool(fields[-1].page) if fields else simple_page
            if node.tag == MC_ALTERNATE:
                return alternate(node, inherited_page)

            tag = WORD_TAGS.get(node.tag)
            local_scope = tag in {"p", "fldSimple"}
            if local_scope:
                fields = []
                simple_page = (bool(PAGE_FIELD_COMMAND.match(word_attr(node, "instr") or ""))
                               if tag == "fldSimple" else inherited_page)

            refs = picture_refs(node.tag, node.attrib)
            image = any(not linked and relations.get(key, (None,))[0] for key, linked in refs)
            unresolved = any(linked or not relations.get(key, (None,))[0] for key, linked in refs)
            actual = node.text or ""
            field = tag in {"fldChar", "fldSimple", "instrText"}
            drawing = tag in {"drawing", "pict"}
            unbalanced = False
            if tag == "fldChar":
                kind = word_attr(node, "fldCharType")
                if kind == "begin":
                    fields.append(ComplexField([]))
                elif kind == "end" and fields:
                    fields.pop()
                elif kind == "separate" and fields and fields[-1].page is None:
                    instruction = "".join(fields[-1].instructions)
                    fields[-1] = ComplexField([], bool(PAGE_FIELD_COMMAND.match(instruction)))
                elif kind in {"end", "separate"}:
                    unbalanced = True
            elif tag == "instrText" and fields and fields[-1].page is None:
                fields[-1].instructions.append(actual)

            visible = tag == "t" and bool(actual.strip())
            page = bool(fields[-1].page) if fields else simple_page
            text = visible and page is None
            field_result = visible and page is False
            page_result = visible and page is True
            for child in node:
                content = inspect(child, fields, simple_page)
                image |= content.image
                unresolved |= content.unresolved
                text |= content.text
                field |= content.field
                field_result |= content.field_result
                page_result |= content.page_result
                drawing |= content.drawing
                unbalanced |= content.unbalanced
            if local_scope and (unbalanced or fields):
                unbalanced = True
                field_issues[node] = "域复杂标记未配对，已保留可读文本。"
            return BranchContent(image, unresolved, text, field, field_result, page_result, drawing, unbalanced)

        def alternate(node, inherited_page):
            # A branch cannot close an enclosing field or leave an open field for its siblings.
            branches = []
            for child in node:
                local_fields = []
                content = inspect(child, local_fields)
                branches.append((child, content._replace(unbalanced=content.unbalanced or bool(local_fields))))
            if any(content.unbalanced for _, content in branches):
                field_issues[node] = "兼容分支域深度不平衡，已保留可读文本。"
            elif inherited_page is not None:
                field_issues[node] = "兼容分支位于域内，已按分支本地深度保留可读文本。"

            supported = [b for b in branches if b[0].tag == MC_CHOICE and self.choice_supported[b[0]]]
            choices = [b for b in supported if b[1].image or b[1].readable and not b[1].unresolved]
            fallbacks = [b for b in branches if b[0].tag == MC_FALLBACK]
            if len(choices) > 1 or len(fallbacks) > 1:
                ambiguous.add(node)
            available = choices or [b for b in fallbacks if b[1].image or b[1].readable or b[1].field]
            candidate = available[0] if available else None
            preferred = supported + fallbacks + branches
            visible = next((b for b in preferred if b[1].readable), None)
            if visible and (candidate is None or not candidate[1].readable):
                omitted.add(node)
                candidate = visible
            if candidate is None:
                candidate = next((b for b in supported + fallbacks if b[1].field), None)
            if candidate is None:
                candidate = next((b for b in preferred if b[1].image or b[1].unresolved), None)
                if branches and all(s.drawing and not (s.image or s.unresolved or s.readable or s.field)
                                    for _, s in branches):
                    drawings.add(node)
                else:
                    omitted.add(node)
            if candidate is None:
                return BranchContent(False, False, False, False, False, False, node in drawings, False)

            branch, content = candidate
            selected[node] = branch
            if not (content.readable or content.image):
                missing = [child for child, info in branches if child is not branch and info.unresolved]
                if missing:
                    discarded[node] = missing
                    content = content._replace(unresolved=True)
            if branch.tag == MC_CHOICE and not self.choice_supported[branch]:
                salvage.add(node)
                content = content._replace(image=False)
            if inherited_page is not None:
                # Report local text in the enclosing field's result when summarizing the parent.
                content = content._replace(
                    field_result=content.field_result or (content.text and not inherited_page),
                    page_result=content.page_result or (content.text and inherited_page),
                    text=False,
                )
            return content._replace(unbalanced=False)

        root_fields = []
        inspect(root, root_fields)
        if root_fields:
            field_issues[root] = "段落外的域复杂标记未配对，已保留可读文本。"
        return selected, ambiguous, omitted, salvage, drawings, discarded, field_issues


LAYOUT_TAGS = {"hdr", "ftr", "p", "r", "pPr", "rPr", "pStyle", "rStyle", "jc", "spacing",
               "ind", "tabs", "tab", "rFonts", "sz", "szCs", "lang", "color", "b", "bCs",
               "i", "iCs", "u", "position", "kern", "noProof", "rtl", "snapToGrid",
               "contextualSpacing", "widowControl", "keepNext", "keepLines", "pageBreakBefore",
               "outlineLvl", "textAlignment", "suppressAutoHyphens", "pBdr", "top", "bottom",
               "left", "right", "between", "bar"}
STYLE_NAMES = {"normal", "header", "footer", "default paragraph font", "page number",
               "正文", "页眉", "页脚", "默认段落字体", "页码"}
PAGE_FORMAT_SWITCH = re.escape(chr(92) + "*")
PAGE_FIELD = re.compile(
    rf"\s*(PAGE|NUMPAGES|SECTIONPAGES)(?:\s+{PAGE_FORMAT_SWITCH}\s+MERGEFORMAT)?\s*", re.I)
PAGE_FIELD_COMMAND = re.compile(r"\s*(?:PAGE|NUMPAGES|SECTIONPAGES)(?=\s|\Z)", re.I)
PAGE_VALUE = re.compile(r"\s*(?:[0-9０-９]+|[IVXLCDM]+)?\s*", re.I)
PAGE_TEMPLATE = re.compile(r"(?:第(?:\{PAGE\}|[0-9０-９]+)页"
                           r"(?:共(?:\{(?:NUMPAGES|SECTIONPAGES)\}|[0-9０-９]+)页)?"
                           r"|\{PAGE\}/\{(?:NUMPAGES|SECTIONPAGES)\})")
WORD_DRAWING_NS = ("http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
                   "http://purl.oclc.org/ooxml/drawingml/wordprocessingDrawing",
                   "http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing")
SHAPE_NS = ("http://schemas.microsoft.com/office/word/2010/wordprocessingShape",)
TEXTBOX_WRAPPERS = {
    *(tag for local in ("anchor", "inline", "simplePos", "positionH", "positionV", "posOffset", "align",
                        "extent", "effectExtent", "wrapNone", "wrapSquare", "wrapTopAndBottom",
                        "docPr", "cNvGraphicFramePr", "sizeRelH", "sizeRelV", "pctWidth", "pctHeight")
      for tag in qualified(WORD_DRAWING_NS, local)),
    *(tag for local in ("graphic", "graphicData", "graphicFrameLocks", "xfrm", "off", "ext", "prstGeom",
                        "avLst", "noFill", "solidFill", "srgbClr", "schemeClr", "ln", "prstDash",
                        "effectRef", "fillRef", "fontRef", "lnRef", "spAutoFit")
      for tag in qualified(DRAWING_NS, local)),
    *(tag for local in ("wsp", "cNvSpPr", "spPr", "txbx", "bodyPr", "style") for tag in qualified(SHAPE_NS, local)),
    *(f"{{{VML_NS}}}{local}" for local in ("shape", "textbox", "shapetype", "stroke", "path", "formulas", "f", "fill")),
    f"{{{OFFICE_NS}}}lock",
}


STYLE_FORMAT_TAGS = LAYOUT_TAGS - {"pStyle", "rStyle"}
STYLE_METADATA_TAGS = frozenset(tag for local in (
    "next", "link", "uiPriority", "qFormat", "semiHidden", "unhideWhenUsed", "hidden", "aliases",
    "autoRedefine", "locked", "personal", "personalCompose", "personalReply",
) for tag in qualified(WORD_NS, local))


class StyleSummary(NamedTuple):
    kind: str | None
    name: str
    based_on: str | None
    local_safe: bool
    numbered: bool


def summarize_style(style):
    name, base, local_safe, numbered = "", None, True, False
    for node in style:
        tag = WORD_TAGS.get(node.tag)
        if tag == "name":
            name = (word_attr(node, "val") or "").casefold()
        elif tag == "basedOn":
            base = word_attr(node, "val")
            local_safe &= bool(base)
        elif tag in {"pPr", "rPr"}:
            for item in node.iter():
                property_tag = WORD_TAGS.get(item.tag)
                numbered |= property_tag == "numPr"
                local_safe &= property_tag in STYLE_FORMAT_TAGS
        elif node.tag not in STYLE_METADATA_TAGS:
            local_safe = False
    return StyleSummary(word_attr(style, "type"), name, base, local_safe, numbered)


class WordLayoutStyles:
    def __init__(self, root):
        self.styles, self.defaults, self.safety = {}, {}, {}
        self.document_default_safe = True
        if root is None:
            return
        if WORD_TAGS.get(root.tag) != "styles":
            self.document_default_safe = False
            return
        for node in root:
            if node.tag in qualified(WORD_NS, "docDefaults"):
                self.document_default_safe &= all(WORD_TAGS.get(item.tag) != "numPr" for item in node.iter())
            if WORD_TAGS.get(node.tag) != "style":
                continue
            key, kind = word_attr(node, "styleId"), word_attr(node, "type")
            if key:
                if key in self.styles:
                    raise ValueError("duplicate DOCX style identifier")
                self.styles[key] = summarize_style(node)
            if key and word_attr(node, "default") in {"1", "true", "on"}:
                if kind in self.defaults:
                    self.document_default_safe = False
                self.defaults[kind] = key

    def safe(self, style_id, kind):
        if not self.document_default_safe:
            return False
        key = style_id if style_id is not None else self.defaults.get(kind)
        if key is None:
            return True
        cache_key = (key, kind)
        if cache_key not in self.safety:
            self.safety[cache_key] = self.check_chain(key, kind)
        return self.safety[cache_key]

    def check_chain(self, key, kind):
        seen, named = set(), False
        while key is not None:
            if key in seen or len(seen) >= 32 or key not in self.styles:
                return False
            seen.add(key)
            style = self.styles[key]
            if style.kind != kind or not style.local_safe or style.numbered:
                return False
            named |= style.name in STYLE_NAMES
            key = style.based_on
        return named


def layout_only_story(root, story_kind, styles, branches):
    if WORD_TAGS.get(root.tag) != {"header": "hdr", "footer": "ftr"}[story_kind]:
        return False
    if not all(styles.safe(None, kind) for kind in ("paragraph", "character")):
        return False
    selected, ambiguous, omitted, _, _, _, field_issues = branches
    if field_issues:
        return False
    field = None
    instructions, pieces = [], []

    def page_marker(match):
        pieces.append("{" + match[1].upper() + "}")

    def inspect(node, simple_result=False, in_box=False):
        nonlocal field
        tag = WORD_TAGS.get(node.tag)
        actual = node.text or ""
        if any(key.startswith(tuple("{" + uri + "}" for uri in REL_NS)) or key == f"{{{OFFICE_NS}}}relid"
               for key in node.attrib):
            return False
        if node.tag == f"{{{VML_NS}}}imagedata":
            # Word writes an empty VML placeholder beside the alternate page field.
            return (in_box and not len(node) and not actual.strip() and not (node.tail or "").strip()
                    and all(key == f"{{{OFFICE_NS}}}title" and value == "" for key, value in node.attrib.items()))
        if (node.tail or "").strip() or actual.strip() and tag not in {"t", "instrText"}:
            if node.tag not in qualified(WORD_DRAWING_NS, "posOffset") + qualified(WORD_DRAWING_NS, "align"):
                return False
        if node.tag == MC_ALTERNATE:
            if node in omitted or node in ambiguous or node not in selected or field is not None or simple_result:
                return False
            start = len(pieces)
            expected = None
            for branch in node:
                if branch.tag not in {MC_CHOICE, MC_FALLBACK}:
                    return False
                if not all(inspect(child, in_box=in_box) for child in branch) or field is not None:
                    return False
                branch_text = "".join(pieces[start:])
                del pieces[start:]
                if expected is not None and branch_text != expected:
                    return False
                expected = branch_text
            pieces.append(expected or "")
            return True
        if tag in {"pStyle", "rStyle"}:
            value = word_attr(node, "val")
            if not value or not styles.safe(value, "paragraph" if tag == "pStyle" else "character"):
                return False
        if tag in LAYOUT_TAGS or tag == "txbxContent" or node.tag in TEXTBOX_WRAPPERS:
            return all(inspect(child, simple_result, in_box) for child in node)
        if tag in {"pict", "drawing"}:
            if not any(WORD_TAGS.get(child.tag) == "txbxContent" for child in node.iter()):
                return False
            start = len(pieces)
            return all(inspect(child, simple_result, True) for child in node) and any(
                "{" in piece for piece in pieces[start:])
        if tag == "t" and not len(node):
            if simple_result or field == "result":
                return bool(PAGE_VALUE.fullmatch(actual))
            pieces.append("".join(actual.split()))
            return True
        if tag == "fldSimple" and field is None and not simple_result:
            match = PAGE_FIELD.fullmatch(word_attr(node, "instr") or "")
            if match and all(inspect(child, True, in_box) for child in node):
                page_marker(match)
                return True
        if tag == "instrText" and field == "instruction" and not len(node):
            instructions.append(actual)
            return True
        if tag == "fldChar" and not simple_result and not len(node):
            kind = word_attr(node, "fldCharType")
            if kind == "begin" and field is None:
                instructions.clear()
                field = "instruction"
                return True
            if kind in {"separate", "end"} and field == "instruction":
                match = PAGE_FIELD.fullmatch("".join(instructions))
                if match:
                    page_marker(match)
                    field = "result" if kind == "separate" else None
                    return True
            if kind == "end" and field == "result":
                field = None
                return True
        return False

    if not inspect(root) or field is not None:
        return False
    displayed = "".join(pieces)
    return bool(re.fullmatch(r"(?:\{(?:PAGE|NUMPAGES|SECTIONPAGES)\})*", displayed)
                or PAGE_TEMPLATE.fullmatch(displayed))


SHORT_VIEW = re.compile(r"(?:(?:设计|组件|套件)\s*[0-9一二三四五六七八九十]+\s*)?"
                        r"(?:主视图|后视图|左视图|右视图|俯视图|仰视图|底视图|立体图|"
                        r"展开图|剖视图|组装图|局部放大图|组合状态立体图|使用状态图|使用状态参考图|变化状态图)(?:\s*[0-9]+)?")


def child_word(node, tag):
    return next((child for child in node if WORD_TAGS.get(child.tag) == tag), None)


def grid_value(node, tag, default):
    item = child_word(node, tag) if node is not None else None
    if item is None:
        return default
    raw = word_attr(item, "val") or ""
    return int(raw) if re.fullmatch(r"[0-9]{1,4}", raw) else None


def docx_entries(package, story, root, relations, branches):
    paragraphs, references, tables = [], [], []
    selected, ambiguous, omitted, salvage, drawings, discarded, field_issues = branches
    flags = set()
    paragraph_ids = {}

    def diagnose_discarded(node, paragraph):
        if node.tag == MC_ALTERNATE:
            if node in selected:
                diagnose_discarded(selected[node], paragraph)
            for branch in discarded.get(node, ()):
                diagnose_discarded(branch, paragraph)
            return
        for key, linked in picture_refs(node.tag, node.attrib):
            target, reason = (None, "linked") if linked else relations.get(key, (None, "unresolved_id"))
            if target is None:
                package.diagnose("docx_image_reference_unresolved", story, relationship_id=key[:120],
                                 reason=reason, paragraph=paragraph)
        for child in node:
            diagnose_discarded(child, paragraph)

    def walk(node, paragraph=None, table=None, row=None, cell=None, following=None, text_only=False):
        tag = WORD_TAGS.get(node.tag)
        if node in field_issues:
            package.diagnose("docx_field_structure", story, detail=field_issues[node],
                             paragraph=len(paragraphs) + 1 if tag == "p" else paragraph)
        if node.tag == MC_ALTERNATE:
            if node in ambiguous:
                package.diagnose("docx_alternate_content_ambiguous", story)
            if node in omitted:
                package.diagnose("docx_alternate_content_omitted", story, paragraph=paragraph)
            if node in drawings:
                package.diagnose("docx_alternate_content_drawing", story, paragraph=paragraph)
            if node in selected:
                walk(selected[node], paragraph, table, row, cell, text_only=text_only or node in salvage)
            for branch in discarded.get(node, ()):
                diagnose_discarded(branch, paragraph)
            return
        if tag == "tbl":
            if table is not None:
                table["safe"] = False
            grid = child_word(node, "tblGrid")
            columns = (sum(WORD_TAGS.get(c.tag) == "gridCol" for c in grid) if grid is not None else None)
            table = {"number": len(tables) + 1, "safe": table is None, "columns": columns,
                     "rows": [], "following": following, "pictures": 0}
            tables.append(table)
            row = cell = None
        if tag == "tr" and table is not None:
            props = child_word(node, "trPr")
            before = grid_value(props, "gridBefore", 0)
            after = grid_value(props, "gridAfter", 0)
            table["safe"] &= before == after == 0
            row = {"number": len(table["rows"]) + 1, "width": before, "cells": {}}
            table["rows"].append(row)
            cell = None
        if tag == "tc" and table is not None and row is not None:
            props = child_word(node, "tcPr")
            span = grid_value(props, "gridSpan", 1)
            merges = props is not None and any(WORD_TAGS.get(p.tag) in {"hMerge", "vMerge"} for p in props)
            table["safe"] &= span == 1 and not merges
            column = row["width"] + 1 if row["width"] is not None else None
            cell = {"node": node, "column": column, "paragraphs": [], "pictures": 0}
            if column is not None:
                row["cells"][column] = cell
            width = row["width"]
            row["width"] = width + span if width is not None and span else None
        if tag == "p":
            paragraph = len(paragraphs) + 1
            paragraphs.append({"chunks": [], "cell": cell["node"] if cell else None})
            paragraph_ids[node] = paragraph
            if cell:
                cell["paragraphs"].append(paragraph)
        if tag in {"tbl", "txbxContent", "altChunk", "ins", "del", "object"}:
            flags.add(tag)
        if node.tag in qualified(("http://schemas.openxmlformats.org/officeDocument/2006/math",
                                  "http://purl.oclc.org/ooxml/officeDocument/math"), "oMath"):
            flags.add("formula")
        if paragraph is not None:
            chunks = paragraphs[paragraph - 1]["chunks"]
            if tag == "t":
                chunks.append(node.text or "")
            elif tag == "tab":
                chunks.append("\t")
            elif tag in {"br", "cr"}:
                chunks.append("\n")
        refs = picture_refs(node.tag, node.attrib)
        if refs and table:
            table["pictures"] += 1
            if cell:
                cell["pictures"] += 1
        embedded = (not text_only and node.tag in BLIP_TAGS
                    and any(not linked and relations.get(key, (None,))[0] for key, linked in refs))
        for key, linked in refs:
            if linked:
                target, reason = None, "linked"
            elif text_only:
                target, reason = None, "unsupported_choice"
            else:
                target, reason = relations.get(key, (None, "unresolved_id"))
            if target is None:
                details = {"embedded_available": True} if linked and embedded else {}
                package.diagnose("docx_image_reference_unresolved", story,
                                 relationship_id=key[:120], reason=reason, paragraph=paragraph, **details)
            else:
                references.append((target, paragraph, table, row, cell))
        for i, child in enumerate(node):
            walk(child, paragraph, table, row, cell, node[i + 1] if i + 1 < len(node) else None, text_only)

    walk(root)
    texts = ["".join(item["chunks"]) for item in paragraphs]
    clean_texts = [text.strip() for text in texts]
    cells = [item["cell"] for item in paragraphs]
    adjacent = []
    for order in (range(len(texts)), range(len(texts) - 1, -1, -1)):
        closest, side = {}, [None] * len(texts)
        for index in order:
            cell_id = cells[index]
            side[index] = closest.get(cell_id)
            if clean_texts[index]:
                closest[cell_id] = index
        adjacent.append(side)

    def view_name(n):
        return n is not None and len(clean_texts[n - 1]) <= 28 and bool(SHORT_VIEW.fullmatch(clean_texts[n - 1]))

    for table in tables:
        widths = {row["width"] for row in table["rows"]}
        table["safe"] &= bool(widths) and len(widths) == 1 and None not in widths and 0 not in widths
        table["safe"] &= table["columns"] is None or widths == {table["columns"]}
        after = paragraph_ids.get(table["following"])
        table["after_title"] = after if table["safe"] and table["pictures"] == 1 and view_name(after) else None
        for row in table["rows"]:
            for cell in row["cells"].values():
                names = [n for n in cell["paragraphs"] if clean_texts[n - 1]]
                cell["title"] = names[0] if not cell["pictures"] and len(names) == 1 and view_name(names[0]) else None

    def anchored_reference(name, paragraph, table, row, cell):
        if table is None:
            return name, paragraph, None
        row_number = row["number"] if row else None
        column = cell["column"] if cell else None
        below = None
        if (table["safe"] and row_number is not None and row_number < len(table["rows"])
                and column is not None and cell["pictures"] == 1):
            following_cell = table["rows"][row_number]["cells"].get(column)
            if following_cell is not None:
                below = following_cell["title"]
        after = table["after_title"] if row_number and column else None
        if below is not None and after is not None:
            left = "".join(clean_texts[below - 1].split())
            right = "".join(clean_texts[after - 1].split())
            if left != right:
                below = after = None
        return name, paragraph, {"number": table["number"], "row": row_number, "column": column,
                                 "below_paragraph": below, "after_table_paragraph": after}

    located = [anchored_reference(*reference) for reference in references]
    return texts, located, clean_texts, adjacent, flags


def docx_context(paragraph, texts, adjacent):
    index = paragraph - 1
    indices = (adjacent[0][index], index, adjacent[1][index])
    snippets = [texts[i] if i is not None else "" for i in indices]
    # Reserve room for each available segment, then use the remainder on the
    # current paragraph first and the nearest edges of its neighboring text.
    available = sum(bool(text) for text in snippets)
    share = MAX_DOCX_CONTEXT // max(1, available)
    sizes = [min(len(text), share) for text in snippets]
    remaining = MAX_DOCX_CONTEXT - sum(sizes)
    for i in (1, 0, 2):
        extra = min(len(snippets[i]) - sizes[i], remaining)
        sizes[i] += extra
        remaining -= extra
    return [{"paragraph": i + 1, "text": text[-size:] if slot == 0 and size else text[:size],
             "truncated": size < len(text)}
            for slot, (i, text, size) in enumerate(zip(indices, snippets, sizes)) if i is not None]


def extract_docx(raw, budget, append, append_image, warnings, notices, media_digests=None):
    directory = check_docx_directory(raw)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        package = DocxPackage(raw, archive, directory)
        if DOCX_BODY not in package.members:
            raise ValueError("DOCX has no main document part")
        stories = [DOCX_BODY, *(name for name in package.members if DOCX_STORY.fullmatch(name))]
        media = sorted(name for name in package.members if DOCX_MEDIA.fullmatch(name))
        relationships = package.relationships(stories, set(media))
        styles_name = "word/styles.xml"
        styles = WordLayoutStyles(package.xml(styles_name) if styles_name in package.members else None)
        substantive, layout = [], []
        hints = {name: {"story_hints": [], "anchor_count": 0, "anchors": []} for name in media}
        for story in stories:
            root = package.xml(story)
            body = story == DOCX_BODY
            relations = relationships.get(story, {})
            branches = package.branches(root, relations)
            if not body:
                kind = DOCX_STORY.fullmatch(story)[1]
                is_layout = kind in {"header", "footer"} and layout_only_story(root, kind, styles, branches)
                destination = layout if is_layout else substantive
                destination.append(story)
            texts, refs, clean_texts, adjacent, flags = docx_entries(package, story, root, relations, branches)
            if body:
                for n, text in enumerate(texts, 1):
                    append(text, f"paragraph:{n}", paragraph=n, page=None, kind="paragraph", mapping="xml-order")
                    append("\n", f"separator:{n}", kind="separator")
                if "tbl" in flags:
                    notices.append({"code": "tables_flattened", "detail": "表格按 XML 段落取文，行列关系需核原件。"})
                if flags & {"altChunk", "ins", "del", "txbxContent"}:
                    warnings.append({"code": "complex_docx_content", "detail": "含修订、文本框或外部块；需核原件。"})
                if flags & {"formula", "object"}:
                    warnings.append({"code": "formula_or_object", "detail": "含公式或嵌入对象，需核原件。"})
            for name, paragraph, table_position in refs:
                image = hints[name]
                if not image["story_hints"] or image["story_hints"][-1] != story:
                    image["story_hints"].append(story)
                image["anchor_count"] += 1
                if len(image["anchors"]) < MAX_DOCX_ANCHORS:
                    image["anchors"].append({
                        "story": story, "paragraph": paragraph, "in_table": table_position is not None,
                        **({"table": table_position} if table_position is not None else {}),
                        "entry_id": f"paragraph:{paragraph}" if body and paragraph is not None else None,
                        "context": docx_context(paragraph, clean_texts, adjacent) if paragraph is not None else [],
                    })
        if layout:
            notices.append({"code": "docx_headers_footers_omitted", "parts": layout,
                            "detail": "纯版式或空白页眉页脚未并入正文。"})
        if substantive:
            warnings.append({"code": "additional_docx_parts", "parts": substantive,
                             "detail": "含内容或结构待核的附属部件未并入正文。"})
        if package.omitted_diagnostics:
            package.diagnostics.append({"code": "docx_diagnostics_truncated",
                                        "omitted_count": package.omitted_diagnostics})
        warnings.extend(package.diagnostics)
        for n, name in enumerate(media, 1):
            ext = PurePosixPath(name).suffix.lower()
            if ext not in DOCX_IMAGE_SUFFIXES:
                ext = ".bin"
            size = package.members[name].file_size
            budget.check_image(size)
            path = f"media/docx-image-{n:03d}{ext}"
            chunks = package.chunks(name, budget.options["max_image_bytes"] - budget.image_bytes)
            if media_digests is None:
                append_image(path, b"".join(chunks), None, original_member=name, **hints[name])
            else:
                digest = hashlib.sha256()
                for chunk in chunks:
                    digest.update(chunk)
                media_digests[path] = digest.hexdigest()
                append_image(path, None, None, size=size, original_member=name, **hints[name])
    notices.append({"code": "docx_page_mapping_unavailable",
                    "detail": "正文段号按 XML 顺序；图片锚点只供回原件定位。"})


def label_entries(text, *, bounded=True):
    """Keep the earliest blank-line offset consumed by the historical label rule."""
    start, pending = 0, 0
    while start < len(text):
        newline = text.find("\n", start)
        end = newline if newline >= 0 else len(text)
        match = PARA_LABEL.match(text, start, end)
        if match:
            label = match[1]
            if bounded:
                length_check(len(label), MAX_LABEL_CHARS, "paragraph label length")
            yield {"id": "label:" + str(pending), "kind": "paragraph_candidate",
                   "label": label, "start": pending, "end": match.end(), "mapping": "unconfirmed"}
            pending = end + 1
        elif text[start:end].strip():
            pending = end + 1
        if newline < 0:
            break
        start = end + 1


def bounded_canonical(value, limit, label, newline=False):
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    output = bytearray()
    reserve = int(newline)
    for part in encoder.iterencode(value):
        length_check(len(output) + len(part) + reserve, limit, label)
        chunk = part.encode("utf-8")
        length_check(len(output) + len(chunk) + reserve, limit, label)
        output.extend(chunk)
    if newline:
        output.append(10)
    return bytes(output)


def extract(path, options, raw, converter, adapter, *, media_digests=None):
    text_parts, entries, media, warnings, notices = [], [], [], [], []
    budget = OutputBudget(options)
    cursor = 0

    def append(text, identifier, **location):
        nonlocal cursor
        budget.add_text(text)
        entries.append({"id": identifier, "start": cursor, "end": cursor + len(text), **location})
        text_parts.append(text)
        cursor += len(text)

    def append_image(name, data, page, *, size=None, **extra):
        budget.add_image(len(data) if size is None else size)
        media.append({"path": name, "data": data, "page": page, "figure": None,
                      "viewed": False, "identity_confirmed": False, **extra})

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        name = converter["adapter"]
        extractors = {"pypdf": extract_pypdf, "pymupdf": extract_pymupdf, "pypdfium2": extract_pypdfium2}
        if not raw.startswith(b"%PDF-") or not raw.rstrip(b"\x00\t\n\f\r ").endswith(b"%%EOF"):
            raise ValueError("damaged or invalid PDF header/trailer")
        with closing(extractors[name](adapter, raw, options, budget)) as pages:
            for page_number, (page_text, images) in enumerate(pages, 1):
                append(page_text, f"page:{page_number}", page=page_number, kind="page", mapping="extractor")
                if not page_text.strip() or len(page_text.strip()) < options["min_page_chars"]:
                    warnings.append({"code": "low_text_page", "page": page_number,
                                     "detail": "可能是扫描页、附图页或空页；需查看原页，必要时OCR"})
                try:
                    for image_index, (extension, data) in enumerate(images, 1):
                        if extension not in {".png", ".jpg", ".jpeg", ".jp2", ".tif", ".tiff", ".jbig2", ".jb2"}:
                            extension = ".bin"
                        append_image(f"media/page-{page_number:04d}-image-{image_index:03d}{extension}", data, page_number)
                except (ExtractionLimit, MemoryError):
                    raise
                except Exception as exc:
                    if exc.__class__.__name__ in {"LimitReachedError", "DecompressionBombError"}:
                        raise ExtractionLimit(str(exc)) from exc
                    warnings.append({"code": "image_extraction_incomplete", "page": page_number, "detail": str(exc)})
                append("\f\n", f"separator:{page_number}", kind="separator")
        notices.append({"code": "pdf_layout_unverified", "detail": "页级定位已建立；公式、表格、阅读顺序和矢量附图仍需核对原版。嵌入图片数量不等于专利附图数量。"})
        detail = {
            "pypdf": "内容流检查编码及解码长度，简单 Flate 流有限额预解压。旧库多重滤镜及原生图像解码前不一定可取得解码长度。",
            "pymupdf": "原生 API 无法在解压前查询输出字节数；检查页流的编码和实际解码长度、提取文字与图像限额，不等同于进程内存配额。",
            "pypdfium2": "原生 API 不公开页内容流解压前长度；限制文字和图像输出，图像保留原始编码流（不等同于可查看图件）。",
        }[name]
        notices.append({"code": "pdf_native_stream_limits", "detail": detail})
    elif suffix == ".docx":
        extract_docx(raw, budget, append, append_image, warnings, notices, media_digests)
    else:
        text = raw.decode("utf-8-sig")
        append(text, "document", kind="document", mapping="byte-decoding")
    text = "".join(text_parts)
    if "\ufffd" in text or "\x00" in text:
        warnings.append({"code": "suspicious_characters", "detail": "含替换字符或NUL，需核查编码/OCR"})
    if not text.strip():
        warnings.append({"code": "empty_text", "detail": "未取得可读正文；不能据此完成阅读"})
    mentions = sorted(set(re.findall(r"(?:图\s*|Fig(?:ure)?\.?\s*)(\d+[A-Za-z]?)", text, re.I)))
    if mentions:
        notices.append({"code": "figure_identity_unmapped", "figures": mentions,
                         "detail": "正文出现这些图号；尚未确认与原图对应，不自动认定缺图"})
    for count, entry in enumerate(label_entries(text, bounded=suffix == ".docx"), 1):
        if suffix == ".docx":
            length_check(count, MAX_LABELS, "paragraph label count")
        entries.append(entry)
    return text, entries, media, warnings, notices


def original_digest(source):
    from reader_tools import FileReader
    return FileReader().digest(source)


def docx_image_index(images):
    return [{"path": image["path"], "story_hints": image["story_hints"],
             "anchors": [{key: anchor[key] for key in ("paragraph", "entry_id", "in_table")}
                         for anchor in image["anchors"]]} for image in images]


DOCX_WARNINGS = {
    "complex_docx_content": {"detail"}, "formula_or_object": {"detail"},
    "additional_docx_parts": {"parts", "detail"}, "suspicious_characters": {"detail"},
    "empty_text": {"detail"}, "docx_alternate_content_ambiguous": {"part"},
    "docx_alternate_content_omitted": {"part", "paragraph"},
    "docx_alternate_content_drawing": {"part", "paragraph"},
    "docx_field_structure": {"part", "paragraph", "detail"},
    "docx_image_reference_unresolved": {"part", "relationship_id", "reason", "paragraph"},
    "docx_diagnostics_truncated": {"omitted_count"},
}
DOCX_NOTICES = {
    "tables_flattened": {"detail"}, "docx_page_mapping_unavailable": {"detail"},
    "docx_headers_footers_omitted": {"parts", "detail"}, "figure_identity_unmapped": {"figures", "detail"},
}


def is_story(part):
    return isinstance(part, str) and (part == DOCX_BODY or bool(DOCX_STORY.fullmatch(part)))


def positive_docx_index(value):
    return type(value) is int and 1 <= value <= MAX_DOCX_PARAGRAPHS


def validate_docx_diagnostics(meta):
    for field, shapes in (("warnings", DOCX_WARNINGS), ("notices", DOCX_NOTICES)):
        items = meta[field]
        if not isinstance(items, list) or len(items) > MAX_DOCX_DIAGNOSTICS + len(shapes):
            raise ValueError("invalid DOCX diagnostic list")
        for diagnostic in items:
            if not isinstance(diagnostic, dict) or diagnostic.get("code") not in shapes:
                raise ValueError("invalid DOCX diagnostic category")
            code = diagnostic["code"]
            extra = set()
            if code == "docx_image_reference_unresolved" and "embedded_available" in diagnostic:
                if diagnostic["embedded_available"] is not True or diagnostic["reason"] != "linked":
                    raise ValueError("invalid embedded-image diagnostic")
                extra.add("embedded_available")
            if set(diagnostic) != shapes[code] | {"code"} | extra:
                raise ValueError("invalid DOCX diagnostic fields")
            if "detail" in diagnostic and (not isinstance(diagnostic["detail"], str) or not diagnostic["detail"]):
                raise ValueError("invalid DOCX diagnostic detail")
            if "part" in diagnostic and not is_story(diagnostic["part"]):
                raise ValueError("invalid DOCX diagnostic story")
            if diagnostic.get("paragraph") is not None and not positive_docx_index(diagnostic["paragraph"]):
                raise ValueError("invalid DOCX diagnostic paragraph")
            if "parts" in diagnostic:
                parts = diagnostic["parts"]
                if (not isinstance(parts, list) or not parts or len(parts) > MAX_DOCX_MEMBERS
                        or any(not is_story(part) or part == DOCX_BODY for part in parts)
                        or len(set(parts)) != len(parts)):
                    raise ValueError("invalid DOCX diagnostic part list")
                if code == "docx_headers_footers_omitted" and any(
                        DOCX_STORY.fullmatch(part)[1] not in {"header", "footer"} for part in parts):
                    raise ValueError("invalid DOCX layout-only diagnostic")
            if "figures" in diagnostic:
                figures = diagnostic["figures"]
                if (not isinstance(figures, list) or not figures
                        or any(not isinstance(figure, str) or not re.fullmatch(r"\d+[A-Za-z]?", figure)
                               for figure in figures) or sorted(set(figures)) != figures):
                    raise ValueError("invalid DOCX figure mentions")
            if "reason" in diagnostic and (diagnostic["reason"] not in {
                    "linked", "external", "missing_or_non_media", "unresolved_id", "unsupported_choice"}
                    or not isinstance(diagnostic["relationship_id"], str)
                    or len(diagnostic["relationship_id"]) > 120):
                raise ValueError("invalid DOCX relationship diagnostic")
            if "omitted_count" in diagnostic and (type(diagnostic["omitted_count"]) is not int
                                                  or not 0 < diagnostic["omitted_count"] <= MAX_DOCX_NODES):
                raise ValueError("invalid DOCX diagnostic overflow count")


def validate_docx_text(meta, locator, text, *, legacy=False):
    if (type(meta["text_chars"]) is not int or meta["text_chars"] != len(text)
            or digest_bytes(text.encode("utf-8")) != locator["text_sha256"]):
        raise ValueError("invalid DOCX text length or fingerprint")
    entries = locator["entries"]
    if not isinstance(entries, list) or (not legacy and len(entries) > 2 * MAX_DOCX_PARAGRAPHS + MAX_LABELS):
        raise ValueError("invalid DOCX locator entries")
    cursor, number, needs_separator = 0, 0, False
    body = {}
    labels = iter(label_entries(text, bounded=not legacy))
    reading_labels = False
    for entry in entries:
        kind = entry["kind"]
        start, end = entry["start"], entry["end"]
        if type(start) is not int or type(end) is not int or not 0 <= start <= end <= len(text):
            raise ValueError("invalid DOCX locator interval")
        if kind == "paragraph_candidate":
            if entry != next(labels, None):
                raise ValueError("invalid DOCX candidate paragraph label")
            reading_labels = True
            continue
        if reading_labels or start != cursor:
            raise ValueError("invalid DOCX physical paragraph order")
        if kind == "paragraph" and not needs_separator:
            number += 1
            expected = {"id": f"paragraph:{number}", "start": start, "end": end, "paragraph": number,
                        "page": None, "kind": "paragraph", "mapping": "xml-order"}
            body[number] = text[start:end].strip()
            needs_separator = True
        elif kind == "separator" and needs_separator and text[start:end] == "\n":
            expected = {"id": f"separator:{number}", "start": start, "end": end, "kind": "separator"}
            needs_separator = False
        else:
            raise ValueError("invalid DOCX paragraph separator")
        if entry != expected or kind == "paragraph" and type(entry["paragraph"]) is not int:
            raise ValueError("invalid DOCX paragraph entry")
        cursor = end
    if (needs_separator or cursor != len(text) or next(labels, None) is not None
            or not legacy and number > MAX_DOCX_PARAGRAPHS):
        raise ValueError("incomplete DOCX locator")
    return body



def validate_legacy_docx_cache(meta, locator, text):
    required = {"kind", "identity", "files", "warnings", "images", "text_chars", "note"}
    if (not required <= set(meta) <= required | {"notices"} or meta["note"] != CACHE_NOTE
            or set(locator) != {"schema_version", "source_sha256", "text_sha256", "converter", "entries", "note"}
            or locator["converter"] != LEGACY_DOCX_CONVERTER or type(locator["schema_version"]) is not int
            or locator["schema_version"] != 1 or locator["note"] != LOCATOR_NOTE
            or locator["source_sha256"] != meta["identity"]["source_sha256"]
            or locator["text_sha256"] != meta["files"]["text.txt"]):
        raise ValueError("invalid or mixed-generation legacy DOCX cache")
    for image in meta["images"]:
        if (set(image) != {"path", "page", "figure", "viewed", "identity_confirmed", "original_member"}
                or image["page"] is not None or image["figure"] is not None
                or image["viewed"] is not False or image["identity_confirmed"] is not False
                or not isinstance(image["original_member"], str)
                or not image["original_member"].startswith("word/media/")):
            raise ValueError("invalid legacy DOCX image state")
    # Early readers also placed layout notices in warnings.
    old_codes = {"additional_docx_parts": {"parts"}, "complex_docx_content": set(),
                 "formula_or_object": set(), "suspicious_characters": set(), "empty_text": set(),
                 "tables_flattened": set(), "docx_page_mapping_unavailable": set(),
                 "figure_identity_unmapped": {"figures"}}
    for name in ("warnings", "notices"):
        items = meta.get(name, [])
        if not isinstance(items, list):
            raise ValueError("invalid legacy DOCX diagnostics")
        for entry in items:
            required = old_codes.get(entry["code"])
            if (required is None or not required | {"code"} <= set(entry) <= required | {"code", "detail"}
                    or ("detail" in entry and not isinstance(entry["detail"], str))
                    or any(not isinstance(entry[key], list) or
                           any(not isinstance(item, str) for item in entry[key]) for key in required)):
                raise ValueError("invalid or mixed-generation legacy DOCX diagnostics")
    validate_docx_text(meta, locator, text, legacy=True)



def validate_docx_cache(meta, locator, text=None):
    images, options = meta["images"], meta["identity"]["options"]
    invalid = "invalid DOCX cache image metadata or locator"
    current = meta["identity"]["converter"] == DOCX_CONVERTER
    body_text = {}
    if current:
        if (set(meta) != {"kind", "identity", "files", "warnings", "notices", "images", "text_chars",
                          "note", "metadata_sha256"} or meta["note"] != CACHE_NOTE
                or meta["metadata_sha256"] != docx_metadata_digest(meta)):
            raise ValueError("invalid DOCX metadata binding")
        validate_docx_diagnostics(meta)
        body_text = validate_docx_text(meta, locator, text)
    if (locator["converter"] != meta["identity"]["converter"] or type(locator["schema_version"]) is not int
            or locator["schema_version"] != 1
            or locator["source_sha256"] != meta["identity"]["source_sha256"]
            or locator["text_sha256"] != meta["files"]["text.txt"]
            or len(images) > min(MAX_IMAGES, options["max_images"])):
        raise ValueError(invalid)
    body_ids = {entry["paragraph"]: entry["id"] for entry in locator["entries"]
                if entry["kind"] == "paragraph" and entry["page"] is None}
    total_refs, members = 0, set()
    for ordinal, image in enumerate(images, 1):
        if not isinstance(image, dict) or set(image) != {
                "path", "page", "figure", "viewed", "identity_confirmed", "original_member",
                "story_hints", "anchor_count", "anchors"}:
            raise ValueError(invalid)
        name = image["original_member"]
        if (not isinstance(name, str) or not DOCX_MEDIA.fullmatch(name)
                or unsafe_docx_name(name) or name.casefold() in members):
            raise ValueError(invalid)
        members.add(name.casefold())
        ext = PurePosixPath(name).suffix.lower()
        expected = f"media/docx-image-{ordinal:03d}" + (ext if ext in DOCX_IMAGE_SUFFIXES else ".bin")
        if (image["path"] != expected or image["page"] is not None or image["figure"] is not None
                or image["viewed"] is not False or image["identity_confirmed"] is not False):
            raise ValueError(invalid)
        count, anchors, stories = image["anchor_count"], image["anchors"], image["story_hints"]
        if (type(count) is not int or not 0 <= count <= MAX_DOCX_REFERENCES
                or not isinstance(anchors, list) or len(anchors) != min(count, MAX_DOCX_ANCHORS)
                or not isinstance(stories, list) or bool(stories) != bool(count) or len(stories) > count
                or any(not isinstance(story, str) or
                       (story != DOCX_BODY and not DOCX_STORY.fullmatch(story)) for story in stories)
                or len(set(stories)) != len(stories)):
            raise ValueError(invalid)
        total_refs += count
        observed = []
        for anchor in anchors:
            keys = {"story", "paragraph", "in_table", "entry_id", "context"}
            if current and isinstance(anchor, dict) and anchor.get("in_table") is True:
                keys.add("table")
            if not isinstance(anchor, dict) or set(anchor) != keys:
                raise ValueError(invalid)
            story, n, context = anchor["story"], anchor["paragraph"], anchor["context"]
            if (story not in stories or type(anchor["in_table"]) is not bool or not isinstance(context, list)
                    or len(context) > 3 or (n is None and context)
                    or (n is not None and (type(n) is not int or not 1 <= n <= MAX_DOCX_PARAGRAPHS))):
                raise ValueError(invalid)
            if current and anchor["in_table"]:
                position = anchor["table"]
                if (not isinstance(position, dict) or set(position) != {
                        "number", "row", "column", "below_paragraph", "after_table_paragraph"}
                        or not positive_docx_index(position["number"])
                        or any(v is not None and not positive_docx_index(v) for v in position.values())
                        or (not position["row"] or not position["column"]) and
                            (position["below_paragraph"] is not None or position["after_table_paragraph"] is not None)):
                    raise ValueError(invalid)
                if story == DOCX_BODY:
                    for key in ("below_paragraph", "after_table_paragraph"):
                        if position[key] is not None and (
                                position[key] not in body_text or not SHORT_VIEW.fullmatch(body_text[position[key]])):
                            raise ValueError(invalid)
            if not observed or observed[-1] != story:
                observed.append(story)
            entry = f"paragraph:{n}" if story == DOCX_BODY and n is not None else None
            if anchor["entry_id"] != entry or entry is not None and body_ids.get(n) != entry:
                raise ValueError(invalid)
            positions, length = [], 0
            for segment in context:
                if (not isinstance(segment, dict) or set(segment) != {"paragraph", "text", "truncated"}
                        or type(segment["paragraph"]) is not int
                        or not 1 <= segment["paragraph"] <= MAX_DOCX_PARAGRAPHS
                        or story == DOCX_BODY and segment["paragraph"] not in body_ids
                        or not isinstance(segment["text"], str) or type(segment["truncated"]) is not bool):
                    raise ValueError(invalid)
                if current and story == DOCX_BODY:
                    original = body_text[segment["paragraph"]]
                    excerpt = segment["text"]
                    previous = segment["paragraph"] < n
                    if ((not original.endswith(excerpt) if previous else not original.startswith(excerpt))
                            or segment["truncated"] != (len(excerpt) < len(original))):
                        raise ValueError("DOCX context does not match cached text")
                length += len(segment["text"])
                positions.append(segment["paragraph"])
            if (n is not None and n not in positions or positions != sorted(set(positions))
                    or sum(p < n for p in positions) > 1 or sum(p > n for p in positions) > 1
                    or length > MAX_DOCX_CONTEXT):
                raise ValueError(invalid)
        if (observed != stories[:len(observed)] or count <= MAX_DOCX_ANCHORS and observed != stories
                or len(stories) - len(observed) > count - len(anchors)):
            raise ValueError(invalid)
    if (total_refs > MAX_DOCX_REFERENCES or docx_image_index(images) != locator["image_anchors"]
            or digest_bytes(bounded_canonical(images, MAX_MANIFEST_BYTES, "manifest.json")
                            if current else canonical(images)) != locator["image_metadata_sha256"]):
        raise ValueError(invalid)


def bounded_bytes(path, limit):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    length_check(len(data), limit, path.name)
    return data


def bounded_json(path, limit):
    return json.loads(bounded_bytes(path, limit))


CACHE_NOTE = "预检仅产生候选缺口；未执行OCR、看图、全文理解或专利身份核验。"
LOCATOR_NOTE = "页码是PDF物理页（从1起）；DOCX段号为提取顺序。未自动建立官方权项/段落/图号关系。"
UTF8_CONVERTER = {"engine": ENGINE, "adapter": "utf8", "version": "1",
                  "normalization": "bom-only-preserve-newlines-v1"}


def verify_converter(converter):
    if not isinstance(converter, dict) or set(converter) != {"engine", "adapter", "version", "normalization"}:
        raise ValueError("unknown cache converter")
    if converter in RETIRED_DOCX_CONVERTERS:
        raise ValueError(DOCX_REFRESH)
    if converter in (LEGACY_DOCX_CONVERTER, DOCX_CONVERTER, UTF8_CONVERTER):
        return
    adapter = converter["adapter"]
    if adapter not in PREFLIGHT_BACKENDS:
        raise ValueError("unknown cache converter")
    if adapter == "pypdfium2" and converter["engine"] != ENGINE + PDFIUM_XREF_REVISION:
        raise ValueError("legacy PDFium cache predates cross-reference validation; run preflight again")
    engine = ENGINE + PDFIUM_XREF_REVISION if adapter == "pypdfium2" else ENGINE
    if (converter["engine"] != engine or converter["normalization"] != "page-text-formfeed-v1"
            or not isinstance(converter["version"], str) or not 0 < len(converter["version"]) <= 512):
        raise ValueError("unknown cache converter")


def validate_cache_identity(identity):
    if not isinstance(identity, dict) or set(identity) != {"source_sha256", "converter", "options"}:
        raise ValueError("invalid cache identity")
    if not isinstance(identity["source_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", identity["source_sha256"]):
        raise ValueError("invalid cache source hash")
    verify_converter(identity["converter"])
    limits = {"max_pages": MAX_PDF_PAGES, "min_page_chars": None, "max_page_stream_bytes": MAX_STREAM_BYTES,
              "max_text_bytes": MAX_TEXT_BYTES, "max_images": MAX_IMAGES, "max_image_bytes": MAX_IMAGE_BYTES}
    options = identity["options"]
    if (not isinstance(options, dict) or set(options) != set(limits)
            or any(type(options[k]) is not int or (not 0 <= options[k] if v is None
                                                   else not 0 < options[k] <= v) for k, v in limits.items())):
        raise ValueError("invalid cache limits")


def read_material_manifest(manifest, identity):
    if identity is not None:
        validate_cache_identity(identity)
        limit = MAX_MANIFEST_BYTES if identity["converter"] == DOCX_CONVERTER else MAX_LEGACY_MANIFEST_BYTES
        return bounded_json(manifest, limit)
    try:
        return bounded_json(manifest, MAX_MANIFEST_BYTES)
    except ExtractionLimit:
        # Historical writers emitted canonical JSON with files and identity first.
        with manifest.open("rb") as stream:
            prefix = stream.read(128 * 1024).decode("utf-8", errors="replace")
        match = re.match(r'\{"files":\{[^{}]*\},"identity":', prefix)
        if match is None:
            raise
        legacy, _ = json.JSONDecoder().raw_decode(prefix, match.end())
        validate_cache_identity(legacy)
        if legacy["converter"] == DOCX_CONVERTER or manifest.parent.name != fingerprint(legacy):
            raise
        meta = bounded_json(manifest, MAX_LEGACY_MANIFEST_BYTES)
        if meta["identity"] != legacy:
            raise ValueError("cache identity changed during verification")
        return meta


def docx_metadata_digest(meta):
    body = {key: value for key, value in meta.items() if key != "metadata_sha256"}
    return digest_bytes(bounded_canonical(body, MAX_MANIFEST_BYTES, "manifest.json"))


def extracted_payload(path, raw, identity, adapter, *, digest_only=False):
    converter, options = identity["converter"], identity["options"]
    media_digests = {} if digest_only else None
    extra = {"media_digests": media_digests} if digest_only else {}
    try:
        text, entries, media, warnings, notices = extract(path, options, raw, converter, adapter, **extra)
    except (ValueError, OSError):
        raise
    except Exception as exc:
        raise ValueError(f"{converter['adapter']} could not extract source: {exc}") from exc
    text_bytes = text.encode("utf-8")
    mapping = {"schema_version": 1, "source_sha256": identity["source_sha256"],
               "text_sha256": digest_bytes(text_bytes), "converter": converter,
               "entries": entries, "note": LOCATOR_NOTE}
    blobs = {"text.txt": text_bytes}
    images = []
    for image in media:
        if not digest_only:
            blobs[image["path"]] = image["data"]
        images.append({k: v for k, v in image.items() if k != "data"})
    current = converter == DOCX_CONVERTER
    if current:
        mapping["image_anchors"] = docx_image_index(images)
        mapping["image_metadata_sha256"] = digest_bytes(
            bounded_canonical(images, MAX_MANIFEST_BYTES, "manifest.json"))
        locator_bytes = bounded_canonical(mapping, MAX_DOCX_LOCATOR_BYTES, "locator.json", newline=True)
    else:
        locator_bytes = canonical(mapping) + b"\n"
    blobs["locator.json"] = locator_bytes
    files = {name: digest_bytes(content) for name, content in blobs.items()}
    if media_digests is not None:
        files.update(media_digests)
    meta = {"kind": "material_cache", "identity": identity, "files": files,
            "warnings": warnings, "notices": notices, "images": images, "text_chars": len(text),
            "note": CACHE_NOTE}
    if current:
        meta["metadata_sha256"] = docx_metadata_digest(meta)
        if digest_only:
            return meta, {}
        validate_docx_cache(meta, mapping, text)
        manifest = bounded_canonical(meta, MAX_MANIFEST_BYTES, "manifest.json", newline=True)
    else:
        manifest = canonical(meta) + b"\n"
    blobs["manifest.json"] = manifest
    return meta, blobs


def read_original(source):
    with source.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        length_check(size, MAX_BYTES, "128 MiB input")
        raw = stream.read(size + 1)
    if len(raw) != size:
        raise ValueError("source changed during preflight; no new result published")
    return raw


def verify_material_cache(target, identity=None, *, source_raw=None, sources=None, verified_payload=None):
    """Verify the exact file set before exposing any cache content."""
    try:
        target = Path(target)
        reject_reparse_ancestors(target)
        manifest = target / "manifest.json"
        if not target.is_dir() or is_reparse(manifest) or not manifest.is_file():
            raise ValueError("cache directory or manifest unavailable or redirected")
        meta = read_material_manifest(manifest, identity)
        if (meta["kind"] != "material_cache" or
                identity is not None and meta["identity"] != identity or
                target.name != fingerprint(meta["identity"])):
            raise ValueError("cache identity mismatch")
        cache_identity = meta["identity"]
        validate_cache_identity(cache_identity)
        converter = cache_identity["converter"]
        current_docx = converter == DOCX_CONVERTER
        legacy_docx = converter == LEGACY_DOCX_CONVERTER
        if sources is not None:
            if legacy_docx:
                raise ValueError(DOCX_REFRESH)
            suffixes = ({".docx"} if converter["adapter"] == "stdlib-docx" else
                        {".txt", ".md"} if converter["adapter"] == "utf8" else {".pdf"})
            matching = next((Path(item["path"]) for item in sources
                             if item["sha256"] == cache_identity["source_sha256"]
                             and Path(item["path"]).suffix.lower() in suffixes), None)
            if matching is None:
                raise ValueError("预检缓存须绑定本篇同格式的已核来源")
            if current_docx:
                source_raw = read_original(matching)
        images = meta["images"]
        files = meta["files"]
        if not isinstance(images, list) or not isinstance(files, dict):
            raise ValueError("invalid cache file index")
        expected = {"text.txt", "locator.json"}
        for image in images:
            name = image["path"]
            relative = PurePosixPath(name)
            if (len(relative.parts) != 2 or relative.parts[0] != "media" or relative.as_posix() != name
                    or not relative.suffix or re.search(r"[\\:\x00-\x1f]", name) or name in expected):
                raise ValueError("invalid cache media path")
            expected.add(name)
        if set(files) != expected:
            raise ValueError("cache files index incomplete")
        actual = set()
        for entry in target.iterdir():
            if is_reparse(entry):
                raise ValueError("cache contains a reparse point")
            if entry.name == "media" and entry.is_dir() and len(expected) > 2:
                children = list(entry.iterdir())
                if not children:
                    raise ValueError("unexpected empty media directory")
                for image in children:
                    if is_reparse(image) or not image.is_file():
                        raise ValueError("invalid cached media item")
                    actual.add(image.relative_to(target).as_posix())
            elif entry.is_file():
                actual.add(entry.name)
            else:
                raise ValueError("unexpected cache directory or entry")
        if actual != expected | {"manifest.json"}:
            raise ValueError("cache file set incomplete or has extra files")
        if current_docx or legacy_docx:
            limits = cache_identity["options"]
            length_check((target / "text.txt").stat().st_size, limits["max_text_bytes"], "text.txt")
            length_check(sum((target / name).stat().st_size for name in expected - {"text.txt", "locator.json"}),
                         limits["max_image_bytes"], "DOCX cached image bytes")
        if current_docx or legacy_docx:
            length_check((target / "locator.json").stat().st_size, MAX_DOCX_LOCATOR_BYTES, "locator.json")
        for name, digest in files.items():
            if original_digest(target / name) != digest:
                raise ValueError("cache file fingerprint mismatch: " + name)
        if current_docx or legacy_docx:
            locator_bytes = bounded_bytes(target / "locator.json", MAX_DOCX_LOCATOR_BYTES)
            if digest_bytes(locator_bytes) != files["locator.json"]:
                raise ValueError("cache file fingerprint mismatch: locator.json")
            locator = json.loads(locator_bytes)
            text = bounded_bytes(target / "text.txt", cache_identity["options"]["max_text_bytes"]).decode("utf-8")
            if current_docx:
                validate_docx_cache(meta, locator, text)
                if verified_payload is None:
                    if source_raw is None or digest_bytes(source_raw) != cache_identity["source_sha256"]:
                        raise ValueError("verified original DOCX required")
                    verified_payload, _ = extracted_payload(
                        Path("verified.docx"), source_raw, cache_identity, None, digest_only=True)
                if meta != verified_payload:
                    raise ValueError("DOCX cache differs from the verified original material")
            else:
                validate_legacy_docx_cache(meta, locator, text)
        return meta
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError(f"cache damaged; keep for inspection, use a fresh cache directory: {exc}") from exc


def preflight(source, cache_dir, max_pages=MAX_PDF_PAGES, min_page_chars=20,
              max_page_stream_bytes=MAX_STREAM_BYTES, backend="auto", *,
              max_text_bytes=MAX_TEXT_BYTES, max_images=MAX_IMAGES, max_image_bytes=MAX_IMAGE_BYTES):
    source = Path(source).absolute()
    if not source.is_file():
        raise ValueError("source unavailable")
    cache_dir = ensure_outside_skill_dir(cache_dir)
    if not (0 < max_pages <= MAX_PDF_PAGES and min_page_chars >= 0
            and 0 < max_page_stream_bytes <= MAX_STREAM_BYTES
            and 0 < max_text_bytes <= MAX_TEXT_BYTES
            and 0 < max_images <= MAX_IMAGES and 0 < max_image_bytes <= MAX_IMAGE_BYTES):
        raise ValueError("invalid preflight limit")
    raw = read_original(source)
    raw_hash = digest_bytes(raw)
    converter, adapter = converter_for(source, backend)
    options = {"max_pages": max_pages, "min_page_chars": min_page_chars,
               "max_page_stream_bytes": max_page_stream_bytes, "max_text_bytes": max_text_bytes,
               "max_images": max_images, "max_image_bytes": max_image_bytes}
    identity = {"source_sha256": raw_hash, "converter": converter, "options": options}
    target = ensure_outside_skill_dir(cache_dir / fingerprint(identity))

    def source_unchanged():
        if original_digest(source) != raw_hash:
            raise ValueError("source changed during preflight; no new result published")

    def cache_hit(verified_payload=None):
        if converter == DOCX_CONVERTER:
            meta = verify_material_cache(target, identity, source_raw=raw, verified_payload=verified_payload)
        else:
            meta = verify_material_cache(target, identity)
        source_unchanged()
        return result(target, meta, True, source)

    if target.exists() or is_reparse(target):
        return cache_hit()
    meta, blobs = extracted_payload(source, raw, identity, adapter)
    cache_dir.mkdir(parents=True, exist_ok=True)
    ensure_outside_skill_dir(cache_dir)
    staging = Path(tempfile.mkdtemp(prefix=".building-", dir=cache_dir))
    try:
        for name, content in blobs.items():
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        ensure_outside_skill_dir(target)
        source_unchanged()
        try:
            if target.exists() or is_reparse(target):
                raise FileExistsError(errno.EEXIST, "cache already exists", target)
            staging.rename(target)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY) or not (target.exists() or is_reparse(target)):
                raise
            return cache_hit(meta)
    finally:
        if staging.exists():
            ensure_outside_skill_dir(staging)
            if not staging.is_relative_to(cache_dir) or not staging.name.startswith(".building-"):
                raise ValueError("temporary cache cleanup escaped its intended directory")
            shutil.rmtree(staging)
    return result(target, meta, False, source)


def result(target, meta, hit, source):
    legacy = meta["warnings"]
    return {"kind": "material_preflight", "cache_hit": hit, "cache_directory": str(target),
            "source": str(source), "source_sha256": meta["identity"]["source_sha256"],
            "converter": meta["identity"]["converter"], "text_path": str(target / "text.txt"),
            "text_sha256": meta["files"]["text.txt"], "locator_path": str(target / "locator.json"),
            "locator_sha256": meta["files"]["locator.json"], "text_chars": meta["text_chars"],
            "images": meta["images"], "warnings": [w for w in legacy if w["code"] not in NOTICE_CODES],
            "notices": meta.get("notices", []) + [w for w in legacy if w["code"] in NOTICE_CODES],
            "issues": [], "note": meta["note"]}


RENDER_ENGINE = "reader-pdf-render-1"
RENDER_BACKENDS = ("pypdfium2", "pdftoppm", "pymupdf")
RENDER_NOTE = "只生成 PDF 物理页 PNG；查看原图、确认图号与解释证据仍由阅读者完成。"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class RenderBackendUnavailable(ValueError):
    def __init__(self, reasons):
        super().__init__("没有可用的指定 PDF 渲染后端；工具不会自动安装依赖")
        self.reasons = reasons


def parse_pages(spec, max_pages):
    if max_pages <= 0:
        raise ValueError("--max-pages 必须为正数")
    if len(spec) > 65536:
        raise ValueError("页码规格过长")
    ranges = []
    for item in spec.split(","):
        match = re.fullmatch(r"\s*([0-9]{1,10})(?:\s*-\s*([0-9]{1,10}))?\s*", item)
        if match is None:
            raise ValueError("无效页码规格；使用 1,12-16 形式")
        start, end = int(match[1]), int(match[2] or match[1])
        if not 1 <= start <= end:
            raise ValueError("物理页从 1 开始，区间必须由小到大")
        ranges.append((start, end))
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    if sum(end - start + 1 for start, end in merged) > max_pages:
        raise ValueError(f"请求页数超过 --max-pages {max_pages}，未截断")
    return merged


def run_poppler(args):
    try:
        result = subprocess.run(args, capture_output=True, timeout=60, check=False,
                                env={**os.environ, "LC_ALL": "C"})
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{Path(args[0]).name} 执行超时") from exc
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()[:1200]
        raise ValueError(f"{Path(args[0]).name} 退出 {result.returncode}: {detail}")
    return (result.stdout + b"\n" + result.stderr).decode("utf-8", errors="replace")


def poppler_version(exe):
    name = exe.stem.lower()
    output = run_poppler([str(exe), "-v"])
    match = re.search(rf"^{re.escape(name)} version (\S+)", output, re.MULTILINE)
    if not match:
        raise ValueError(f"无法识别 {name} 版本")
    return match[1]


def probe_render_backend(name):
    if name == "pypdfium2":
        import pypdfium2 as pdfium
        version = f"{pdfium.PYPDFIUM_INFO} / PDFium {pdfium.PDFIUM_INFO}"
        return version, pdfium
    if name == "pdftoppm":
        found = shutil.which("pdftoppm")
        if not found:
            raise ValueError("PATH 未发现 pdftoppm")
        renderer = Path(found).resolve(strict=True)
        reader = renderer.with_name("pdfinfo" + renderer.suffix)
        if not reader.is_file():
            raise ValueError("pdftoppm 同目录缺少 pdfinfo，无法核查物理页数")
        version = poppler_version(renderer)
        if poppler_version(reader) != version:
            raise ValueError("pdftoppm 与 pdfinfo 版本不一致")
        return version, (str(renderer), str(reader))
    if name == "pymupdf":
        try:
            import pymupdf as module
        except ModuleNotFoundError as exc:
            if exc.name != "pymupdf":
                raise
            version = importlib.metadata.version("PyMuPDF")
            import fitz as module
        else:
            version = importlib.metadata.version("PyMuPDF")
        return f"{version} / MuPDF {module.VersionFitz}", module
    raise ValueError(f"未知渲染后端：{name}")


def select_render_backend(preferred):
    reasons = {}
    names = RENDER_BACKENDS if preferred == "auto" else (preferred,)
    for name in names:
        try:
            version, adapter = probe_render_backend(name)
            return name, version, adapter
        except (ImportError, OSError, RuntimeError, AttributeError, ValueError) as exc:
            reasons[name] = str(exc)
    raise RenderBackendUnavailable(reasons)


def check_raster_size(width, height):
    if (not (0 < width <= 16384 and 0 < height <= 16384)
            or width * height > 50_000_000):
        raise ValueError("单页渲染超过尺寸限制（单边 16384 像素，总像素 5000 万）")


def check_page_size(width, height, dpi):
    if not (math.isfinite(width) and math.isfinite(height)):
        raise ValueError("PDF 页尺寸无效")
    check_raster_size(math.ceil(width * dpi / 72), math.ceil(height * dpi / 72))


def png_chunk(tag, data):
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data)))


def save_rgb_bitmap(path, bitmap):
    if bitmap.mode != "RGB":
        raise ValueError("PDFium 未返回约定的 RGB 位图")
    width, height = bitmap.width, bitmap.height
    check_raster_size(width, height)
    compressor = zlib.compressobj(level=6)
    pixels = memoryview(bitmap.buffer).cast("B")
    with path.open("xb") as stream:
        stream.write(PNG_SIGNATURE + png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)))
        for y in range(height):
            start = y * bitmap.stride
            data = compressor.compress(b"\0" + pixels[start:start + width * 3].tobytes())
            if data:
                stream.write(png_chunk(b"IDAT", data))
        stream.write(png_chunk(b"IDAT", compressor.flush()) + png_chunk(b"IEND", b""))


@contextmanager
def open_render_pdf(name, adapter, path):
    if name == "pypdfium2":
        with closing(adapter.PdfDocument(path)) as document:
            guard_pdfium_document(adapter, document)
            yield len(document), document
    elif name == "pymupdf":
        with adapter.open(str(path), filetype="pdf") as document:
            if document.needs_pass:
                raise ValueError("加密 PDF 需要已获授权的解密副本")
            yield document.page_count, document
    else:
        info = run_poppler([adapter[1], str(path)])
        match = re.search(r"^Pages:\s*(\d+)\s*$", info, re.MULTILINE)
        if not match:
            raise ValueError("pdfinfo 未返回物理页数")
        yield int(match[1]), path


def render_image(name, adapter, document, page_number, dpi, output):
    if name == "pypdfium2":
        with closing(document[page_number - 1]) as page:
            check_page_size(*page.get_size(), dpi)
            with closing(page.render(scale=dpi / 72, rotation=0, fill_color=(255, 255, 255, 255),
                                     rev_byteorder=True, force_bitmap_format=adapter.raw.FPDFBitmap_BGR)) as bitmap:
                save_rgb_bitmap(output, bitmap)
    elif name == "pymupdf":
        page = document[page_number - 1]
        check_page_size(page.rect.width, page.rect.height, dpi)
        page.get_pixmap(dpi=dpi, colorspace=adapter.csRGB, alpha=False).save(str(output))
    else:
        page = str(page_number)
        box = run_poppler([adapter[1], "-f", page, "-l", page, "-box", str(document)])
        match = re.search(r"^(?:Page\s+\d+\s+)?CropBox:\s+(.+)$", box, re.MULTILINE)
        if not match:
            raise ValueError(f"pdfinfo 未返回第 {page} 物理页的 CropBox")
        left, bottom, right, top = map(float, match[1].split())
        check_page_size(right - left, top - bottom, dpi)
        run_poppler([adapter[0], "-f", page, "-l", page, "-r", str(dpi), "-cropbox",
                     "-png", "-singlefile", str(document), str(output.with_suffix(""))])


def rendered_file(directory, page):
    from reader_tools import FileReader
    name = f"page-{page:04d}.png"
    path = directory / name
    if not path.is_file() or is_reparse(path):
        raise ValueError(f"PNG 不存在或为链接：{name}")
    with path.open("rb") as stream:
        header = stream.read(33)
    if (len(header) != 33 or header[:16] != PNG_SIGNATURE + b"\x00\x00\x00\rIHDR"
            or zlib.crc32(header[12:29]) != int.from_bytes(header[29:33], "big")):
        raise ValueError(f"PNG 头损坏：{name}")
    width, height = struct.unpack(">II", header[16:24])
    check_raster_size(width, height)
    return {"page": page, "path": name, "width": width, "height": height, "sha256": FileReader().digest(path)}


def verify_render_cache(target, identity, total_pages):
    try:
        manifest = target / "manifest.json"
        reject_reparse_ancestors(target)
        if not target.is_dir() or is_reparse(manifest) or not manifest.is_file():
            raise ValueError("缓存目录或清单路径不合法")
        meta = read_json(manifest)
        if (meta["kind"] != "rendered_pdf_cache" or meta["identity"] != identity
                or meta["total_pages"] != total_pages or meta["rendered_only"] is not True):
            raise ValueError("缓存身份、页数或产物类型不符")
        pages = [rendered_file(target, page) for page in identity["pages"]]
        expected = {"manifest.json", *(item["path"] for item in pages)}
        expected_meta = {"kind": "rendered_pdf_cache", "identity": identity, "total_pages": total_pages,
                         "pages": pages, "rendered_only": True, "note": RENDER_NOTE}
        if {entry.name for entry in target.iterdir()} != expected or canonical(meta) != canonical(expected_meta):
            raise ValueError("缓存 PNG 的文件集合、尺寸、指纹或元数据不符")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"渲染缓存损坏，请保留现场并指定新缓存目录：{exc}") from exc
    return expected_meta


def render_pages(source, spec, cache_dir, dpi=150, backend="auto", max_pages=20):
    from reader_tools import FileReader
    ranges = parse_pages(spec, max_pages)
    if not 1 <= dpi <= 1200:
        raise ValueError("--dpi 必须在 1–1200 之间")
    source = Path(source).resolve(strict=True)
    if source.suffix.lower() != ".pdf" or not source.is_file():
        raise ValueError("render-pages 需要 PDF 文件")
    cache_dir = ensure_outside_skill_dir(cache_dir)
    with source.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("PDF 超过 128 MiB 输入限制")
    raw_hash = digest_bytes(raw)
    name, version, adapter = select_render_backend(backend)
    cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix=".render-", dir=cache_dir) as folder:
            snapshot = Path(folder) / "input.pdf"
            snapshot.write_bytes(raw)
            with open_render_pdf(name, adapter, snapshot) as (total_pages, document):
                if ranges[-1][1] > total_pages:
                    raise ValueError(f"物理页 {ranges[-1][1]} 越界，PDF 只有 {total_pages} 页")
                pages = [page for start, end in ranges for page in range(start, end + 1)]
                identity = {"engine": RENDER_ENGINE, "schema_version": 1, "source_sha256": raw_hash,
                            "backend": name, "backend_version": version, "dpi": dpi, "pages": pages}
                target = ensure_outside_skill_dir(cache_dir / fingerprint(identity))
                hit = target.exists() or is_reparse(target)
                if hit:
                    meta = verify_render_cache(target, identity, total_pages)
                else:
                    stage = Path(folder) / "output"
                    stage.mkdir()
                    images = []
                    for page in pages:
                        render_image(name, adapter, document, page, dpi, stage / f"page-{page:04d}.png")
                        images.append(rendered_file(stage, page))
                    meta = {"kind": "rendered_pdf_cache", "identity": identity, "total_pages": total_pages,
                            "pages": images, "rendered_only": True, "note": RENDER_NOTE}
                    (stage / "manifest.json").write_bytes(canonical(meta) + b"\n")
            if FileReader().digest(source) != raw_hash:
                raise ValueError("PDF 字节在渲染期间变化，未发布新缓存")
            if not hit:
                try:
                    if target.exists() or is_reparse(target):
                        raise FileExistsError(errno.EEXIST, "cache already exists", target)
                    stage.rename(target)
                except OSError as exc:
                    if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY) or not target.exists():
                        raise
                    meta = verify_render_cache(target, identity, total_pages)
                    if FileReader().digest(source) != raw_hash:
                        raise ValueError("PDF 字节在渲染期间变化，未接收竞争缓存")
                    hit = True
    except RuntimeError as exc:
        raise ValueError(f"{name} 无法读取或渲染 PDF：{exc}") from exc
    return {**meta, "kind": "rendered_pdf_pages", "source": str(source),
            "cache_hit": hit, "cache_directory": str(target), "manifest_path": str(target / "manifest.json")}


# Batch parsing is separate from the traditional document cache and extraction.
BATCH_EXTENSIONS = frozenset({".csv", ".tsv", ".xlsx", ".xls", ".json", ".xml", ".html", ".htm"})
MAX_BATCH_BYTES = MAX_BYTES
MAX_BATCH_RECORDS = 10_000
MAX_BATCH_XML_NODES = 1_000_000
MAX_BATCH_COLUMNS = 16_384
MAX_BATCH_ROWS = 1_048_576
XLSX_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
XLSX_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
XLSX_PACKAGE_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
XLSX_ESCAPE = re.compile(r"_x([0-9A-Fa-f]{4})_")
BATCH_HEADERS = {
    "publication": ("publication", "publication number", "publication no", "patent number", "公开(公告)号",
                    "公开公告号", "公开号", "公告号", "专利公开号", "文献号"),
    "version": ("version", "publication version", "kind code", "publication kind", "publication kind code", "版本", "版本号",
                "公开版本", "公开号版本", "公开(公告)版本", "公开公告版本", "文献版本", "文献种类代码",
                "公开种类代码", "公开(公告)种类代码", "公开号种类代码", "种类代码"),
    "title": ("title", "invention title", "patent title", "标题", "名称", "发明名称", "专利名称"),
    "claims": ("claims", "claim text", "权利要求", "权利要求书"),
    "description": ("description", "specification", "说明书", "说明书正文"),
    "abstract": ("abstract", "摘要"),
}
BATCH_BIBLIO_HEADERS = {
    "applicant": ("当前申请(专利权)人", "当前申请专利权人", "专利权人", "申请人",
                  "current assignee", "assignee", "applicant"),
    "application_number": ("申请号", "application number", "application no"),
    "filing_date": ("申请日", "filing date", "application date"),
    "publication_date": ("公开(公告)日", "公开公告日", "公开日", "公告日", "publication date"),
    "ipc": ("IPC分类号", "IPC", "IPC主分类号", "主分类号", "ipc classification"),
    "family": ("简单同族", "同族", "同族公开号", "simple family", "patent family"),
    "legal_status": ("当前法律状态", "法律状态", "legal status"),
}
BATCH_ID = re.compile(r"([A-Z]{2})[ \-]*([0-9]+(?:[ ./\-][0-9]+)*)(?:[ \-]*([A-Z][0-9]?))?", re.ASCII)
BATCH_VERSION = re.compile(r"[A-Z][0-9]?", re.ASCII)
BATCH_TECH_KIND = re.compile(r"[ABCTUY][0-9]?", re.ASCII)
BATCH_DESIGN_KIND = re.compile(r"[SD][0-9]?", re.ASCII)
BATCH_PREVIEW_FIELDS = frozenset({"publication", "title", "version"})
BATCH_CONTAINER_NAMES = frozenset({"data", "collection", "items", "records", "patents", "documents",
                                  "patentdocuments", "results"})
BATCH_COUNTRIES = frozenset({"AT", "AU", "BE", "BR", "CA", "CH", "CN", "DE", "DK", "EA", "EP", "ES",
                            "FI", "FR", "GB", "HK", "HU", "IE", "IL", "IN", "IT", "JP", "KR", "LU",
                            "MX", "NL", "NO", "NZ", "PL", "PT", "RU", "SE", "SG", "TW", "US", "WO", "ZA"})


def batch_header_key(value):
    return re.sub(r"[\s_-]+", "", unicodedata.normalize("NFKC", value).casefold())


BATCH_HEADER_FIELDS = {batch_header_key(alias): field for field, aliases in BATCH_HEADERS.items() for alias in aliases}
BATCH_BIBLIO_FIELDS = {
    batch_header_key(alias): (field, rank)
    for field, aliases in BATCH_BIBLIO_HEADERS.items() for rank, alias in enumerate(aliases)
}


def batch_identity(publication):
    # US design publications have a D prefix in the numeric part.
    if match := re.fullmatch(r"US[ \-]*D[0-9]+[ \-]*(S[0-9]?)?", publication.upper(), re.ASCII):
        return "design", match[1] or ""
    match = BATCH_ID.fullmatch(publication.upper())
    if not match or match[1] not in BATCH_COUNTRIES:
        return "unknown", ""
    country, _, version = match.groups(default="")
    if (country == "CN" and BATCH_DESIGN_KIND.fullmatch(version)) or (
        country in {"EP", "JP", "KR", "TW"} and version == "S"
    ):
        return "design", version
    if BATCH_TECH_KIND.fullmatch(version) or (country in {"HK", "WO"} and not version):
        return "technical", version
    return "unknown", version


class BatchMappingError(ValueError):
    """A table's document rows cannot be identified from its header."""


def batch_fields(keys, where, *, require_identity):
    fields = {}
    for column, label in keys.items():
        field = BATCH_HEADER_FIELDS.get(batch_header_key(label)) if isinstance(label, str) else None
        if field:
            if field in fields:
                raise BatchMappingError(f"{where} 表头或字段映射重复：{field}")
            fields[field] = column
    if require_identity and not {"publication", "title"} <= fields.keys():
        raise BatchMappingError(f"{where} 缺少公开(公告)号或标题字段，需要明确映射")
    return fields


class BatchRowProblem(NamedTuple):
    sheet: str
    row: int  # Zero marks an unmapped group whose document rows cannot be counted.
    detail: str
    count_known: bool = True


class BatchRowsError(ValueError):
    def __init__(self, partial_rows: list[dict], problems: list[BatchRowProblem], *, sheet_order: list[str] | None = None):
        super().__init__(problems[0].detail)
        self.partial_rows = partial_rows
        self.row_issues = [{"sheet": issue.sheet, "row": issue.row, "detail": issue.detail} for issue in problems]
        self.count_known = all(issue.count_known for issue in problems)
        self.sheet_order = sheet_order or []


def check_batch_version(value, expected, where):
    version = unicodedata.normalize("NFKC", value).strip().upper()
    if not version:
        return
    if not BATCH_VERSION.fullmatch(version):
        raise ValueError(f"{where} 的显式版本不是有效的文献种类代码")
    if expected is not None and version != expected:
        raise ValueError(f"{where} 的显式版本与公开号后缀矛盾")


def batch_record(values, columns, sheet, row, preview):
    where = f"{sheet} 第 {row} 行"
    text = {}
    for field, value in values.items():
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ValueError(f"{where} 的 {field} 必须为文字或空值")  # noqa: TRY004
        if "\0" in value:
            raise ValueError(f"{where} 的 {field} 含无效空字符")
        # JSON can decode an isolated escaped surrogate that cannot be exported as UTF-8.
        if re.search(r"[\ud800-\udfff]", value):
            raise ValueError(f"{where} 的 {field} 含无效 Unicode 代理码")
        if not preview or field in BATCH_PREVIEW_FIELDS:
            text[field] = value
    publication = text.get("publication", "").strip()
    title = text.get("title", "").strip()
    kind, version = batch_identity(publication)
    check_batch_version(text.get("version", ""), version, where)
    warnings = []
    if kind == "unknown":
        warnings.append("公开号缺失或无法确定文献类别")
    if not title:
        warnings.append("标题缺失")
    record = {"publication": publication, "title": title, "sheet": sheet, "row": row, "kind": kind,
              "version": version, "columns": columns, "warnings": warnings}
    if not preview:
        claims = text.get("claims", "")
        description = text.get("description", "")
        record.update(claims=claims, description=description)
        if "abstract" in text:
            record["abstract"] = text["abstract"]
        if kind != "design":
            for label, value in (("权利要求", claims), ("说明书", description)):
                if value.strip() in {"", "-", "--", "—", "–"}:
                    warnings.append(f"{label}缺失或只有占位符")
            ending = description.rstrip()
            if kind == "technical" and ending not in {"", "-", "--", "—", "–"} and not ending.endswith(("。", ".")):
                warnings.append("说明书末尾不是中英文句号，疑似截断，需回查原件")
    return record


def batch_column(index):
    label = ""
    while index:
        index, digit = divmod(index - 1, 26)
        label = chr(ord("A") + digit) + label
    return label


class BiblioColumn(NamedTuple):
    field: str
    rank: int
    header: str


class BiblioCell(NamedTuple):
    raw: str
    kind: str
    date1904: bool | None = None


def batch_biblio_columns(cells: dict[str, Any]) -> dict[str, BiblioColumn]:
    columns = {}
    for column, header in cells.items():
        if isinstance(header, str) and (match := BATCH_BIBLIO_FIELDS.get(batch_header_key(header))):
            columns[column] = BiblioColumn(*match, header)
    return columns


def biblio_serial(cell: BiblioCell, value: str) -> tuple[str, str, str | None]:
    if cell.date1904 is None:
        return value, "suspect_kept", "工作簿日期系统未能确定"
    if re.fullmatch(r"[0-9]{8}", value):
        return value, "suspect_kept", "八位数字可能是 YYYYMMDD，需核对原值"
    if cell.kind == "n" and re.match(r"[+-]?0[0-9]", value):
        return value, "suspect_kept", "日期数值词形有前导零，需核对原值"
    try:
        serial = Decimal(value)
    except InvalidOperation:
        return value, "suspect_kept", "日期数值格式无效"
    epoch = date(1904, 1, 1) if cell.date1904 else date(1899, 12, 31)
    maximum = (date.max - epoch).days + (0 if cell.date1904 else 1)
    if not serial.is_finite() or not 0 <= serial <= maximum:
        return value, "suspect_kept", "日期序号为负、非有限值或超界"
    if serial != serial.to_integral_value():
        return value, "suspect_kept", "日期序号含时间"
    if not cell.date1904 and serial == 60:
        return value, "suspect_kept", "1900 日期系统的序号 60 无有效日历日期"
    days = int(serial) - (1 if not cell.date1904 and serial > 60 else 0)
    conversion = "excel_serial_1904" if cell.date1904 else "excel_serial_1900"
    if cell.kind == "xls_date":
        conversion = "xls_date"
    return (epoch + timedelta(days=days)).isoformat(), conversion, None


def biblio_value(field: str, cell: BiblioCell) -> tuple[str, str, str | None]:
    value = cell.raw.strip()
    if field in {"filing_date", "publication_date"}:
        if cell.kind in {"n", "xls_date"}:
            return biblio_serial(cell, value)
        if re.match(r"[0-9]{4}[-/.年][0-9]{1,2}[-/.月][0-9]{1,2}(?:日)?[Tt ]+[0-9]", value):
            return value, "suspect_kept", "日期含时间"
        if cell.kind == "d":
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                try:
                    date.fromisoformat(value)
                except ValueError:
                    pass
                else:
                    return value, "iso_date", None
            return value, "suspect_kept", "ISO 单元格缺少有效的纯日期"
        if cell.kind != "text" or re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", value):
            return value, "suspect_kept", "日期缺少明确的日历格式或日期类型"
    if field == "application_number":
        if re.fullmatch(r"0[0-9]+(?:\.[0-9]+)?", value):
            return value, "suspect_kept", "申请号含前导零，需保留原值核对"
        if re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?[Ee][+-]?[0-9]+", value):
            return value, "suspect_kept", "科学计数形式的申请号可能已失去精度"
        if cell.kind in {"n", "scalar"} and len(value.removesuffix(".0").replace(".", "")) > 15:
            return value, "suspect_kept", "长申请号的电子表格数值可能已失去精度"
    return value, "text" if cell.kind == "text" else "scalar", None


def batch_bibliography(
    cells: dict[str, Any], columns: dict[str, BiblioColumn], expansion: OutputBudget,
) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    biblio: dict[str, str] = {}
    meta: dict[str, dict[str, Any]] = {}
    ranks: dict[str, int] = {}
    for column, mapping in columns.items():
        value = cells.get(column)
        if isinstance(value, BiblioCell):
            cell = value
        elif isinstance(value, str):
            cell = BiblioCell(value, "text")
        else:
            continue
        if not cell.raw.strip():
            continue
        if any(re.search(r"[\0\ud800-\udfff]", text) for text in (cell.raw, mapping.header)):
            raise ValueError("可选著录项或列名含无效字符")
        # Repeated references to a shared string count even in losing aliases.
        expansion.add_text(cell.raw)
        field, rank, header = mapping
        best_rank = ranks.get(field)
        if best_rank is not None and rank >= best_rank:
            if rank == best_rank and cell.raw.strip() != meta[field]["raw_value"].strip():
                reason = "同优先级列有不同非空值"
                original = meta[field]["suspect_reason"]
                meta[field]["conversion"] = "suspect_kept"
                if not original:
                    meta[field]["suspect_reason"] = reason
                elif reason not in original:
                    meta[field]["suspect_reason"] = f"{reason}，{original}"
                biblio[field] = meta[field]["raw_value"].strip()
            continue
        normalized, conversion, reason = biblio_value(field, cell)
        ranks[field] = rank
        biblio[field] = normalized
        meta[field] = {"column": column, "header": header, "raw_value": cell.raw,
                       "conversion": conversion, "suspect_reason": reason}
    return biblio, meta


def batch_table(rows, sheet, preview, *, read_cells=None, biblio_expansion: OutputBudget | None = None):
    columns, header_columns, empty_rows = None, set(), []
    biblio_columns: dict[str, BiblioColumn] = {}
    for item in rows:
        if read_cells is not None and not isinstance(item, BatchRowProblem):
            number, raw_cells = item
            try:
                cells = (read_cells(raw_cells, number, columns) if biblio_expansion is None
                         else read_cells(raw_cells, number, columns, biblio_columns))
                item = number, cells
            except ValueError as exc:
                item = BatchRowProblem(sheet, number, str(exc))
        if not isinstance(item, BatchRowProblem):
            number, cells = item
            if all(value is None or (isinstance(value, str) and not value.strip()) for value in cells.values()):
                # Trailing blank rows are legal. Bound the pending rows until a later row proves a gap.
                if columns is not None and len(empty_rows) <= MAX_BATCH_RECORDS:
                    empty_rows.append(number)
                continue
            if columns is None:
                columns = batch_fields(cells, f"{sheet} 第 {number} 行", require_identity=True)
                header_columns = set(cells)
                if biblio_expansion is not None:
                    biblio_columns = batch_biblio_columns(cells)
                continue
        elif columns is None:
            raise BatchMappingError(item.detail)
        for empty_row in empty_rows:
            yield BatchRowProblem(sheet, empty_row, f"{sheet} 第 {empty_row} 行为空，后续仍有文献行")
        empty_rows.clear()
        if isinstance(item, BatchRowProblem):
            yield item
            continue
        number, cells = item
        try:
            if any(value not in (None, "") and key not in header_columns for key, value in cells.items()):
                raise ValueError(f"{sheet} 第 {number} 行含表头范围之外的值")
            values = {field: cells.get(column) for field, column in columns.items()
                      if read_cells is None or not preview or field in BATCH_PREVIEW_FIELDS}
            record = batch_record(values, columns.copy(), sheet, number, preview)
            if biblio_expansion is not None:
                biblio, meta = batch_bibliography(cells, biblio_columns, biblio_expansion)
                if biblio:
                    record.update(biblio=biblio, biblio_meta=meta)
            yield record
        except ExtractionLimit:
            raise
        except ValueError as exc:
            yield BatchRowProblem(sheet, number, str(exc))
    if columns is None:
        raise BatchMappingError(f"{sheet} 没有可识别表头")


def spreadsheet_table(rows, sheet, preview, *, read_cells=None, biblio_expansion: OutputBudget | None = None):
    rows = iter(rows)
    try:
        yield from batch_table(rows, sheet, preview, read_cells=read_cells, biblio_expansion=biblio_expansion)
    except BatchMappingError as exc:
        # Keep validating worksheet structure even when its document rows cannot be mapped.
        for _ in rows:
            pass
        yield BatchRowProblem(sheet, 0, str(exc), False)


def delimited_batch(raw, sep, preview, *, biblio_expansion: OutputBudget | None = None):
    sheet = "CSV" if sep == "," else "TSV"

    def rows():
        reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=sep, strict=True)
        while True:
            number = reader.line_num + 1
            try:
                cells = next(reader)
            except StopIteration:
                return
            except csv.Error as exc:
                # A malformed quoted record can consume later physical lines.
                yield BatchRowProblem(sheet, number, f"{sheet} 第 {number} 行分隔文本无效：{exc}", False)
                return
            try:
                length_check(len(cells), MAX_BATCH_COLUMNS, f"{sheet} 第 {number} 行列数")
                if any(cell.lstrip().startswith("=") or "\0" in cell for cell in cells):
                    raise ValueError(f"{sheet} 第 {number} 行含公式或无效空字符")
                yield number, {batch_column(i): value for i, value in enumerate(cells, 1)}
            except ValueError as exc:
                yield BatchRowProblem(sheet, number, str(exc))

    return batch_table(rows(), sheet, preview, biblio_expansion=biblio_expansion)


class BatchXmlBuilder(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.depth = self.nodes = 0

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        length_check(self.depth, 128, "批量 XML 深度")
        length_check(self.nodes, MAX_BATCH_XML_NODES, "批量 XML 元素数")
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)

    def doctype(self, name, pubid, system):
        raise ValueError("批量 XML 不支持 DTD 或外部实体")


def batch_xml(raw):
    return ET.fromstring(raw, parser=ET.XMLParser(target=BatchXmlBuilder()))


def xlsx_relationships(package, part=""):
    if part:
        source = PurePosixPath(part)
        rels = str(source.parent / "_rels" / (source.name + ".rels"))
    else:
        source, rels = PurePosixPath(), "_rels/.rels"
    root = xlsx_part(package, rels, XLSX_PACKAGE_REL + "Relationships")
    result = {}
    for elem in root:
        key, kind, target = (elem.get(name, "") for name in ("Id", "Type", "Target"))
        if elem.tag != XLSX_PACKAGE_REL + "Relationship" or not key or key in result or not kind:
            raise ValueError("XLSX 关系条目缺失或重复")
        if elem.get("TargetMode", "Internal") != "Internal":
            raise ValueError("XLSX 含外部链接")
        parts = target.removeprefix("/").split("/")
        if (unsafe_docx_name(target) or re.search(r"[?#]", target)
                or any(bit in {"", ".", ".."} for bit in parts)):
            raise ValueError("XLSX 关系条目的路径无效或含目录穿越")
        resolved = target.removeprefix("/") if target.startswith("/") else str(source.parent.joinpath(*parts))
        if resolved not in package.members:
            raise ValueError("XLSX 关系指向不存在的包内成员")
        result[key] = kind, resolved
    return result


def xlsx_part(package, part, tag):
    if part not in package.members:
        raise ValueError(f"XLSX 结构缺少 {part}")
    node = batch_xml(b"".join(package.chunks(part, MAX_BATCH_BYTES)))
    if node.tag != tag:
        raise ValueError("XLSX 部件类型与声明不符")
    return node


def xlsx_relation_by_type(relationships, kind, *, optional=False):
    matches = [target for rel, target in relationships.values() if rel == XLSX_REL + "/" + kind]
    if not matches and optional:
        return None
    if len(matches) != 1:
        raise ValueError(f"XLSX 缺少或重复 {kind} 关系")
    return matches[0]


def xlsx_text(text):
    # Decode once so an escaped underscore can introduce a literal _xHHHH_ sequence.
    decoded = XLSX_ESCAPE.sub(lambda match: chr(int(match[1], 16)), text)
    if re.search(r"[\ud800-\udfff]", decoded):
        # Each escape denotes a UTF-16 code unit. Leave unmatched surrogates for row validation.
        return decoded.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")
    return decoded


def xlsx_text_nodes(elem):
    plain = elem.findall(XLSX_MAIN + "t")
    if len(plain) > 1:
        raise ValueError("XLSX 字符串含多个直接文字节点")
    yield from plain
    for run in elem.findall(XLSX_MAIN + "r"):
        text = run.find(XLSX_MAIN + "t")
        if text is None:
            raise ValueError("XLSX 富文本片段缺少内容")
        yield text


def xlsx_string(elem):
    return "".join(xlsx_text(node.text or "") for node in xlsx_text_nodes(elem))


def xlsx_cell_content(cell, strings, where, *, biblio: bool = False, date1904: bool | None = False):
    if cell.find(XLSX_MAIN + "f") is not None:
        raise ValueError(f"{where} 含公式，不能采用缓存值")
    values = cell.findall(XLSX_MAIN + "v")
    inline = cell.findall(XLSX_MAIN + "is")
    if len(values) > 1 or len(inline) > 1 or (values and inline):
        raise ValueError(f"{where} 的 XLSX 单元格含重复值")
    kind = cell.get("t", "n")
    if inline or kind == "inlineStr":
        if kind != "inlineStr" or values:
            raise ValueError(f"{where} 的 XLSX 单元格值与类型不符")
        return inline[0] if inline else None
    if kind == "str":
        return values[0] if values else None
    value = values[0].text if values else None
    if not value:
        return None
    if kind == "s":
        if not re.fullmatch(r"[0-9]{1,9}", value) or int(value) >= len(strings):
            raise ValueError(f"{where} 的共享字符串下标无效")
        return strings[int(value)]
    if kind in {"n", "d", "b"}:
        if biblio:
            return BiblioCell(value, kind, date1904)
        # Non-text metadata may define a nonempty row, but cannot become patent text.
        return False
    raise ValueError(f"{where} 含错误值或未知单元格类型")


def xlsx_value(content):
    if not isinstance(content, ET.Element):
        return content
    if content.tag == XLSX_MAIN + "v":
        return xlsx_text(content.text or "")
    return xlsx_string(content)


def xlsx_text_presence(content):
    # Test raw XML blankness without decoding, copying, or retaining skipped cell values.
    if not isinstance(content, ET.Element):
        return content
    nodes = (content,) if content.tag == XLSX_MAIN + "v" else xlsx_text_nodes(content)
    presence = None
    for node in nodes:
        if node.text and presence is not False:
            presence = " " if node.text.isspace() else False
    return presence


def xlsx_row_cells(
    row, strings, name, number, selected_columns, *,
    biblio_columns: dict[str, BiblioColumn] | None = None, date1904: bool | None = False,
):
    cells = {}
    last_column = 0
    for cell in row:
        address = cell.get("r", "")
        where = f"{name} {address or f'第 {number} 行'}"
        if cell.tag != XLSX_MAIN + "c":
            raise ValueError(f"{where} 的 XLSX 单元格结构无效")
        index = last_column + 1
        if address:
            match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", address)
            if not match or int(match[2]) != number:
                raise ValueError(f"{where} 的 XLSX 单元格坐标无效")
            index = 0
            for letter in match[1]:
                index = index * 26 + ord(letter) - ord("A") + 1
        if not last_column < index <= MAX_BATCH_COLUMNS:
            raise ValueError(f"{where} 的 XLSX 列重复、逆序或越界")
        column = batch_column(index)
        content = (xlsx_cell_content(cell, strings, where, biblio=True, date1904=date1904)
                   if biblio_columns and column in biblio_columns else xlsx_cell_content(cell, strings, where))
        if selected_columns is None or column in selected_columns:
            cells[column] = xlsx_value(content)
        else:
            cells[column] = xlsx_text_presence(content)
        last_column = index
    return cells


def xlsx_rows(sheet, name):
    sections = sheet.findall(XLSX_MAIN + "sheetData")
    if len(sections) != 1:
        raise ValueError(f"{name} 的 XLSX 行区缺失或重复")
    if sheet.find(XLSX_MAIN + "mergeCells/" + XLSX_MAIN + "mergeCell") is not None:
        yield BatchRowProblem(name, 0, f"{name} 含合并单元格，需要明确映射", False)
    last_row = 0
    for row in sections[0]:
        raw_number = row.get("r", str(last_row + 1))
        if row.tag != XLSX_MAIN + "row" or not re.fullmatch(r"[1-9][0-9]{0,6}", raw_number):
            raise ValueError(f"{name} 的 XLSX 行号无效")
        number = int(raw_number)
        if not last_row < number <= MAX_BATCH_ROWS:
            raise ValueError(f"{name} 的 XLSX 行号重复、逆序或越界")
        if last_row and number > last_row + 1:
            yield last_row + 1, None
        yield number, row
        last_row = number


def xlsx_table(
    sheet, strings, name, preview, *,
    biblio_expansion: OutputBudget | None = None, date1904: bool | None = False,
):
    def read_cells(row, number, fields, biblio_columns: dict[str, BiblioColumn] | None = None):
        if row is None:
            return {}
        selected = None
        if preview and fields is not None:
            selected = {column for field, column in fields.items() if field in BATCH_PREVIEW_FIELDS}
        return xlsx_row_cells(row, strings, name, number, selected, biblio_columns=biblio_columns, date1904=date1904)

    yield from spreadsheet_table(xlsx_rows(sheet, name), name, preview, read_cells=read_cells,
                                 biblio_expansion=biblio_expansion)


def xlsx_date_system(workbook: ET.Element) -> bool | None:
    properties = workbook.findall(XLSX_MAIN + "workbookPr")
    if not properties:
        return False
    if len(properties) > 1:
        return None
    return {"0": False, "false": False, "1": True, "true": True}.get(properties[0].get("date1904", "0"))


def xlsx_batch(raw, preview, sheet_order, *, biblio_expansion: OutputBudget | None = None):
    try:
        boundary = check_docx_directory(raw)
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            package = DocxPackage(raw, archive, boundary)
            if any(
                re.search(r"vba|macro|externallink|activex|embeddings|connections", name, re.IGNORECASE)
                for name in package.members
            ):
                raise ValueError("XLSX 含宏、外部链接或嵌入对象")
            content_types = xlsx_part(
                package, "[Content_Types].xml", "{http://schemas.openxmlformats.org/package/2006/content-types}Types"
            )
            if any(re.search(r"macro|vba|externalLink|oleObject|activeX", entry.get("ContentType", ""), re.IGNORECASE)
                   for entry in content_types):
                raise ValueError("XLSX 声明宏、外部链接或嵌入对象")
            root_rels = xlsx_relationships(package)
            workbook_path = xlsx_relation_by_type(root_rels, "officeDocument")
            assert workbook_path is not None  # required relationship
            relations = {}
            for name in package.members:
                if name == "_rels/.rels" or not name.endswith(".rels"):
                    continue
                path = PurePosixPath(name)
                if path.parent.name != "_rels":
                    raise ValueError("XLSX 关系部件位置无效")
                source = str(path.parent.parent / path.name.removesuffix(".rels"))
                if source not in package.members:
                    raise ValueError("XLSX 关系部件缺少对应源")
                relations[source] = xlsx_relationships(package, source)
            workbook = xlsx_part(package, workbook_path, XLSX_MAIN + "workbook")
            if workbook.find(XLSX_MAIN + "externalReferences") is not None:
                raise ValueError("XLSX 工作簿含外部引用")
            date1904 = xlsx_date_system(workbook) if biblio_expansion is not None else False
            workbook_rels = relations.get(workbook_path, {})
            shared = xlsx_relation_by_type(workbook_rels, "sharedStrings", optional=True)
            shared_nodes = ([] if shared is None else
                            xlsx_part(package, shared, XLSX_MAIN + "sst").findall(XLSX_MAIN + "si"))
            strings = shared_nodes if preview else [xlsx_string(elem) for elem in shared_nodes]
            sheet_groups = workbook.findall(XLSX_MAIN + "sheets")
            if len(sheet_groups) != 1 or not len(sheet_groups[0]):
                raise ValueError("XLSX 没有工作表")
            seen_names, seen_parts = set(), set()
            for entry in sheet_groups[0]:
                sheet_name, key = entry.get("name", ""), entry.get(f"{{{XLSX_REL}}}id", "")
                rel_type, sheet_path = workbook_rels.get(key, ("", ""))
                if (entry.tag != XLSX_MAIN + "sheet" or not sheet_name.strip()
                        or sheet_name.casefold() in seen_names or sheet_path in seen_parts
                        or rel_type != XLSX_REL + "/worksheet"):
                    raise ValueError("XLSX 有未映射、重复或不受支持的工作表")
                seen_names.add(sheet_name.casefold())
                seen_parts.add(sheet_path)
                sheet = xlsx_part(package, sheet_path, XLSX_MAIN + "worksheet")
                sheet_order.append(sheet_name)
                yield from xlsx_table(sheet, strings, sheet_name, preview,
                                      biblio_expansion=biblio_expansion, date1904=date1904)
    except ValueError as exc:
        # The bounded ZIP reader is shared with DOCX; report this input's format.
        raise ValueError(str(exc).replace("DOCX", "XLSX")) from exc


def guard_biff8(stream):
    """Accept a plain BIFF8 workbook and worksheet records before calling xlrd."""
    offset = 0
    inside = False
    substreams = 0
    while offset < len(stream):
        if not inside and stream[offset:offset + 4] == b"\x00" * 4 and not any(memoryview(stream)[offset:]):
            break
        if offset + 4 > len(stream):
            raise ValueError("XLS BIFF8 记录头不完整")
        opcode, size = struct.unpack_from("<HH", stream, offset)
        offset += 4
        chunk = stream[offset:offset + size]
        offset += size
        if len(chunk) != size:
            raise ValueError("XLS BIFF8 记录不完整")
        if opcode == 0x0809:  # BOF
            if (inside or size < 4 or struct.unpack_from("<HH", chunk)
                    != (0x0600, 0x0010 if substreams else 0x0005)):
                raise ValueError("XLS 只支持普通 BIFF8 工作簿及工作表")
            inside = True
            substreams += 1
        elif opcode == 0x000A and inside and size == 0:  # EOF
            inside = False
        elif not inside or opcode in {
            0x0006, 0x0206, 0x0406, 0x0221, 0x04BC,  # formula, array and shared formula
            0x0018, 0x0023, 0x01B8, 0x01BA, 0x002F,  # name, external name, hyperlink and encryption
        } or (opcode == 0x01AE and (size != 4 or chunk[2:] != b"\x01\x04")):  # foreign SUPBOOK
            raise ValueError("XLS 含公式、名称、外部链接、加密或无效记录")
    if inside or substreams < 2:
        raise ValueError("XLS BIFF8 缺少完整工作簿或工作表")


def xls_card_table(sheet: Any, datemode: object, expansion: OutputBudget):
    day_system = bool(datemode) if type(datemode) is int and datemode in (0, 1) else None
    cell_type = getattr(sheet, "cell_type", None)

    def read_cells(
        values: list[Any], number: int, _fields: dict[str, str] | None, biblio_columns: dict[str, BiblioColumn],
    ) -> dict[str, Any]:
        cells: dict[str, Any] = {}
        for index, value in enumerate(values):
            column = batch_column(index + 1)
            if column in biblio_columns and isinstance(value, (int, float)):
                kind = cell_type(number - 1, index) if cell_type is not None else None
                # xlrd cell types 2/3/4 are number/date/boolean. An error is never source text.
                if kind not in {None, 2, 3, 4}:
                    raise ValueError(f"{sheet.name} 第 {number} 行的 {column} 列含错误值或未知单元格类型")
                value = BiblioCell(str(value), "xls_date" if kind == 3 else "scalar", day_system)
            cells[column] = value
        return cells

    rows = ((number + 1, sheet.row_values(number)) for number in range(sheet.nrows))
    yield from spreadsheet_table(rows, sheet.name, False, read_cells=read_cells, biblio_expansion=expansion)


def xls_batch(raw, preview, sheet_order, *, biblio_expansion: OutputBudget | None = None):
    try:
        xlrd = importlib.import_module("xlrd")
        compdoc = importlib.import_module("xlrd.compdoc")
    except ImportError as exc:
        raise ValueError("XLS 需要已安装的只读 xlrd 适配器，也可另存为 XLSX") from exc
    if not raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise ValueError("XLS 仅支持 OLE 容器内的普通 BIFF8 工作簿")
    diagnostics = io.StringIO()
    try:
        pkg = compdoc.CompDoc(raw, logfile=diagnostics)
        allowed = {"Workbook", "Book", "\x05SummaryInformation", "\x05DocumentSummaryInformation"}
        workbooks = []
        for entry in pkg.dirlist:
            if entry.etype == 2 and entry.name in allowed:
                if entry.name in {"Workbook", "Book"}:
                    workbooks.append(entry.name)
            elif entry.etype not in {0, 5}:
                raise ValueError("XLS 含不受支持的 OLE 子存储、宏或对象")
        if len(workbooks) != 1:
            raise ValueError("XLS 工作簿流缺失或重复")
        stream = pkg.get_named_stream(workbooks[0])
        if stream is None:
            raise ValueError("XLS 工作簿流缺失")
        guard_biff8(stream)
        # Preserve each row's actual width rather than padding headers to the widest data row.
        book = xlrd.open_workbook(file_contents=raw, on_demand=True, logfile=diagnostics, ragged_rows=True)
        try:
            for index in range(book.nsheets):
                sheet = book.sheet_by_index(index)
                length_check(sheet.ncols, MAX_BATCH_COLUMNS, "XLS 列数")
                length_check(sheet.nrows, MAX_BATCH_ROWS, "XLS 行数")
                sheet_order.append(sheet.name)
                if biblio_expansion is not None:
                    yield from xls_card_table(sheet, getattr(book, "datemode", None), biblio_expansion)
                    continue
                rows = ((number + 1, {batch_column(col + 1): value
                                       for col, value in enumerate(sheet.row_values(number))})
                        for number in range(sheet.nrows))
                yield from spreadsheet_table(rows, sheet.name, preview)
        finally:
            book.release_resources()
    except (xlrd.XLRDError, compdoc.CompDocError, UnicodeError, IndexError, struct.error, AssertionError) as exc:
        raise ValueError("XLS 工作簿损坏或不受支持") from exc


def batch_json_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("JSON 含重复字段")
        obj[key] = value
    return obj


def reject_json_constant(value):
    raise ValueError(f"JSON 不支持非有限数值 {value}")


JSON_BATCH_LIST_METADATA = frozenset({"source", "schema", "count", "total"})
JSON_BATCH_MARKER_ATTRIBUTES = frozenset({"id", "class", "type", "itemtype", "typeof", "itemprop", "property"})


def json_has_unmapped_fields(item):
    # A flat document can carry scalar metadata, but cannot have a second structured scope.
    for key, value in item.items():
        marker = batch_marker_local(batch_marker_text(key))
        if isinstance(value, (dict, list)) or (marker in BATCH_MARKER_NAMES
                                              and batch_header_key(key) not in BATCH_HEADER_FIELDS):
            return True
        if marker in JSON_BATCH_MARKER_ATTRIBUTES and isinstance(value, str) and any(
            batch_has_qualified_marker(token) for token in value.split()
        ):
            return True
    return False


def json_batch(raw, preview):
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=batch_json_object, parse_constant=reject_json_constant)
    if isinstance(data, dict):
        containers = data.keys() & {"records", "patents"}
        if len(containers) > 1:
            raise ValueError("JSON 有多个文献列表，需要明确映射")
        if containers:
            key = next(iter(containers))
            outside = {name: value for name, value in data.items() if name != key}
            if any(name not in JSON_BATCH_LIST_METADATA or isinstance(value, (dict, list))
                   for name, value in outside.items()):
                yield BatchRowProblem("JSON", 0, "JSON 文献列表外还有归属不明的文献或容器，文献数量待核", False)
            data = data[key]
        elif any(batch_header_key(key) in BATCH_HEADER_FIELDS for key in data):
            data = [data]
        else:
            raise ValueError("JSON 顶层不是可识别的文献对象或文献列表，需要明确映射")
    if not isinstance(data, list) or not data:
        raise ValueError("JSON 需要明确的文献对象或文献列表")
    length_check(len(data), MAX_BATCH_RECORDS, "JSON 批量项目数")
    for row, item in enumerate(data, 1):
        if (not isinstance(item, dict) or json_has_unmapped_fields(item)
                or not any(batch_header_key(key) in BATCH_HEADER_FIELDS for key in item)):
            yield BatchRowProblem("JSON", 0, f"JSON 第 {row} 项不是归属明确的平坦文献，文献数量待核", False)
            continue
        try:
            columns = batch_fields({key: key for key in item}, f"JSON 第 {row} 项", require_identity=False)
            if not {"publication", "title"} <= columns.keys():
                raise ValueError(f"JSON 第 {row} 项 缺少公开(公告)号或标题字段，需要明确映射")
            yield batch_record({field: item[key] for field, key in columns.items()}, columns, "JSON", row, preview)
        except BatchMappingError as exc:
            yield BatchRowProblem("JSON", 0, str(exc), False)
        except ValueError as exc:
            yield BatchRowProblem("JSON", row, str(exc))


def xml_local(elem):
    return elem.tag.rsplit("}", 1)[-1]


def xml_batch_text(elem):
    # Preserve inline markup text in order and delimit adjacent claims/paragraphs.
    block_tags = {"claim", "p", "paragraph", "heading", "section", "claim-text"}
    text = elem.text or ""
    chunks = [text]
    for child in elem:
        block = xml_local(child) in block_tags
        if block and chunks[-1] and not chunks[-1].endswith(("\n", "\r")):
            chunks.append("\n")
        chunks.append(xml_batch_text(child))
        if block and child.tail and child.tail.strip() and not child.tail.startswith(("\n", "\r")):
            chunks.append("\n")
        chunks.append(child.tail or ("\n" if block else ""))
    if len(chunks) > 1 and chunks[-1] == "\n" and elem[-1].tail is None:
        chunks.pop()
    return "".join(chunks)


def xml_publication(elem):
    ids = [child for child in elem if xml_local(child) == "document-id"]
    if len(ids) > 1:
        raise BatchMappingError("专利 XML 的公开文献身份不唯一，需要明确映射")
    if not ids:
        raise ValueError("专利 XML 的公开文献身份缺失，需要明确映射")
    parts = {}
    for child in ids[0]:
        label = xml_local(child)
        if label in {"country", "doc-number", "kind"}:
            if label in parts or len(child):
                raise ValueError("专利 XML 的公开文献身份字段歧义")
            parts[label] = (child.text or "").strip()
    if not parts.get("country") or not parts.get("doc-number"):
        raise ValueError("专利 XML 缺少出版国或公开号，需要明确映射")
    publication = parts["country"] + parts["doc-number"]
    _, version = batch_identity(publication)
    supplied = parts.get("kind", "")
    check_batch_version(supplied, version or None, "专利 XML 的 document-id")
    return publication if version else publication + supplied


XML_BATCH_ROW_TAGS = frozenset({"patent", "record", "patent-document", "us-patent-grant", "us-patent-application"})
XML_BATCH_CONTAINER_TAGS = frozenset({"patents", "records", "patent-documents"})
XML_BATCH_BIBLIOGRAPHY = frozenset({"bibliographic-data", "us-bibliographic-data-grant",
                                     "us-bibliographic-data-application"})
XML_BATCH_INLINE = frozenset({"b", "bold", "em", "i", "italic", "small", "span", "strong", "sub", "sup", "u",
                               "underline", "br", "claim-ref", "figref", "fig-ref", "xref"})
XML_BATCH_BODY = XML_BATCH_INLINE | {"p", "paragraph", "heading", "section", "title", "claim", "claim-text",
                                      "list", "list-item", "ul", "ol", "li"}
XML_BATCH_REFERENCE_GROUPS = frozenset({"references-cited", "us-references-cited", "citations"})
XML_BATCH_REFERENCES = frozenset({"citation", "us-citation", "patcit", "nplcit", "patent-citation", "reference",
                                  "patent-reference", "parent-doc", "child-doc", "related-document",
                                  "related-publication", "application-reference"})
XML_BATCH_ID_PARTS = frozenset({"country", "doc-number", "kind", "date", "name"})
XML_BATCH_ATTRIBUTES = frozenset({"id", "idref", "num", "n", "lang", "style", "class", "align", "list-type",
                                  "appl-type", "{http://www.w3.org/XML/1998/namespace}lang",
                                  "{http://www.w3.org/XML/1998/namespace}space"})
BATCH_PUBLICATION_MARKERS = frozenset({"publicationreference", "documentid", "docnumber"})
BATCH_MARKER_NAMES = (
    BATCH_CONTAINER_NAMES | frozenset(BATCH_HEADER_FIELDS) | BATCH_PUBLICATION_MARKERS
    | frozenset(batch_header_key(tag) for tag in XML_BATCH_ROW_TAGS | XML_BATCH_CONTAINER_TAGS | XML_BATCH_BIBLIOGRAPHY)
)


def batch_marker_text(value):
    # Decode marker spellings for ambiguity checks only. Field mapping still uses the supported syntax.
    normalized = unicodedata.normalize("NFKC", unescape(value))
    return unicodedata.normalize("NFKC", unescape(unquote(normalized)))


def batch_marker_local(value):
    token = value.strip()
    if token.startswith("[") and token.endswith("]"):
        token = token[1:-1].strip()
    local = token.rstrip("/#:").rsplit("}", 1)[-1].rsplit("/", 1)[-1].rsplit("#", 1)[-1].rsplit(":", 1)[-1]
    return batch_header_key(local.lstrip("@"))


def batch_has_qualified_marker(value):
    key = batch_marker_local(batch_marker_text(value))
    return key in BATCH_MARKER_NAMES and key != batch_header_key(value)


def batch_class_has_document(value):
    return any(batch_marker_local(token) in BATCH_MARKER_NAMES for token in batch_marker_text(value).split())


def xml_batch_attributes_valid(elem):
    return (elem.attrib.keys() <= XML_BATCH_ATTRIBUTES and not batch_class_has_document(elem.get("class", ""))
            and not batch_has_qualified_marker(elem.get("id", "")))


def xml_children_only(elem):
    return not (elem.text or "").strip() and all(not (child.tail or "").strip() for child in elem)


def xml_document_id_valid(elem):
    return (xml_batch_attributes_valid(elem) and xml_children_only(elem) and
            all(xml_local(child) in XML_BATCH_ID_PARTS and not len(child) and xml_batch_attributes_valid(child)
                for child in elem))


def xml_publication_reference_valid(elem):
    return (xml_batch_attributes_valid(elem) and xml_children_only(elem) and
            all(xml_local(identity) == "document-id" and xml_document_id_valid(identity) for identity in elem))


def xml_reference_valid(elem):
    if not xml_batch_attributes_valid(elem) or (len(elem) and not xml_children_only(elem)):
        return False
    if xml_local(elem) in XML_BATCH_REFERENCE_GROUPS:
        return xml_children_only(elem) and all(xml_local(child) in XML_BATCH_REFERENCES and xml_reference_valid(child)
                                               for child in elem)
    for child in elem:
        name = xml_local(child)
        if name in XML_BATCH_REFERENCES:
            valid = xml_reference_valid(child)
        elif name == "document-id":
            valid = xml_document_id_valid(child)
        elif name == "publication-reference":
            valid = xml_publication_reference_valid(child)
        elif (BATCH_HEADER_FIELDS.get(batch_header_key(name)) in {"publication", "title", "version"}
              or batch_header_key(name) in BATCH_PUBLICATION_MARKERS
              or name in XML_BATCH_ID_PARTS | {"category", "cited-by", "rel-passage", "othercit"}):
            valid = xml_text_valid(child, XML_BATCH_INLINE)
        else:
            valid = False
        if not valid:
            return False
    return True


def xml_text_valid(elem, markup, *, references=False):
    if not xml_batch_attributes_valid(elem):
        return False
    for child in elem:
        name = xml_local(child)
        if references and name in XML_BATCH_REFERENCES | XML_BATCH_REFERENCE_GROUPS:
            if not xml_reference_valid(child):
                return False
        elif name not in markup or not xml_text_valid(child, markup, references=references):
            return False
    return True


def xml_batch_record(item, row, preview):
    if not xml_batch_attributes_valid(item) or not xml_children_only(item):
        raise BatchMappingError(f"专利 XML 第 {row} 项文献层含未支持的属性或文字")
    fields = []
    for child in item:
        label = xml_local(child)
        if label in XML_BATCH_BIBLIOGRAPHY:
            if not xml_batch_attributes_valid(child) or not xml_children_only(child):
                raise BatchMappingError(f"专利 XML 第 {row} 项著录层含未支持的属性或文字")
            fields.extend((field, label + "/" + xml_local(field)) for field in child)
        else:
            fields.append((child, label))
    mapped = {}
    for child, label in fields:
        name = label.rsplit("/", 1)[-1]
        key = ("publication" if name == "publication-reference"
               else BATCH_HEADER_FIELDS.get(batch_header_key(name)))
        if key is None:
            if name in XML_BATCH_REFERENCES | XML_BATCH_REFERENCE_GROUPS and xml_reference_valid(child):
                continue
            raise BatchMappingError(f"专利 XML 第 {row} 项含未支持的文献字段或引文层次")
        if name == "publication-reference":
            valid = xml_publication_reference_valid(child)
        elif key in {"publication", "version"}:
            valid = not len(child) and xml_batch_attributes_valid(child)
        elif key == "title":
            valid = xml_text_valid(child, XML_BATCH_INLINE)
        else:
            valid = xml_text_valid(child, XML_BATCH_BODY, references=True)
        if not valid:
            raise BatchMappingError(f"专利 XML 第 {row} 项的 {key} 含归属不明的属性或层次")
        if key in mapped:
            raise BatchMappingError(f"专利 XML 第 {row} 项的 {key} 字段重复，需要明确映射")
        mapped[key] = child, label
    if not {"publication", "title"} <= mapped.keys():
        raise ValueError(f"专利 XML 第 {row} 项缺少明确的公开号或标题字段")
    columns = {key: label for key, (_, label) in mapped.items()}
    values = {key: xml_publication(child) if xml_local(child) == "publication-reference" else xml_batch_text(child)
              for key, (child, _) in mapped.items() if not preview or key in BATCH_PREVIEW_FIELDS}
    return batch_record(values, columns, "XML", row, preview)


def xml_batch(raw, preview):
    root = batch_xml(raw)
    tag = xml_local(root)
    if tag not in XML_BATCH_CONTAINER_TAGS and tag not in XML_BATCH_ROW_TAGS:
        raise ValueError("专利 XML 根元素不是可识别的文献或文献列表，需要明确映射")
    if tag in XML_BATCH_CONTAINER_TAGS:
        if not xml_batch_attributes_valid(root) or not xml_children_only(root):
            yield BatchRowProblem("XML", 0, "专利 XML 文献列表外层含未映射的属性或文字，文献数量待核", False)
        rows = list(root)
    else:
        rows = [root]
    length_check(len(rows), MAX_BATCH_RECORDS, "XML 批量项目数")
    for row, item in enumerate(rows, 1):
        if xml_local(item) not in XML_BATCH_ROW_TAGS:
            yield BatchRowProblem("XML", 0, f"专利 XML 第 {row} 项结构未映射，文献数量待核", False)
            continue
        try:
            yield xml_batch_record(item, row, preview)
        except BatchMappingError as exc:
            yield BatchRowProblem("XML", 0, str(exc), False)
        except ValueError as exc:
            yield BatchRowProblem("XML", row, str(exc))


HTML_BATCH_CELL_TAGS = frozenset({"a", "abbr", "b", "bdi", "bdo", "blockquote", "br", "cite", "code", "data", "dd",
                                  "del", "dfn", "div", "dl", "dt", "em", "i", "ins", "kbd", "li", "mark", "ol", "p",
                                  "pre", "q", "ruby", "rp", "rt", "s", "samp", "small", "span", "strong", "sub",
                                  "sup", "time", "u", "ul", "var", "wbr"})
HTML_BATCH_TABLE_GROUPS = frozenset({"thead", "tbody", "tfoot", "colgroup"})
HTML_BATCH_PAGE_TAGS = HTML_BATCH_CELL_TAGS | {"html", "head", "body", "title", "meta", "header", "main", "footer",
                                               "section", "h1", "h2", "h3", "h4", "h5", "h6", "hr"}
HTML_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
                            "source", "track", "wbr"})
HTML_BATCH_ATTRIBUTES = frozenset({"id", "class", "style", "title", "lang", "dir", "align", "valign",
                                   "width", "height"})
HTML_BATCH_TAG_ATTRIBUTES = {
    "a": {"href"}, "table": {"border", "cellpadding", "cellspacing"},
    "td": {"rowspan", "colspan", "headers"}, "th": {"rowspan", "colspan", "headers", "scope", "abbr"},
    "col": {"span"}, "colgroup": {"span"}, "meta": {"name", "content", "charset"},
}


def html_batch_attributes_valid(tag, attrs):
    allowed = HTML_BATCH_ATTRIBUTES | HTML_BATCH_TAG_ATTRIBUTES.get(tag, set())
    return all(key in allowed and (key != "class" or not batch_class_has_document(value or ""))
               and (key != "id" or not batch_has_qualified_marker(value or ""))
               for key, value in attrs)


class BatchHtmlTables(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.table = None
        self.row = None
        self.cell = None
        self.cell_tag = ""
        self.cell_markup = []
        self.records = 0
        self.row_unmapped = False
        self.table_unmapped = False
        self.table_group = None
        self.nested_tables = 0
        self.document_outside_tables = False
        self.unmapped_page_tags = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "iframe", "object", "embed", "link", "base", "form"} or any(
            key in {"src", "srcset", "action", "formaction"} or key.startswith("on")
            or (key in {"href", "xlink:href"} and value and not value.startswith("#"))
            for key, value in attrs
        ):
            raise ValueError("HTML 不支持活动内容或外部引用")
        if self.nested_tables:
            if tag == "table":
                self.nested_tables += 1
                length_check(self.nested_tables, 128, "HTML 嵌套表格深度")
            return
        attributes_valid = html_batch_attributes_valid(tag, attrs)
        if tag == "table":
            if self.cell is not None:
                self.row_unmapped = True
                self.nested_tables = 1
            elif self.table is not None:
                raise ValueError("HTML 不支持嵌套表格")
            else:
                self.table = []
                self.table_unmapped = not attributes_valid or bool(self.unmapped_page_tags)
                self.table_group = None
        elif tag == "tr":
            if self.table is None or self.row is not None:
                raise ValueError("HTML 表格行未正确闭合")
            self.row = []
            self.row_unmapped = not attributes_valid
            if self.table_group == "colgroup":
                self.table_unmapped = True
        elif tag in {"td", "th"}:
            if self.row is None or self.cell is not None or any(
                key in {"rowspan", "colspan"} and value != "1" for key, value in attrs
            ):
                raise ValueError("HTML 单元格未闭合或含跨行跨列，需要明确映射")
            self.cell, self.cell_tag = [], tag
            self.cell_markup = []
            self.row_unmapped |= not attributes_valid
        elif self.cell is not None:
            if tag not in HTML_BATCH_CELL_TAGS or not attributes_valid:
                self.row_unmapped = True
            elif tag == "br":
                self.cell.append("\n")
            elif tag not in HTML_VOID_TAGS:
                self.cell_markup.append(tag)
        elif self.row is not None:
            self.row_unmapped = True
        elif self.table is not None:
            if tag in HTML_BATCH_TABLE_GROUPS and self.table_group is None and attributes_valid:
                self.table_group = tag
            elif tag != "col" or self.table_group != "colgroup" or not attributes_valid:
                self.table_unmapped = True
        elif tag not in HTML_BATCH_PAGE_TAGS or not attributes_valid:
            self.document_outside_tables = True
            if tag not in HTML_VOID_TAGS:
                self.unmapped_page_tags.append(tag)

    def handle_endtag(self, tag):
        if self.nested_tables:
            if tag == "table":
                self.nested_tables -= 1
            return
        if tag in {"td", "th"}:
            if self.row is None or self.cell is None or self.cell_tag != tag:
                raise ValueError("HTML 单元格未正确闭合")
            self.row.append("".join(self.cell))
            length_check(len(self.row), MAX_BATCH_COLUMNS, "HTML 表格列数")
            self.row_unmapped |= bool(self.cell_markup)
            self.cell = None
        elif tag == "tr":
            if self.table is None or not self.row or self.cell is not None:
                raise ValueError("HTML 表格行无单元格或未正确闭合")
            self.table.append(None if self.row_unmapped else self.row)
            self.records += 1
            length_check(self.records, MAX_BATCH_RECORDS * 2, "HTML 表格行数")
            self.row = None
        elif tag == "table":
            if not self.table or self.row is not None:
                raise ValueError("HTML 表格为空或未正确闭合")
            self.tables.append(None if self.table_unmapped or self.table_group is not None else self.table)
            self.table = None
        elif self.cell is not None:
            if self.cell_markup and self.cell_markup[-1] == tag:
                self.cell_markup.pop()
            elif tag not in {"br", "wbr"}:
                self.row_unmapped = True
        elif self.row is not None:
            self.row_unmapped = True
        elif self.table is not None:
            if self.table_group == tag:
                self.table_group = None
            elif tag != "col":
                self.table_unmapped = True
        elif self.unmapped_page_tags and self.unmapped_page_tags[-1] == tag:
            self.unmapped_page_tags.pop()

    def handle_data(self, data):
        if self.nested_tables:
            return
        if self.cell is not None:
            if not self.row_unmapped:
                self.cell.append(data)
        elif self.table is not None and data.strip():
            raise ValueError("HTML 表格含单元格外的文字，需要明确映射")


def html_batch_cells(cells, number, columns):
    if columns is None and any(batch_has_qualified_marker(label) for label in cells.values()):
        raise ValueError(f"HTML 第 {number} 行含归属不明的限定表头")
    return cells


def html_batch(raw, preview):
    parser = BatchHtmlTables()
    parser.feed(raw.decode("utf-8-sig"))
    parser.close()
    if parser.table is not None or not parser.tables:
        raise ValueError("HTML 需要完整且可映射的专利表格")
    for index, table in enumerate(parser.tables, 1):
        name = f"HTML 表 {index}"
        if table is None:
            yield BatchRowProblem(name, 0, f"{name} 含未支持的属性或表格层次，文献数量待核", False)
            continue
        rows = (BatchRowProblem(name, 0, f"{name} 第 {n} 行含归属不明的结构，文献数量待核", False)
                if row is None else (n, {batch_column(col): value for col, value in enumerate(row, 1)})
                for n, row in enumerate(table, 1))
        yield from spreadsheet_table(rows, name, preview, read_cells=html_batch_cells)
    if parser.document_outside_tables:
        yield BatchRowProblem("HTML", 0, "HTML 表格外还有归属不明的文献结构，文献数量待核", False)


CARD_HAN = re.compile(r"[\u3400-\u9fff\U00020000-\U000323af]")
CARD_BODY_HEADING = re.compile(
    r"^[ \t]*(?:[一二三四五六七八九十0-9]+[、.．][ \t]*)?"
    r"(?:技术领域|背景技术|发明内容|实用新型内容|附图说明|具体实施方式|详细实施方式|"
    r"实施例(?:[一二三四五六七八九十0-9]+)?)(?=[ \t:：\r\n]|$)", re.MULTILINE,
)
CARD_ABSTRACT_HEADING = re.compile(r"[ \t]*(?:(?:English[ \t]+)?Abstract|英文摘要)(?:[ \t]*[:：]|[ \t]*$)",
                                   re.IGNORECASE)
CARD_CHINESE_ABSTRACT = re.compile(r"^[ \t]*(?:(?:中文)?摘要(?:[ \t]*[:：\r\n]|[ \t]*$)|[（(]57[)）])", re.MULTILINE)
CARD_ENGLISH_INTRO = re.compile(
    r"(?i)(?:The present (?:invention|disclosure|application)|This invention|The invention|"
    r"Provided is|(?:A|An) [^.\n]{1,120} (?:is|are) (?:disclosed|provided))\b",
)
CARD_TRUNCATION_MARKER = re.compile(
    r"[\[【（(](?:\s*(?:(?:正文|文本|内容)?(?:已|被)?截断|truncated|\.{3}|…+)\s*)[\]】）)]$"
    r"|(?:^|\n)[ \t]*(?:内容已截断|文本已截断|此处截断|\.{3}|……)$", re.IGNORECASE,
)
CARD_CLAIM_LEAD = re.compile(r"(?:其特征在于|包括|包含|由以下|如下|分别为|设有|连接于|"
                             r"其中|所述|以及|或者|和|或|与|及|[,，、:：;；])$")
CARD_BARE_CLAIM_NUMBER = re.compile(r"(?:^|\n)[ \t]*(?:权利要求[ \t]*)?[0-9０-９]+[.．、:：)]?$")
CARD_TABLE_TITLE = re.compile(
    r"[ \t]*表[ \t]*[0-9０-９一二三四五六七八九十]+([^。！？|\t]*)",
)
CARD_TABLE_REFERENCE = ("所示", "显示", "给出", "列出", "可见", "中", "及", "与", "和", "的", "为")
CARD_TABLE_ROW = re.compile(r"\||│|\t|\S {2,}\S|^\s*\S+\s+[-+−]?\d+(?:[.,]\d+)?(?:\s*\S+)?\s*$")


def card_english_tail(text: str) -> tuple[int, int] | None:
    end = len(text.rstrip())
    start = cursor = end
    heading = None
    for line in reversed(text[:end].splitlines(keepends=True)):
        cursor -= len(line)
        if CARD_ABSTRACT_HEADING.match(line):
            heading = cursor
            break
        if CARD_HAN.search(line):
            break
        if line.strip():
            start = cursor
    if heading is not None:
        start = heading
    if not 0 < start < end:
        return None
    body, tail = text[:start], text[start:end]
    marker = CARD_ABSTRACT_HEADING.match(tail)
    english = tail[marker.end():].lstrip() if marker else tail.lstrip()
    if CARD_HAN.search(english) or len(re.findall(r"\b[A-Za-z]{2,}\b", english)) < 6:
        return None
    if not marker and not CARD_ENGLISH_INTRO.match(english):
        return None
    chinese_chars = len(CARD_HAN.findall(body))
    if chinese_chars < 8 or chinese_chars * 3 < len(re.findall(r"[A-Za-z]", body)):
        return None
    last_section = max((match.start() for match in CARD_BODY_HEADING.finditer(body)), default=-1)
    last_abstract = max((match.start() for match in CARD_CHINESE_ABSTRACT.finditer(body)), default=-1)
    if last_abstract > last_section or (last_section < 0 and chinese_chars < 24):
        return None
    return start, end


def card_unclosed_claim_bracket(text: str) -> int | None:
    pairs = {"(": ")", "[": "]", "{": "}", "【": "】", "〔": "〕"}
    translations = str.maketrans("（）［］｛｝", "()[]{}")
    opened: list[tuple[str, int]] = []
    for index, char in enumerate(text.translate(translations)):
        if char in pairs:
            opened.append((pairs[char], index))
        elif opened and char == opened[-1][0]:
            opened.pop()
    return opened[-1][1] if opened else None


def card_truncation(
    text: str, field: str, *, full_length: int, removed_tail: bool = False,
) -> tuple[str, int, int, str] | None:
    end = len(text.rstrip())
    body = text[:end]
    if marker := CARD_TRUNCATION_MARKER.search(body):
        return "confirmed_missing", marker.start(), end, "原文末尾带有明确的截断标记"
    if full_length >= 32700:
        return "suspect", max(0, end - 40), end, "原文字数接近或达到电子表格单元格长度上限"
    if field == "claims":
        if number := CARD_BARE_CLAIM_NUMBER.search(body):
            return "suspect", number.start(), end, "末尾有权项号，未见该项文字"
        if (opener := card_unclosed_claim_bracket(body)) is not None:
            return "suspect", opener, end, "权项末尾有未闭合括号"
    chinese = CARD_HAN.search(body[-400:]) is not None
    if not chinese:
        return None
    if (field == "claims" or removed_tail or end >= 1200) and (lead := CARD_CLAIM_LEAD.search(body)):
        return "suspect", lead.start(), end, "正文收在连接标点或引导词处"
    if field == "description" and end >= 1200 and re.search(r"[\u3400-\u9fff]$", body):
        last = re.split(r"[。！？.!?\r\n]", body[-400:])[-1].lstrip()
        if len(CARD_HAN.findall(last)) >= 12 and not card_is_table_title(last):
            return "suspect", end - len(last), end, "中文说明书有效正文的末句未见结束标点"
    return None


def card_is_table_title(line: str) -> bool:
    match = CARD_TABLE_TITLE.fullmatch(line)
    return bool(match and not match[1].lstrip().startswith(CARD_TABLE_REFERENCE))


def card_empty_tables(text: str) -> Iterator[tuple[int, int]]:
    lines = text.splitlines(keepends=True)
    start = 0
    for index, line in enumerate(lines):
        title = line.rstrip()
        if card_is_table_title(title):
            next_row = index + 1
            while next_row < len(lines) and not lines[next_row].strip():
                next_row += 1
            if next_row == len(lines) or CARD_TABLE_ROW.search(lines[next_row]) is None:
                yield start, start + len(title)
        start += len(line)


CARD_INID_LABEL = re.compile(r"[（(]([0-9]{2})[)）]")
CARD_ID_LABEL = re.compile(
    r"(?P<parent_application>分案原申请(?:号|数据)|原申请号|母案申请号|parent application(?: number)?)"
    r"|(?P<parent_filing_date>原申请日|母案申请日|parent filing date)"
    r"|(?P<embedded_publication>公开[（(]公告[)）]号|公开公告号|申请公布号|授权公告号|专利公开号|公开号|公告号|"
    r"publication (?:number|no\.?))"
    r"|(?P<application_number>申请号|application (?:number|no\.?))"
    r"|(?P<filing_date_embedded>申请日|filing date|application date)", re.IGNORECASE,
)
CARD_INID_FIELDS = {"10": "embedded_publication", "11": "embedded_publication", "21": "application_number",
                    "22": "filing_date_embedded", "62": "parent_application"}
CARD_PUBLICATION_VALUE = re.compile(
    r"[A-Z]{2}[ -]*[0-9]+(?:[./-][0-9]+)*(?:[ -]*[A-Z][0-9]?)?(?![0-9A-Z])", re.IGNORECASE,
)
CARD_APPLICATION_VALUE = re.compile(r"(?:[A-Z]{2}[ -]*)?[0-9]{4,}(?:\.[0-9X])?(?![0-9A-Z])", re.IGNORECASE)
CARD_DATE_VALUE = re.compile(r"([0-9]{4})[-/.年]([0-9]{1,2})[-/.月]([0-9]{1,2})日?(?![0-9])")
CARD_BIBLIO_END = re.compile(
    r"^[ \t]*(?:[（(]57[)）]|(?:摘要|权利要求书|Abstract|Background(?: of the invention)?)"
    r"(?=[ \t]*[:：\r\n]|[ \t]*$)|(?:现有技术|对比文件|引用文献)(?=[ \t:：\r\n]|$))",
    re.MULTILINE | re.IGNORECASE,
)


def card_filing_date(value: str) -> str | None:
    if match := CARD_DATE_VALUE.fullmatch(value.strip()):
        year, month, day = map(int, match.groups())
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            return None
    return None


def card_header_value(field: str, value: str) -> tuple[str, int] | None:
    if field == "embedded_publication":
        match = CARD_PUBLICATION_VALUE.match(value)
        if match and match[0][:2].upper() in BATCH_COUNTRIES:
            return match[0].upper(), match.end()
    elif field in {"application_number", "parent_application"}:
        if match := CARD_APPLICATION_VALUE.match(value):
            return match[0], match.end()
    elif (match := CARD_DATE_VALUE.match(value)) and not re.match(r"[Tt ]+[0-9]", value[match.end():]):
        return card_filing_date(match[0]) or match[0], match.end()
    return None


CARD_HEADER_AMBIGUITY = "说明书首部存在不同的"


def card_identity_header(description: str) -> tuple[dict[str, dict[str, list[int]]], list[int] | None, bool]:
    prefix = description[:1500]
    for boundary in (CARD_BODY_HEADING, CARD_BIBLIO_END):
        if heading := boundary.search(prefix):
            prefix = prefix[:heading.start()]
    fields: dict[str, dict[str, list[int]]] = {}
    evidence: list[tuple[int, int]] = []
    divisional = False
    offset = 0
    lines = prefix.splitlines(keepends=True)
    for index, raw_line in enumerate(lines):
        line = raw_line.rstrip("\r\n")
        start = len(line) - len(line.lstrip())
        # INID subfields can share one line. Free-text labels must start a line.
        codes = list(CARD_INID_LABEL.finditer(line, start)) if CARD_INID_LABEL.match(line, start) else []
        parts = [(CARD_INID_FIELDS[code[1]], code.start(), code.end(),
                  codes[index + 1].start() if index + 1 < len(codes) else len(line))
                 for index, code in enumerate(codes) if code[1] in CARD_INID_FIELDS]
        if not parts and (label := CARD_ID_LABEL.match(line, start)) and label.lastgroup:
            parts = [(label.lastgroup, start, label.end(), len(line))]
        for field, left, value_start, right in parts:
            # INID codes can be followed by a written label, colon, or bare value.
            remaining = line[value_start:right]
            label_start = right - len(remaining.lstrip())
            if (label := CARD_ID_LABEL.match(line, label_start, right)) and label.lastgroup == field:
                value_start = label.end()
            remainder = line[value_start:right]
            value = remainder.lstrip(" \t:：")
            value_offset = offset + right - len(value)
            if not value and right == len(line) and index + 1 < len(lines):
                following = lines[index + 1]
                value = following.lstrip().rstrip("\r\n")
                value_offset = offset + len(raw_line) + len(following) - len(following.lstrip())
            parsed = card_header_value(field, value)
            if parsed and (value_offset + parsed[1] < 1500 or len(description) <= 1500):
                span = (offset + left, value_offset + parsed[1])
                fields.setdefault(field, {}).setdefault(parsed[0], list(span))
                evidence.append(span)
                if (field == "parent_application" and (matched_date := CARD_DATE_VALUE.search(value, parsed[1]))
                        and (normalized := card_filing_date(matched_date[0]))):
                    date_span = (offset + left, value_offset + matched_date.end())
                    fields.setdefault("parent_filing_date", {}).setdefault(normalized, list(date_span))
                    evidence.append(date_span)
            if field in {"parent_application", "parent_filing_date"}:
                divisional = True
                evidence.append((offset + left, offset + right))
        offset += len(raw_line)
    span = [min(left for left, _ in evidence), max(right for _, right in evidence)] if evidence else None
    return fields, span, divisional


def card_identity_facts(record: dict[str, Any], description: str) -> list[dict[str, Any]]:
    publication = record.get("publication", "")
    if not isinstance(publication, str) or not publication.upper().startswith(("HK", "WO")):
        return []
    header, span, divisional = card_identity_header(description)
    if span is None:
        return []
    biblio = record.get("biblio", {})
    filing_date = biblio.get("filing_date")
    filing_meta = record.get("biblio_meta", {}).get("filing_date", {})
    table_date = card_filing_date(filing_date) if filing_date and not filing_meta.get("suspect_reason") else None
    values = {field: next(iter(alternatives)) if len(alternatives) == 1 else None
              for field, alternatives in header.items()}
    publication_embedded = values.get("embedded_publication")
    date_embedded = values.get("filing_date_embedded")
    events: list[tuple[str, str]] = []
    if publication_embedded and re.sub(r"[ ./-]", "", publication_embedded.upper()) != re.sub(
        r"[ ./-]", "", publication.upper(),
    ):
        events.append(("embedded_pub_mismatch", "表内公开号与说明书首部明确标注的内嵌公开号不一致"))
    if table_date and date_embedded and card_filing_date(date_embedded) not in {None, table_date}:
        events.append(("filing_date_mismatch", "表内申请日与说明书首部标注的申请日不一致，需核对日期所指的申请"))
    if divisional:
        events.append(("divisional_notice", "说明书首部标注了分案原申请信息，需核对分案的实际递交记录"))
    fields = {"embedded_publication": "内嵌公开号", "application_number": "申请号",
              "filing_date_embedded": "内嵌申请日", "parent_application": "原申请号", "parent_filing_date": "原申请日"}
    ambiguities = [
        (field, value, position) for field, alternatives in header.items() if len(alternatives) > 1
        for value, position in alternatives.items()
    ]
    if not events and not ambiguities:
        events.append(("unknown", "说明书首部有著录信息，现有字段不足以确认文献身份关系"))
    base = {"table_pub": publication, "embedded_publication": publication_embedded,
            "application_number": values.get("application_number", biblio.get("application_number")),
            "filing_date_table": table_date or filing_date, "filing_date_embedded": date_embedded,
            "parent_application": values.get("parent_application"), "parent_filing_date": values.get("parent_filing_date")}
    facts = [{**base, "conflict_type": code, "span": span.copy(), "detail": detail} for code, detail in events]
    facts.extend(
        {**base, field: value, "conflict_type": "unknown", "span": position,
         "detail": f"{CARD_HEADER_AMBIGUITY}{fields[field]}，该字段归属待核"}
        for field, value, position in sorted(ambiguities, key=lambda item: item[2])
    )
    return [dict(fact, fact_id=f"ID{index:02d}") for index, fact in enumerate(facts, 1)]


def detect_card_record_defects(record: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Locate source evidence using offsets in the original fields after removing a leading BOM."""
    defects: list[dict[str, Any]] = []
    # The separate W2 candidate supplies the shared constant when integrated.
    rules_version = getattr(workflow_v2, "CARD_RULES_VERSION", 1)
    defect_size = 0

    def add(code: str, kind: str, field: str, start: int, end: int, detail: str) -> None:
        nonlocal defect_size
        defect = {"id": f"D{len(defects) + 1:02d}", "rules_version": rules_version, "code": code,
                  "kind": kind, "severity": "medium" if code == "foreign_english_tail" else "high",
                  "field": field, "start": start, "end": end, "detail": detail}
        defect_size += len(canonical(defect))
        length_check(defect_size, MAX_BATCH_BYTES, "原件疑点容量")
        defects.append(defect)

    description = record.get("description", "").removeprefix("\ufeff")
    claims = record.get("claims", "").removeprefix("\ufeff")
    tail = card_english_tail(description)
    body = description
    if tail:
        add("foreign_english_tail", "suspect", "description", *tail, "中文说明书末尾另有独立英文摘要块")
        body = description[:tail[0]]
    for field, value, length, removed in (("description", body, len(description), bool(tail)),
                                          ("claims", claims, len(claims), False)):
        if truncation := card_truncation(value, field, full_length=length, removed_tail=removed):
            kind, start, end, detail = truncation
            add(f"{field}_truncated", kind, field, start, end, detail)
    for field, value in (("description", body), ("claims", claims)):
        for start, end in card_empty_tables(value):
            add("empty_table_placeholder", "confirmed_missing", field, start, end, "表题之后未见表体行")
    facts = card_identity_facts(record, description)
    for fact in facts:
        if (fact["conflict_type"] in {"embedded_pub_mismatch", "filing_date_mismatch"}
                or fact["detail"].startswith(CARD_HEADER_AMBIGUITY)):
            start, end = fact["span"]
            add("identity_conflict", "suspect", "description", start, end, fact["detail"])
    return defects, facts


def batch_records(path: Path, *, preview=False) -> list[dict]:
    """Read one batch file, or report safe partial rows if rows or worksheet mappings fail."""
    return _batch_records(path, preview=preview)


def batch_records_extended(
    path: Path, *, preview: bool = False, card_mode: bool = False, raw_bytes: bytes | None = None,
) -> list[dict[str, Any]]:
    """Read an existing batch source with optional card fields and pre-read source bytes."""
    return _batch_records(path, preview=preview, card_mode=card_mode and not preview, raw_bytes=raw_bytes)


def _batch_records(
    path: Path, *, preview: bool, card_mode: bool = False, raw_bytes: bytes | None = None,
) -> list[dict[str, Any]]:
    suffix = path.suffix.lower()
    if suffix not in BATCH_EXTENSIONS:
        raise ValueError("批量资料格式不受支持；可用 CSV、TSV、XLSX、可选 XLS、结构化 JSON/XML/HTML")
    try:
        if ".." in path.parts:
            raise ValueError("批量资料路径不允许目录穿越")
        reject_reparse_ancestors(path)
        if not path.is_file():
            raise ValueError("批量资料必须是单个普通文件")
        raw = bounded_bytes(path, MAX_BATCH_BYTES) if raw_bytes is None else raw_bytes
        if raw_bytes is not None:
            length_check(len(raw), MAX_BATCH_BYTES, path.name)
        spreadsheets = {".xlsx": xlsx_batch, ".xls": xls_batch}
        handlers = {".json": json_batch, ".xml": xml_batch, ".html": html_batch, ".htm": html_batch}
        sheet_order: list[str] = []
        expansion = OutputBudget({"max_text_bytes": MAX_BATCH_BYTES}) if card_mode else None
        if suffix in {".csv", ".tsv"}:
            rows = delimited_batch(raw, "," if suffix == ".csv" else "\t", preview, biblio_expansion=expansion)
        elif suffix in spreadsheets:
            rows = spreadsheets[suffix](raw, preview, sheet_order, biblio_expansion=expansion)
        else:
            rows = handlers[suffix](raw, preview)
        records: list[dict[str, Any]] = []
        problems: list[BatchRowProblem] = []
        text_size = row_count = 0
        for record in rows:
            if not isinstance(record, BatchRowProblem) or record.row > 0:
                row_count += 1
                length_check(row_count, MAX_BATCH_RECORDS, "批量文献行数")
            if isinstance(record, BatchRowProblem):
                problems.append(record)
                continue
            text_size += sum(len(record.get(field, "").encode("utf-8")) if card_mode else len(record.get(field, ""))
                             for field in BATCH_HEADERS)
            length_check(text_size, MAX_BATCH_BYTES, "批量文字字符数")
            if card_mode:
                if record["kind"] == "technical":
                    defects, facts = detect_card_record_defects(record)
                    if defects:
                        record["source_defects"] = defects
                    if facts:
                        record["identity_facts"] = facts
                for key in ("biblio", "biblio_meta", "source_defects", "identity_facts"):
                    if key in record:
                        text_size += len(bounded_canonical(record[key], MAX_BATCH_BYTES - text_size, "批量文字和扩展数据容量"))
            records.append(record)
        if problems:
            raise BatchRowsError(records, problems, sheet_order=sheet_order)
        if not records:
            raise ValueError("批量资料没有文献行")
        return records
    except (OSError, LookupError, RecursionError, UnicodeError, ET.ParseError, zipfile.BadZipFile,
            zlib.error, struct.error) as exc:
        raise ValueError(f"无法读入 {suffix} 批量资料：{exc}") from exc
