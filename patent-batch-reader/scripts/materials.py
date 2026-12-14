"""Local PDF/DOCX/text extraction, candidate preflight flags and verified cache."""
from contextlib import closing, contextmanager, nullcontext
import errno
import hashlib
import importlib
import importlib.metadata
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
from typing import NamedTuple
import re
import shutil
import struct
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from xml.parsers import expat
import zipfile
import zlib

from workflow_v2 import (canonical, digest_bytes, ensure_outside_skill_dir, fingerprint,
                         is_reparse, read_json, reject_reparse_ancestors)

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
