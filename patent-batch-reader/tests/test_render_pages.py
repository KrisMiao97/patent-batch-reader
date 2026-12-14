"""Render-cache checks with a fake backend and locally available real backends."""
from contextlib import contextmanager, redirect_stderr
import hashlib
import io
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import materials
import reader_tools


def synthetic_pdf():
    """Two pages, including a red swatch and a rotated crop box."""
    content = b"1 0 0 rg 8 8 32 16 re f\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 48 32] /Contents 5 0 R >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 70 52] /CropBox [2 3 52 39] /Rotate 90 >>",
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"endstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(pdf)


@contextmanager
def fake_pdf(name, handle, path):
    yield 4, path


def stub_render(name, adapter, document, page_number, dpi, output):
    bitmap = type("Bitmap", (), {"mode": "RGB", "width": 1, "height": 1, "stride": 4,
                                  "buffer": b"\xff\x00\x00\x00"})()
    materials.save_rgb_bitmap(output, bitmap)


class RenderPagesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.pdf = self.root / "教学.pdf"
        self.pdf.write_bytes(synthetic_pdf())
        self.cache = self.root / "cache"

    def stubbed(self):
        backend = patch.object(materials, "select_render_backend", return_value=("pypdfium2", "stub-1", None))
        document = patch.object(materials, "open_render_pdf", fake_pdf)
        render = patch.object(materials, "render_image", side_effect=stub_render)
        for stub in (backend, document, render):
            stub.start()
            self.addCleanup(stub.stop)
        return materials.render_image

    def test_page_spec_merges_duplicates_and_rejects_invalid_ranges(self):
        self.assertEqual(materials.parse_pages(" 3,1-2,2-4,6 ", 5), [(1, 4), (6, 6)])
        for spec in ("", "0", "-2", "3-1", "1,,2", "1.0", "1-2-3", "１２", "1-9999999999"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                materials.parse_pages(spec, 20)

    def test_out_of_range_and_limit_do_not_publish_or_render_pages(self):
        render = self.stubbed()
        for spec, limit, message in (("5", 20, "越界"), ("1-4", 2, "超过 --max-pages")):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, message):
                materials.render_pages(self.pdf, spec, self.cache, max_pages=limit)
        self.assertFalse(render.called)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_auto_order_and_explicit_backend_do_not_fall_back(self):
        with patch.object(materials, "probe_render_backend", side_effect=[ImportError(), ("2", "poppler")]) as probe:
            self.assertEqual(materials.select_render_backend("auto"), ("pdftoppm", "2", "poppler"))
            self.assertEqual([call.args[0] for call in probe.call_args_list], ["pypdfium2", "pdftoppm"])
        with patch.object(materials, "probe_render_backend", side_effect=ImportError()) as probe:
            with self.assertRaises(materials.RenderBackendUnavailable):
                materials.select_render_backend("pymupdf")
            probe.assert_called_once_with("pymupdf")

    def test_no_backend_errors_with_candidate_list_and_exit_two(self):
        with patch.object(materials, "probe_render_backend", side_effect=ImportError("test absent")), \
             redirect_stderr(io.StringIO()) as error:
            status = reader_tools.main(["render-pages", str(self.pdf), "--pages", "1",
                                        "--cache-dir", str(self.cache)])
        output = json.loads(error.getvalue())
        self.assertEqual(status, 2)
        self.assertEqual(output["candidate_backends"], ["pypdfium2", "pdftoppm", "pymupdf"])
        self.assertEqual(list(output["unavailable"]), output["candidate_backends"])
        self.assertFalse(self.cache.exists())

    def test_cache_hits_for_normalized_pages_and_detects_changed_png(self):
        render = self.stubbed()
        first = materials.render_pages(self.pdf, "2,1,2", self.cache)
        again = materials.render_pages(self.pdf, "1-2", self.cache)
        self.assertFalse(first["cache_hit"])
        self.assertTrue(again["cache_hit"])
        self.assertTrue(again["rendered_only"])
        self.assertEqual(first["pages"], again["pages"])
        self.assertEqual(render.call_count, 2)
        root = Path(first["cache_directory"])
        self.assertEqual(set(p.name for p in root.iterdir()), {"manifest.json", "page-0001.png", "page-0002.png"})
        png = root / first["pages"][0]["path"]
        png.write_bytes(png.read_bytes() + b"broken page")
        with self.assertRaisesRegex(ValueError, "渲染缓存损坏"):
            materials.render_pages(self.pdf, "1-2", self.cache)
        self.assertEqual(render.call_count, 2)

    def test_source_change_and_failure_leave_no_published_cache(self):
        render = self.stubbed()

        def changed(name, adapter, document, number, dpi, output):
            self.assertEqual(document.read_bytes(), synthetic_pdf())
            stub_render(name, adapter, document, number, dpi, output)
            self.pdf.write_bytes(b"changed after snapshot")

        render.side_effect = changed
        with self.assertRaisesRegex(ValueError, "PDF 字节在渲染期间变化"):
            materials.render_pages(self.pdf, "1", self.cache)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_real_pdf_renders_and_reuses_png_with_each_available_backend(self):
        available = []
        for backend in materials.RENDER_BACKENDS:
            try:
                materials.select_render_backend(backend)
            except materials.RenderBackendUnavailable:
                continue
            available.append(backend)
        if not available:
            self.skipTest("本机无可用的 pypdfium2、pdftoppm 或 PyMuPDF 渲染后端")
        for backend in available:
            with self.subTest(backend=backend):
                cmd = [sys.executable, "-B", "-X", "utf8", str(SKILL / "scripts/reader_tools.py"),
                       "render-pages", str(self.pdf), "--pages", "2,1", "--cache-dir", str(self.cache),
                       "--dpi", "72", "--backend", backend]
                run = subprocess.run(cmd, capture_output=True, encoding="utf-8")
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                result = json.loads(run.stdout)
                self.assertTrue(result["rendered_only"])
                self.assertEqual(result["identity"]["backend"], backend)
                self.assertEqual([(p["page"], p["width"], p["height"]) for p in result["pages"]],
                                 [(1, 48, 32), (2, 36, 50)])
                for page in result["pages"]:
                    png = Path(result["cache_directory"]) / page["path"]
                    self.assertEqual(hashlib.sha256(png.read_bytes()).hexdigest(), page["sha256"])
                hit = subprocess.run(cmd, capture_output=True, encoding="utf-8")
                self.assertEqual(hit.returncode, 0, hit.stdout + hit.stderr)
                self.assertTrue(json.loads(hit.stdout)["cache_hit"])
                beyond = cmd.copy()
                beyond[beyond.index("--pages") + 1] = "3"
                rejected = subprocess.run(beyond, capture_output=True, encoding="utf-8")
                self.assertEqual(rejected.returncode, 2)
                self.assertIn("越界", json.loads(rejected.stderr)["error"])
                if backend == "pypdfium2":
                    png = Path(result["cache_directory"]) / "page-0001.png"
                    # Our RGB encoder emits filter type 0. Verify red swatch and white paper.
                    data, index, blocks = png.read_bytes(), 8, []
                    while index < len(data):
                        length, kind = struct.unpack(">I4s", data[index:index + 8])
                        if kind == b"IDAT":
                            blocks.append(data[index + 8:index + 8 + length])
                        index += 12 + length
                    raw = zlib.decompress(b"".join(blocks))
                    center = 16 * (48 * 3 + 1) + 24 * 3 + 1
                    self.assertEqual(raw[center:center + 3], b"\xff\x00\x00")
                    self.assertEqual(raw[1:4], b"\xff\xff\xff")
        self.assertEqual(self.pdf.read_bytes(), synthetic_pdf())
