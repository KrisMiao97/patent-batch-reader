"""Render-cache checks with a fake backend and locally available real backends."""
import hashlib
import importlib
import importlib.util
import io
import json
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from contextlib import contextmanager, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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
        self.root = Path(temp.name).resolve()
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


class BatchRecordsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def source(self, suffix, content):
        path = self.root / ("batch" + suffix)
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return path

    def xlsx(self, *, sheet_change=None, extra=None, middle_rows=None):
        from zipfile import ZipFile

        main = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        owner = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
        pkg = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'
        types = 'xmlns="http://schemas.openxmlformats.org/package/2006/content-types"'
        xlsx_type = "application/vnd.openxmlformats-officedocument.spreadsheetml."
        headers = ["序号", "公开(公告)号", "标题", "申请日", "公开(公告)日", "当前申请(专利权)人",
                   "IPC分类号", "发明人", "申请号", "代理人", "代理机构", "权利要求", "说明书", "简单同族",
                   "3年内被引用数量"]
        strings = "".join(f"<si><t>{value}</t></si>" for value in headers)
        strings += ('<si><t>CN987654321A1</t></si><si><r><t>同名</t></r><r><t>示例</t></r>'
                    '<rPh sb="0" eb="1"><t>ignore</t></rPh></si>'
                    '<si><t xml:space="preserve">1. 托架&#13;\n2. 销 _x005F_</t></si>'
                    '<si><t>第1段&#13;\n第2段</t></si>')
        header = "<row r='1'>" + "".join(
            f'<c r="{col}1" t="s"><v>{index}</v></c>' for index, col in enumerate("ABCDEFGHIJKLMNO")) + "</row>"
        body = ('<row r="2"><c r="A2" t="n"><v>1</v></c><c r="B2" t="s"><v>15</v></c>'
                '<c r="C2" t="s"><v>16</v></c><c r="L2" t="s"><v>17</v></c><c r="M2" t="s"><v>18</v></c></row>')
        design = ('<row r="2"><c r="B2" t="inlineStr"><is><t>CN398765432S</t></is></c>'
                  '<c r="C2" t="s"><v>16</v></c><c r="L2" t="str"><v>-</v></c><c r="M2" t="str"><v>-</v></c></row>')
        parts = {
            "[Content_Types].xml": f"<Types {types}>" + "".join(
                f'<Override PartName="/xl/{name}" ContentType="{xlsx_type}{typ}+xml"/>'
                for name, typ in (("workbook.xml", "sheet.main"), ("sharedStrings.xml", "sharedStrings"),
                                  ("worksheets/sheet1.xml", "worksheet"), ("worksheets/sheet2.xml", "worksheet")))
            + "</Types>",
            "_rels/.rels": f'<Relationships {pkg}><Relationship Id="rId1" Target="xl/workbook.xml" '
                           f'Type="{owner}/officeDocument"/></Relationships>',
            "xl/workbook.xml": f'<workbook {main} xmlns:r="{owner}"><sheets>'
                               '<sheet name="发明" sheetId="1" r:id="r1"/>'
                               '<sheet name="外观" sheetId="2" r:id="r2"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": f"<Relationships {pkg}>" + "".join(
                f'<Relationship Id="{key}" Target="{target}" Type="{owner}/{typ}"/>'
                for key, target, typ in (("r1", "worksheets/sheet1.xml", "worksheet"),
                                        ("r2", "/xl/worksheets/sheet2.xml", "worksheet"),
                                        ("r3", "sharedStrings.xml", "sharedStrings")))
            + "</Relationships>",
            "xl/sharedStrings.xml": f"<sst {main}>{strings}</sst>",
            "xl/worksheets/sheet1.xml": f"<worksheet {main}><sheetData>{header}{body}</sheetData></worksheet>",
            "xl/worksheets/sheet2.xml": f"<worksheet {main}><sheetData>{header}{design}</sheetData></worksheet>",
        }
        if sheet_change:
            name = "xl/worksheets/sheet1.xml"
            parts[name] = parts[name].replace(*sheet_change)
        if middle_rows is not None:
            part = "worksheets/sheet3.xml"
            parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
                "</Types>", f'<Override PartName="/xl/{part}" ContentType="{xlsx_type}worksheet+xml"/></Types>'
            )
            parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(
                '<sheet name="外观"', '<sheet name="待核" sheetId="3" r:id="r4"/><sheet name="外观"'
            )
            parts["xl/_rels/workbook.xml.rels"] = parts["xl/_rels/workbook.xml.rels"].replace(
                "</Relationships>", f'<Relationship Id="r4" Target="{part}" Type="{owner}/worksheet"/></Relationships>'
            )
            parts[f"xl/{part}"] = f"<worksheet {main}><sheetData>{middle_rows}</sheetData></worksheet>"
        parts.update(extra or {})
        path = self.root / "batch.XLSX"
        with ZipFile(path, "w") as archive:
            for name, content in parts.items():
                archive.writestr(name, content)
        return path

    def test_xlsx_exact_spreadsheet_text_and_positions(self):
        path = self.xlsx()
        self.assertIn(".xlsx", materials.BATCH_EXTENSIONS)
        tech, design = materials.batch_records(path)
        self.assertEqual(
            (tech["publication"], tech["title"], tech["sheet"], tech["version"], tech["row"], tech["kind"]),
            ("CN987654321A1", "同名示例", "发明", "A1", 2, "technical"),
        )
        self.assertEqual(tech["columns"]["claims"], "L")
        self.assertEqual(tech["columns"]["description"], "M")
        self.assertEqual(tech["claims"], "1. 托架\r\n2. 销 _")
        self.assertEqual(tech["description"], "第1段\r\n第2段")
        self.assertIn("截断", " ".join(tech["warnings"]))
        self.assertEqual((design["kind"], design["version"], design["claims"], design["description"]),
                         ("design", "S", "-", "-"))
        self.assertEqual(design["warnings"], [])
        for preview, full in zip(materials.batch_records(path, preview=True), (tech, design), strict=True):
            self.assertEqual(preview, {k: v for k, v in full.items()
                                       if k not in {"claims", "description", "warnings"}} | {"warnings": []})
        if importlib.util.find_spec("openpyxl"):
            openpyxl = importlib.import_module("openpyxl")
            book = openpyxl.load_workbook(path, read_only=True, data_only=True)
            try:
                for record in (tech, design):
                    sheet = book[record["sheet"]]
                    for key in ("title", "publication", "claims", "description"):
                        self.assertEqual(record[key], sheet[f'{record["columns"][key]}{record["row"]}'].value)
            finally:
                book.close()

    def test_xlsx_preview_never_decodes_shared_or_inline_document_text(self):
        from zipfile import ZipFile

        with ZipFile(self.xlsx()) as workbook:
            sheet = workbook.read("xl/worksheets/sheet1.xml").decode()
        sheet = sheet.replace('<c r="A2" t="n"><v>1</v></c>', '<c r="A2" t="str"><v>普通元数据</v></c>')
        sheet = sheet.replace('</row><row r="2">', '<c r="P1" t="str"><v>version</v></c></row><row r="2">')
        sheet = sheet.replace('<c r="M2" t="s"><v>18</v></c>',
                              '<c r="M2" t="inlineStr"><is><t>内联正文_x000D_\n乙。</t></is></c>'
                              '<c r="P2" t="str"><v>a1</v></c>')
        path = self.xlsx(extra={"xl/worksheets/sheet1.xml": sheet})
        with (patch.object(materials, "xlsx_string", wraps=materials.xlsx_string) as string,
              patch.object(materials, "xlsx_text", wraps=materials.xlsx_text) as text):
            tech, design = materials.batch_records(path, preview=True)
        self.assertEqual((tech["publication"], tech["title"], tech["version"]), ("CN987654321A1", "同名示例", "A1"))
        self.assertEqual(design["kind"], "design")
        self.assertNotIn("claims", tech)
        self.assertNotIn("description", tech)
        decoded = {call.args[0] for call in text.call_args_list}
        self.assertIn("a1", decoded)
        for body in ("1. 托架", "内联正文", "第1段", "普通元数据"):
            self.assertFalse(any(body in value for value in decoded), body)
            self.assertFalse(any(body in "".join(call.args[0].itertext()) for call in string.call_args_list), body)
        full = materials.batch_records(path)[0]
        self.assertEqual((full["claims"], full["description"]), ("1. 托架\r\n2. 销 _", "内联正文\r\n乙。"))

    def test_bom_delimited_text_uses_physical_line_and_retains_escaped_crlf(self):
        csv = self.source(".CSV", '\ufeffpublication,title,claims,description\r\n'
                                  'WO2099123456A1,托架,"1. ""夹持""\r\n2. 销",完整。\r\n'
                                  'HK1234567A,托架,,另件.\r\n')
        first, second = materials.batch_records(csv)
        self.assertEqual((first["claims"], first["row"], second["row"]), ('1. "夹持"\r\n2. 销', 2, 4))
        self.assertEqual(second["claims"], "")
        self.assertTrue(second["warnings"])
        self.assertNotIn("截断", " ".join(second["warnings"]))
        tsv = self.source(".tsv", "\ufeff公开（公告）号\t标题\t权利要求\t说明书\n"
                                  "CN987654321B\t零件\t1. 零件\t说明。\n")
        self.assertEqual(materials.batch_records(tsv)[0]["columns"]["description"], "D")

    def test_explicit_structured_json_xml_and_html(self):
        samples = {
            ".json": '{"records":[{"publication":"CN987654321A","title":"夹具","claims":"1. 支架","description":"甲。"}]}',
            ".xml": '<patents><patent><publication>CN987654321A</publication><title>夹具</title>'
                    '<claims><claim><claim-text>1. <b>支架</b></claim-text></claim></claims>'
                    '<description><p>甲。</p><p>乙。</p></description></patent></patents>',
            ".html": '<!doctype html><table><thead><tr><th>公开(公告)号</th><th>标题</th><th>权利要求</th>'
                     '<th>说明书</th></tr></thead><tbody><tr><td>CN987654321A</td><td>夹具</td>'
                     '<td>1. 支架</td><td>甲。<br>乙。</td></tr></tbody></table>',
        }
        for suffix, raw in samples.items():
            with self.subTest(suffix=suffix):
                record, = materials.batch_records(self.source(suffix, raw))
                self.assertEqual((record["publication"], record["claims"]), ("CN987654321A", "1. 支架"))
                self.assertEqual(record["description"], "甲。" if suffix == ".json" else "甲。\n乙。")

        publication_xml = (
            '<patent-document><bibliographic-data><publication-reference><document-id><country>WO</country>'
            '<doc-number>2099123456</doc-number><kind>A1</kind></document-id></publication-reference>'
            '<invention-title>夹具</invention-title></bibliographic-data><claims><claim><claim-text>1. 支架'
            '</claim-text></claim></claims><description><p>甲。</p></description></patent-document>'
        )
        publication, = materials.batch_records(self.source(".xml", publication_xml))
        self.assertEqual((publication["publication"], publication["title"]), ("WO2099123456A1", "夹具"))

    def test_documents_preserve_unknown_identity_and_report_missing_text(self):
        path = self.source(".json", '[{"publication":"not-an-id","title":"未映射"},'
                                     '{"publication":"CN987654321A","title":"缺文字","claims":null}]')
        unknown, technical = materials.batch_records(path)
        self.assertEqual((unknown["kind"], unknown["row"], technical["row"]), ("unknown", 1, 2))
        self.assertTrue(unknown["warnings"])
        self.assertEqual((technical["claims"], technical["description"]), ("", ""))
        self.assertIn("说明书", " ".join(technical["warnings"]))

    def test_structured_unknown_containers_do_not_prove_one_document(self):
        json_rows = '[{"publication":"CN987654321A","title":"夹具"},{"publication":"CN987654322A","title":"支架"}]'
        xml_rows = ('<patent><publication>CN987654321A</publication><title>夹具</title></patent>'
                    '<patent><publication>CN987654322A</publication><title>支架</title></patent>')
        cases = (
            (".json", '{"title":"未映射","data":' + json_rows + "}"),
            (".json", '{"records":[{"data":{"collection":' + json_rows + "}}]}"),
            (".json", ('{"records":[{"payload":{"first":{"publication":"CN987654321A","title":"夹具"},'
                       '"second":{"publication":"CN987654322A","title":"支架"}}}]}')),
            (".xml", "<collection>" + xml_rows + "</collection>"),
            (".xml", "<patents><record><collection>" + xml_rows + "</collection></record></patents>"),
            (".xml", "<records><record><payload>" + xml_rows.replace("patent>", "entry>")
                     + "</payload></record></records>"),
        )
        for suffix, raw in cases:
            for preview in (True, False):
                with self.subTest(suffix=suffix, raw=raw, preview=preview):
                    with self.assertRaises(ValueError) as caught:
                        materials.batch_records(self.source(suffix, raw), preview=preview)
                    if isinstance(caught.exception, materials.BatchRowsError):
                        count_known, partial_rows, row_issues = (
                            getattr(caught.exception, name) for name in ("count_known", "partial_rows", "row_issues")
                        )
                        self.assertFalse(count_known)
                        self.assertEqual(partial_rows, [])
                        self.assertTrue(all(issue["row"] == 0 for issue in row_issues))

    def test_structured_unknown_containers_keep_real_single_row_issues(self):
        cases = (
            (".json", "JSON", ('[{"publication":"CN987654321A"},'
                               '{"data":[{"number":"不可映射"},{"number":"不可映射"}]},'
                               '{"publication":"CN987654322A","title":"夹具"}]')),
            (".xml", "XML", ('<patents><patent><publication>CN987654321A</publication></patent>'
                             '<collection><record/><record/></collection>'
                             '<patent><publication>CN987654322A</publication><title>夹具</title></patent></patents>')),
        )
        for suffix, sheet, raw in cases:
            with self.subTest(suffix=suffix):
                self.assert_batch_row_issues(self.source(suffix, raw), [(sheet, 3, "CN987654322A")],
                                             [(sheet, 1), (sheet, 0)], count_known=False)

    def test_xml_nested_document_is_never_flattened_into_another_record(self):
        outer = '<publication>CN987654321A</publication><title>甲</title>'
        other = '<patent><publication>CN987654323A</publication><title>丙</title></patent>'
        nested = ('<p:patent xmlns:p="urn:fictional"><p:publication-number>CN987654322A</p:publication-number>'
                  '<p:invention-title>乙</p:invention-title><p:specification>乙正文。</p:specification></p:patent>')
        fragments = [(tag, nested) for tag in ("description", "title", "abstract", "claims", "bibliographic-data")]
        fragments.append(("说明书", nested.replace("p:patent", "p:entry")))
        fragments.append(("bibliographic-data", ('<publication>CN987654322A</publication>'
                                                 '<title>乙</title><description>乙正文。</description>')))
        for tag, value in fragments:
            with self.subTest(tag=tag):
                identity = outer if tag != "title" else '<publication>CN987654321A</publication>'
                raw = f"<patents><patent>{identity}<{tag}>{value}</{tag}></patent>{other}</patents>"
                self.assert_batch_row_issues(self.source(".xml", raw), [("XML", 2, "CN987654323A")],
                                             [("XML", 0)], count_known=False)

    def test_xml_preview_preserves_inline_title_and_reference_without_decoding_body(self):
        raw = ('<patent-document><bibliographic-data><publication-reference><document-id><country>CN</country>'
               '<doc-number>987654321</doc-number><kind>A</kind></document-id></publication-reference>'
               '<invention-title>虚构<b>夹具</b></invention-title></bibliographic-data>'
               '<claims><claim><claim-text>1. 权项示例</claim-text></claim></claims>'
               '<abstract><p>摘要示例</p></abstract><description><p>正文示例'
               '<patcit><document-id><country>CN</country><doc-number>987654322</doc-number><kind>A</kind>'
               '</document-id></patcit></p><p><reference><publication-number>CN987654323A</publication-number>'
               '<title>引文标题</title></reference></p></description></patent-document>')
        path = self.source(".xml", raw)
        with patch.object(materials, "xml_batch_text", wraps=materials.xml_batch_text) as read_text:
            preview, = materials.batch_records(path, preview=True)
        self.assertEqual((preview["title"], preview["publication"]), ("虚构夹具", "CN987654321A"))
        self.assertEqual({call.args[0].tag for call in read_text.call_args_list}, {"invention-title", "b"})
        full, = materials.batch_records(path)
        self.assertEqual((full["claims"], full["abstract"]), ("1. 权项示例", "摘要示例"))
        self.assertIn("正文示例", full["description"])
        self.assertIn("引文标题", full["description"])

    def test_json_documents_in_sibling_or_mapped_fields_remain_unmapped(self):
        first = {"publication number": "CN987654321A", "title": "甲"}
        second = {"公开号": "CN987654322A", "名称": "乙", "说明书": "乙正文。"}
        path = self.source(".json", json.dumps(second | {"records": [first]}, ensure_ascii=False))
        self.assert_batch_row_issues(path, [("JSON", 1, "CN987654321A")], [("JSON", 0)], count_known=False)
        for field in ("title", "claims", "abstract", "description", "publication"):
            with self.subTest(field=field):
                suspect = first | {field: {"extra": [{"source": second}]}}
                path = self.source(".json", json.dumps([suspect, first], ensure_ascii=False))
                self.assert_batch_row_issues(path, [("JSON", 2, "CN987654321A")], [("JSON", 0)], count_known=False)

    def test_html_embedded_document_leaves_only_unambiguous_rows(self):
        header = "<tr><th>publication</th><th>title</th><th>description</th></tr>"
        good = '<tr><td>CN987654323A</td><td>丙</td><td>引文 <cite>CN987654324A</cite>。</td></tr>'
        fragments = (
            "<patent><publication>CN987654322A</publication><title>乙</title><description>乙正文。</description></patent>",
            '<div itemscope itemtype="Patent"><span itemprop="name">乙</span></div>',
            "<table>" + header + good + "</table>",
        )
        for nested in fragments:
            with self.subTest(nested=nested):
                bad = f"<tr><td>CN987654321A</td><td>甲</td><td>甲正文。{nested}</td></tr>"
                path = self.source(".html", f"<table>{header}{bad}{good}</table>")
                self.assert_batch_row_issues(path, [("HTML 表 1", 3, "CN987654323A")],
                                             [("HTML 表 1", 0)], count_known=False)
        for outside in (fragments[0], ('<section><publication-number>CN987654322A</publication-number>'
                                       '<h2>乙</h2><p>乙正文。</p></section>')):
            with self.subTest(outside=outside):
                path = self.source(".html", f"<table>{header}{good}</table>{outside}")
                self.assert_batch_row_issues(path, [("HTML 表 1", 2, "CN987654323A")],
                                             [("HTML", 0)], count_known=False)

    def test_xml_rejects_unmapped_layers_and_nonbibliographic_citations(self):
        first = '<patent><publication>CN987654321A</publication><title>甲</title>'
        other = '<patent><publication>CN987654323A</publication><title>丙</title></patent>'
        fragments = (
            ("<entry><bibliographic-data><publication>CN987654322A</publication></bibliographic-data>"
             "<title>乙</title><description>乙正文</description></entry>"),
            '<p xmlns:m="urn:fictional"><b m:publication-number="CN987654322A">乙正文</b></p>',
            "<section><p><publication-number>CN987654322A</publication-number>乙正文</p></section>",
            ("<reference><publication-number>CN987654322A</publication-number>"
             "<b><abstract>乙摘要</abstract></b></reference>"),
            '<unknown><b>未映射层</b></unknown>',
        )
        for fragment in fragments:
            with self.subTest(fragment=fragment):
                raw = f"<patents>{first}<description>{fragment}</description></patent>{other}</patents>"
                self.assert_batch_row_issues(self.source(".xml", raw), [("XML", 2, "CN987654323A")],
                                             [("XML", 0)], count_known=False)

    def test_json_only_accepts_independently_mapped_flat_records(self):
        first = {"publication": "CN987654321A", "title": "甲"}
        other = {"publication": "CN987654323A", "title": "丙"}
        path = self.source(".json", json.dumps({"records": [first], "source": "示例", "count": 1}, ensure_ascii=False))
        self.assertEqual([row["publication"] for row in materials.batch_records(path)], [first["publication"]])
        outside_cases = (
            {"bibliographic-data": {"publication": "CN987654322A"}, "title": "乙", "description": "乙正文"},
            {"metadata": {"entries": ["不透明数据"]}},
            {"m:publication-number": "CN987654322A"},
            {"description": "乙正文"},
        )
        for outside in outside_cases:
            with self.subTest(outside=outside):
                path = self.source(".json", json.dumps({"records": [first], **outside}, ensure_ascii=False))
                self.assert_batch_row_issues(path, [("JSON", 1, "CN987654321A")], [("JSON", 0)], count_known=False)
        for outside in ({"description": {"span": "乙正文"}}, {"metadata": ["不透明数据"]},
                        {"m:publication-number": "CN987654322A"}):
            with self.subTest(outside=outside):
                path = self.source(".json", json.dumps([first | outside, other], ensure_ascii=False))
                self.assert_batch_row_issues(path, [("JSON", 2, "CN987654323A")], [("JSON", 0)], count_known=False)

    def test_html_markup_attributes_follow_table_and_row_boundaries(self):
        header = "<tr><th>publication</th><th>title</th><th>description</th></tr>"
        good = '<tr class="layout"><td>CN987654323A</td><td><em>丙</em></td><td>丙正文。</td></tr>'
        for bad in (
            '<tr><td>CN987654321A</td><td>甲</td><td data-publication="CN987654322A">乙正文</td></tr>',
            '<tr itemtype="urn:Patent"><td>CN987654321A</td><td>甲</td><td>乙正文</td></tr>',
            '<tr><td>CN987654321A</td><td>甲</td><td><p m:publication="CN987654322A">乙正文</p></td></tr>',
            '<tr><td>CN987654321A</td><td>甲</td><td><p>段落未闭合</td></tr>',
        ):
            with self.subTest(bad=bad):
                path = self.source(".html", f"<table>{header}{bad}{good}</table>")
                self.assert_batch_row_issues(path, [("HTML 表 1", 3, "CN987654323A")],
                                             [("HTML 表 1", 0)], count_known=False)
        bad_table = f'<table data-publication="CN987654322A">{header}{good}</table>'
        path = self.source(".html", bad_table + f"<table>{header}{good}</table>")
        self.assert_batch_row_issues(path, [("HTML 表 2", 2, "CN987654323A")],
                                     [("HTML 表 1", 0)], count_known=False)

    def test_qualified_document_markers_remain_unmapped(self):
        scheme = "https"
        namespace = f"{scheme}://fictional.test"
        prefixes = ("schema:", namespace + "/", namespace + "#", "ｍ：", "schema%3A", "schema&#x3a;")
        first = {"publication": "CN987654321A", "title": "甲"}
        other = {"publication": "CN987654323A", "title": "丙"}
        xml_good = '<patent><publication>CN987654323A</publication><title>丙</title></patent>'
        header = "<tr><th>publication</th><th>title</th><th>description</th></tr>"
        html_good = "<tr><td>CN987654323A</td><td>丙</td><td>丙正文。</td></tr>"
        for prefix in prefixes:
            for marker in ("Patent", "records", "publication-number"):
                with self.subTest(prefix=prefix, marker=marker):
                    nested = (f'<span class="layout {prefix}{marker}"><b>公开号 CN987654322A</b>'
                              '<span>乙篇说明书</span><span>乙正文</span></span>')
                    xml = ('<patents><patent><publication>CN987654321A</publication><title>甲</title>'
                           f'<description>{nested}</description></patent>{xml_good}</patents>')
                    self.assert_batch_row_issues(self.source(".xml", xml), [("XML", 2, "CN987654323A")],
                                                 [("XML", 0)], count_known=False)
                    html_bad = f"<tr><td>CN987654321A</td><td>甲</td><td>{nested}</td></tr>"
                    html = f"<table>{header}{html_bad}{html_good}</table>"
                    self.assert_batch_row_issues(self.source(".html", html), [("HTML 表 1", 3, "CN987654323A")],
                                                 [("HTML 表 1", 0)], count_known=False)
                    html = f"<table>{header}{html_good}</table>{nested}"
                    self.assert_batch_row_issues(self.source(".html", html), [("HTML 表 1", 2, "CN987654323A")],
                                                 [("HTML", 0)], count_known=False)
            with self.subTest(prefix=prefix, form="JSON"):
                hidden = {prefix + "publication-number": "CN987654322A", prefix + "title": "乙",
                          prefix + "description": "乙正文"}
                self.assert_batch_row_issues(self.source(".json", json.dumps([first | hidden, other])),
                                             [("JSON", 2, "CN987654323A")], [("JSON", 0)], count_known=False)
        hidden = {"ｔｉｔｌｅ": "乙", "ｐｕｂｌｉｃａｔｉｏｎ": "CN987654322A"}
        self.assert_batch_row_issues(self.source(".json", json.dumps([first | hidden, other])),
                                     [("JSON", 2, "CN987654323A")], [("JSON", 0)], count_known=False)
        hidden = {"@type": f"[{namespace}#Patent]"}
        self.assert_batch_row_issues(self.source(".json", json.dumps([first | hidden, other])),
                                     [("JSON", 2, "CN987654323A")], [("JSON", 0)], count_known=False)

    def test_qualified_identity_in_html_header_or_anchor_is_unmapped(self):
        header = "<tr><th>publication</th><th>title</th><th>description</th></tr>"
        good = ('<tr><td>CN987654323A</td><td id="title">丙</td>'
                '<td><a href="#patent"><span class="print:compact">公报引文</span></a></td></tr>')
        qualified = header.replace("description", "schema:description")
        raw = f"<table>{qualified}{good}</table><table>{header}{good}</table>"
        self.assert_batch_row_issues(self.source(".html", raw), [("HTML 表 2", 2, "CN987654323A")],
                                     [("HTML 表 1", 0)], count_known=False)
        bad = good.replace('id="title"', 'id="schema:Patent"')
        raw = f"<table>{header}{bad}{good}</table>"
        self.assert_batch_row_issues(self.source(".html", raw), [("HTML 表 1", 3, "CN987654323A")],
                                     [("HTML 表 1", 0)], count_known=False)

    def test_unmapped_or_invalid_data_fails_explicitly(self):
        for suffix, raw in (
            (".csv", "title,description\n甲,乙\n"),
            (".csv", "publication,title,claims\nCN987654321A,甲,1,extra\n"),
            (".csv", "publication,title\nCN987654321A,甲\n\nCN987654322A,乙\n"),
            (".csv", 'publication,title\nCN987654321A,"甲\n'),
            (".json", '{"items":[{"number":"CN987654321A"}]}'),
            (".json", '[{"publication":"CN987654321A","title":"甲","title":"乙"}]'),
            (".json", '[{"publication":"CN987654321A","title":"甲","claims":{"正文":"不明确"}}]'),
            (".xml", '<!DOCTYPE patents SYSTEM "external-test.dtd"><patents/>'),
            (".html", "<html><p>只有无结构文字</p></html>"),
            (".html", '<table><tr><td colspan="2">不明确</td></tr></table>'),
            (".xlsm", b""),
            (".txt", "传统原件走原流程"),
        ):
            with self.subTest(suffix=suffix, raw=raw), self.assertRaises(ValueError):
                materials.batch_records(self.source(suffix, raw), preview=True)

    def test_xlsx_rejects_unusable_cells_and_unsafe_packages(self):
        for change in (
            ('<v>17</v>', '<f>SUM(1,2)</f><v>17</v>'),
            ('<v>17</v>', '<v>-1</v>'),
            ('<v>17</v>', '<v>9999</v>'),
            ('<v>17</v>', '<v>17</v><v>18</v>'),
            ('r="M2"', 'r="L2"'),
            ('r="M2"', 'r="M1"'),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                materials.batch_records(self.xlsx(sheet_change=change), preview=True)
        for part, data in (
            ("../outside", b"never extract"),
            ("xl/vbaProject.bin", b"macro"),
            ("xl/externalLinks/externalLink1.xml", b"<externalLink/>"),
            ("xl/worksheets/_rels/sheet2.xml.rels",
             ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
              '<Relationship Id="r1" TargetMode="External" Type="link" Target="https://example.invalid"/>'
              '</Relationships>')),
        ):
            with self.subTest(part=part), self.assertRaises(ValueError):
                materials.batch_records(self.xlsx(extra={part: data}))

    def test_batch_size_and_missing_xls_adapter_are_explicit(self):
        with patch.object(materials, "MAX_BATCH_BYTES", 32), self.assertRaises(ValueError):
            materials.batch_records(self.source(".csv", "publication,title\nCN987654321A,large title\n"))
        missing = ModuleNotFoundError(name="xlrd")
        with (patch.object(materials.importlib, "import_module", side_effect=missing),
              self.assertRaisesRegex(ValueError, "xlrd")):
            materials.batch_records(self.source(".xls", b"optional adapter"))

    def test_xls_adapter_only_runs_after_biff_workbook_validation(self):
        def item(code, data=b""):
            return struct.pack("<HH", code, len(data)) + data

        globals_bof = item(0x0809, struct.pack("<HH", 0x600, 0x0005))
        sheet_bof = item(0x0809, struct.pack("<HH", 0x600, 0x0010))
        eof = item(0x000A)
        path = self.source(".xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        sheet = SimpleNamespace(name="教学习题", nrows=2, ncols=4,
                                row_values=[["publication", "title", "claims", "description"],
                                            ["CN987654321B", "夹具", "1. 支架", "甲。"]].__getitem__)
        book = SimpleNamespace(nsheets=1, sheet_by_index=lambda _: sheet, release_resources=lambda: None)
        stream = globals_bof + eof + sheet_bof + eof
        pkg = SimpleNamespace(dirlist=[SimpleNamespace(etype=2, name="Workbook")],
                              get_named_stream=lambda _: stream)
        xlrd = SimpleNamespace(XLRDError=RuntimeError)
        compdoc = SimpleNamespace(CompDoc=lambda *args, **kwargs: pkg, CompDocError=RuntimeError)
        with (patch.object(xlrd, "open_workbook", create=True, return_value=book) as open_workbook,
              patch.object(materials.importlib, "import_module", side_effect=[xlrd, compdoc, xlrd, compdoc])):
            row, = materials.batch_records(path)
            self.assertEqual((row["sheet"], row["claims"]), ("教学习题", "1. 支架"))
            stream = globals_bof + eof + sheet_bof + item(0x0006) + eof
            with self.assertRaisesRegex(ValueError, "公式"):
                materials.batch_records(path)
            open_workbook.assert_called_once()

    def assert_batch_row_issues(self, path, expected_rows, expected_issues, *, count_known=True):
        for preview in (True, False):
            with self.assertRaises(materials.BatchRowsError) as caught:
                materials.batch_records(path, preview=preview)
            problem = caught.exception
            partial, issues = problem.partial_rows, problem.row_issues
            self.assertEqual([(r["sheet"], r["row"], r["publication"]) for r in partial], expected_rows)
            self.assertEqual([(r["sheet"], r["row"]) for r in issues], expected_issues)
            self.assertTrue(all(set(issue) == {"sheet", "row", "detail"} and issue["detail"] for issue in issues))
            self.assertIs(problem.count_known, count_known)
            self.assertEqual(len(partial) + len(issues), len(expected_rows) + len(expected_issues))
            for row in partial:
                self.assertEqual("claims" in row, not preview)

    def test_delimited_row_errors_preserve_prefix_suffix_and_line_numbers(self):
        for suffix, sep, sheet, version in ((".csv", ",", "CSV", "version"), (".tsv", "\t", "TSV", "公开（公告）版本")):
            raw = "\r\n".join(sep.join(row) for row in (
                ("publication", "title", version),
                ("CN987654321A", '"虚构\r\n夹具"', " a "),
                ("CN987654322A", "超出表头", "A", "额外值"),
                ("CN987654323A", "版本矛盾", "B"),
                ("CN987654324A", "含公式", "=1"),
                (),
                (),
                ("CN987654325B", "合格", "Ｂ"),
                (),
                (),
            ))
            self.assert_batch_row_issues(self.source(suffix, raw),
                                         [(sheet, 2, "CN987654321A"), (sheet, 9, "CN987654325B")],
                                         [(sheet, 4), (sheet, 5), (sheet, 6), (sheet, 7), (sheet, 8)])

    def test_delimited_unterminated_quoted_record_keeps_known_minimum(self):
        path = self.source(".csv", 'publication,title\nCN987654321A,夹具\nCN987654322A,"未闭合\n'
                                   'CN987654323A,行边界未知\n')
        self.assert_batch_row_issues(path, [("CSV", 2, "CN987654321A")], [("CSV", 3)], count_known=False)

    def test_xlsx_row_errors_preserve_later_rows_and_sheets(self):
        appended = ('<row r="3"><c r="B3" t="str"><v>CN987654322A</v></c>'
                    '<c r="C3"><f>1+1</f><v>2</v></c></row>'
                    '<row r="4"><c r="B4" t="str"><v>CN987654323A</v></c>'
                    '<c r="C4" t="str"><v>夹具</v></c><c r="P4" t="str"><v>超出表头</v></c></row>'
                    '<row r="5"><c r="B5" t="str"><v>CN987654324A</v></c>'
                    '<c r="C5" t="str"><v>夹具</v></c></row>')
        path = self.xlsx(sheet_change=("</sheetData>", appended + "</sheetData>"))
        self.assert_batch_row_issues(path, [("发明", 2, "CN987654321A1"), ("发明", 5, "CN987654324A"),
                                            ("外观", 2, "CN398765432S")], [("发明", 3), ("发明", 4)])

    def test_xlsx_unmapped_middle_sheet_keeps_known_rows_and_order(self):
        middle = ('<row r="1"><c r="A1" t="str"><v>未映射表头</v></c></row>'
                  '<row r="2"><c r="A2" t="str"><v>文献数量待核</v></c></row>')
        formula = '<row r="3"><c r="A3"><f>1+1</f><v>2</v></c></row>'
        path = self.xlsx(middle_rows=middle, sheet_change=("</sheetData>", formula + "</sheetData>"))
        for preview in (True, False):
            with patch.object(materials, "MAX_BATCH_RECORDS", 3), self.assertRaises(materials.BatchRowsError) as caught:
                materials.batch_records(path, preview=preview)
            problem = caught.exception
            self.assertEqual(problem.sheet_order, ["发明", "待核", "外观"])
            self.assertEqual([(row["sheet"], row["row"]) for row in problem.partial_rows], [("发明", 2), ("外观", 2)])
            self.assertEqual([(issue["sheet"], issue["row"]) for issue in problem.row_issues], [("发明", 3), ("待核", 0)])
            self.assertIn("公式", problem.row_issues[0]["detail"])
            self.assertIn("需要明确映射", problem.row_issues[1]["detail"])
            self.assertIs(problem.count_known, False)

    def test_xlsx_merged_cells_leave_the_affected_sheet_unmapped(self):
        merge = '<mergeCells count="1"><mergeCell ref="B1:C1"/></mergeCells>'
        path = self.xlsx(sheet_change=("</worksheet>", merge + "</worksheet>"))
        self.assert_batch_row_issues(path, [("外观", 2, "CN398765432S")], [("发明", 0)], count_known=False)

    def test_xlsx_structure_remains_fatal_after_unmapped_header(self):
        middle = ('<row r="1"><c r="A1" t="str"><v>未映射表头</v></c></row>'
                  '<row r="1048577"><c r="A1048577" t="str"><v>超出行数上限</v></c></row>')
        with self.assertRaisesRegex(ValueError, "行号重复、逆序或越界") as caught:
            materials.batch_records(self.xlsx(middle_rows=middle), preview=True)
        self.assertNotIsInstance(caught.exception, materials.BatchRowsError)

    def test_xlsx_office_escapes_preserve_literal_sequences_and_crlf(self):
        from zipfile import ZipFile

        part = "xl/sharedStrings.xml"
        with ZipFile(self.xlsx()) as workbook:
            strings = workbook.read(part).decode()
        strings = strings.replace("1. 托架&#13;\n2. 销 _x005F_",
                                  "1. 甲x005F_乙_x000D_\n2. _x005F_x0041_ _x005f_ _xd83d__xde00_")
        strings = strings.replace("<t>同名</t></r><r><t>示例</t>", "<t>_x00</t></r><r><t>41_</t>")
        tech, design = materials.batch_records(self.xlsx(
            extra={part: strings}, sheet_change=('<c r="M2" t="s"><v>18</v></c>',
                                                 '<c r="M2" t="inlineStr"><is><t>甲_x000D_\n乙</t></is></c>')))
        self.assertEqual(tech["claims"], "1. 甲x005F_乙\r\n2. _x0041_ _ 😀")
        self.assertEqual(tech["description"], "甲\r\n乙")
        self.assertEqual(tech["title"], "_x0041_")
        self.assertEqual(design["title"], "_x0041_")

    def test_xlsx_explicit_version_is_checked_in_preview_and_import(self):
        from zipfile import ZipFile

        part = "xl/worksheets/sheet1.xml"
        with ZipFile(self.xlsx()) as workbook:
            sheet = workbook.read(part).decode()
        sheet = sheet.replace('</row><row r="2">', '<c r="P1" t="str"><v>公开版本</v></c></row><row r="2">')
        sheet = sheet.replace('</row></sheetData>', '<c r="P2" t="str"><v>a1</v></c></row></sheetData>')
        row = materials.batch_records(self.xlsx(extra={part: sheet}))[0]
        self.assertEqual((row["columns"]["version"], row["version"], row["claims"]), ("P", "A1", '1. 托架\r\n2. 销 _'))
        path = self.xlsx(extra={part: sheet.replace('<v>a1</v>', '<v>B1</v>')})
        self.assert_batch_row_issues(path, [("外观", 2, "CN398765432S")], [("发明", 2)])

    def test_xls_keeps_rows_around_conflict_and_out_of_header(self):
        def record(code, data=b""):
            return struct.pack("<HH", code, len(data)) + data

        end = record(0x000A)
        stream = (record(0x0809, struct.pack("<HH", 0x600, 0x0005)) + end
                  + record(0x0809, struct.pack("<HH", 0x600, 0x0010)) + end)
        path = self.source(".xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        rows = [["publication", "title", "文献种类代码"], ["CN987654321A", "夹具", "a"],
                ["CN987654322A", "版本矛盾", "B"], ["CN987654323A", "多一列", "A", "多余"],
                ["CN987654324A", "合格", "A"]]
        sheet = SimpleNamespace(name="夹具样例", nrows=len(rows), ncols=4, row_values=rows.__getitem__)
        book = SimpleNamespace(nsheets=1, sheet_by_index=lambda _: sheet, release_resources=lambda: None)
        pkg = SimpleNamespace(dirlist=[SimpleNamespace(etype=2, name="Workbook")],
                              get_named_stream=lambda _: stream)
        xlrd = SimpleNamespace(XLRDError=RuntimeError, open_workbook=lambda **kwargs: book)
        compdoc = SimpleNamespace(CompDoc=lambda *args, **kwargs: pkg, CompDocError=RuntimeError)
        with patch.object(materials.importlib, "import_module", side_effect=[xlrd, compdoc, xlrd, compdoc]):
            self.assert_batch_row_issues(path, [("夹具样例", 2, "CN987654321A"), ("夹具样例", 5, "CN987654324A")],
                                         [("夹具样例", 3), ("夹具样例", 4)])

    def test_xls_unmapped_middle_sheet_keeps_known_rows_and_order(self):
        def bof(kind):
            return struct.pack("<HHHH", 0x0809, 4, 0x600, kind)

        end = struct.pack("<HH", 0x000A, 0)
        stream = bof(0x0005) + end + (bof(0x0010) + end) * 3
        path = self.source(".xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        sheets = [
            ("首表", [["publication", "title"], ["CN987654321A", "支架"]]),
            ("待核", [["其他字段", "title"], ["甲", "乙"]]),
            ("尾表", [["publication", "title"], ["CN987654322A", "夹具"]]),
        ]
        parsed = [SimpleNamespace(name=name, nrows=2, ncols=2, row_values=rows.__getitem__) for name, rows in sheets]
        book = SimpleNamespace(nsheets=3, sheet_by_index=parsed.__getitem__, release_resources=lambda: None)
        pkg = SimpleNamespace(dirlist=[SimpleNamespace(etype=2, name="Workbook")],
                              get_named_stream=lambda _: stream)
        xlrd = SimpleNamespace(XLRDError=RuntimeError, open_workbook=lambda **kwargs: book)
        compdoc = SimpleNamespace(CompDoc=lambda *args, **kwargs: pkg, CompDocError=RuntimeError)
        with patch.object(materials.importlib, "import_module", side_effect=[xlrd, compdoc, xlrd, compdoc]):
            for preview in (True, False):
                with self.assertRaises(materials.BatchRowsError) as caught:
                    materials.batch_records(path, preview=preview)
                problem = caught.exception
                self.assertEqual(problem.sheet_order, ["首表", "待核", "尾表"])
                self.assertEqual([(row["sheet"], row["row"]) for row in problem.partial_rows], [("首表", 2), ("尾表", 2)])
                self.assertEqual([(issue["sheet"], issue["row"]) for issue in problem.row_issues], [("待核", 0)])
                self.assertIs(problem.count_known, False)

    def test_structured_versions_cannot_silently_conflict(self):
        for suffix, sheet, good, bad in (
            (".json", "JSON", '[{"publication":"CN987654321A","title":"夹具","version":"a"}]',
             ('[{"publication":"CN987654321A","title":"夹具","版本":"B"},'
              '{"publication":"CN987654322B","title":"夹具","version":"B"}]')),
            (".xml", "XML", '<patent><publication>CN987654321A</publication><title>夹具</title><版本>a</版本></patent>',
             ('<patents><patent><publication>CN987654321A</publication><title>夹具</title><version>B</version></patent>'
              '<patent><publication>CN987654322B</publication><title>夹具</title><版本>B</版本></patent></patents>')),
            (".html", "HTML 表 1", ('<table><tr><th>公开号</th><th>标题</th><th>版本号</th></tr>'
                                '<tr><td>CN987654321A</td><td>夹具</td><td>a</td></tr></table>'),
             ('<table><tr><th>公开号</th><th>标题</th><th>版本号</th></tr>'
              '<tr><td>CN987654321A</td><td>夹具</td><td>B</td></tr>'
              '<tr><td>CN987654322B</td><td>夹具</td><td>B</td></tr></table>')),
        ):
            path = self.source(suffix, good)
            for preview in (True, False):
                row, = materials.batch_records(path, preview=preview)
                self.assertEqual((row["publication"], row["version"], row["title"]), ("CN987654321A", "A", "夹具"))
                self.assertIn("version", row["columns"])
            table = suffix == ".html"
            self.assert_batch_row_issues(self.source(suffix, bad), [(sheet, 2 + int(table), "CN987654322B")],
                                         [(sheet, 1 + int(table))])

    def test_xml_document_id_cannot_append_a_conflicting_kind_to_number_suffix(self):
        entry = ('<patent-document><publication-reference><document-id><country>CN</country>'
                 '<doc-number>987654321A</doc-number><kind>{kind}</kind></document-id></publication-reference>'
                 '<title>夹具</title></patent-document>')
        matching = entry.format(kind="A")
        self.assertEqual(materials.batch_records(self.source(".xml", matching))[0]["publication"], "CN987654321A")
        path = self.source(".xml", "<patents>" + entry.format(kind="B") + matching + "</patents>")
        self.assert_batch_row_issues(path, [("XML", 2, "CN987654321A")], [("XML", 1)])

    def card_xlsx(self, sheets, *, date1904=None, shared=(), extra=None):
        from xml.sax.saxutils import escape
        from zipfile import ZIP_DEFLATED, ZipFile

        main = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        owner = materials.XLSX_REL
        pkg = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'
        sheet_tags, relationships = [], []
        parts = {
            "[Content_Types].xml": '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
            "_rels/.rels": f'<Relationships {pkg}><Relationship Id="root" Target="xl/workbook.xml" '
                           f'Type="{owner}/officeDocument"/></Relationships>',
        }
        for number, (name, rows) in enumerate(sheets, 1):
            target = f"worksheets/sheet{number}.xml"
            sheet_tags.append(f'<sheet name="{name}" sheetId="{number}" r:id="r{number}"/>')
            relationships.append(f'<Relationship Id="r{number}" Target="{target}" Type="{owner}/worksheet"/>')
            xml_rows = []
            for row, values in enumerate(rows, 1):
                xml_cells = []
                for column, value in enumerate(values, 1):
                    address = f"{materials.batch_column(column)}{row}"
                    kind, text = value if isinstance(value, tuple) else ("inlineStr", value)
                    if kind == "inlineStr":
                        body = f"<is><t>{escape(text)}</t></is>"
                    elif kind == "formula":
                        kind, body = "str", f"<f>{escape(text)}</f><v>缓存值</v>"
                    else:
                        body = f"<v>{escape(text)}</v>"
                    xml_cells.append(f'<c r="{address}" t="{kind}">{body}</c>')
                xml_rows.append(f'<row r="{row}">{"".join(xml_cells)}</row>')
            parts[f"xl/{target}"] = f'<worksheet {main}><sheetData>{"".join(xml_rows)}</sheetData></worksheet>'
        if shared:
            relationships.append(f'<Relationship Id="shared" Target="sharedStrings.xml" Type="{owner}/sharedStrings"/>')
            strings = "".join(f"<si><t>{escape(value)}</t></si>" for value in shared)
            parts["xl/sharedStrings.xml"] = f"<sst {main}>{strings}</sst>"
        props = "" if date1904 is None else f'<workbookPr date1904="{date1904}"/>'
        parts["xl/workbook.xml"] = (f'<workbook {main} xmlns:r="{owner}">{props}'
                                    f'<sheets>{"".join(sheet_tags)}</sheets></workbook>')
        parts["xl/_rels/workbook.xml.rels"] = f'<Relationships {pkg}>{"".join(relationships)}</Relationships>'
        parts.update(extra or {})
        buffer = io.BytesIO()
        with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as workbook:
            for name, content in parts.items():
                workbook.writestr(name, content)
        return self.source(".xlsx", buffer.getvalue())

    def test_card_opt_in_legacy_preview_and_pre_read_bytes(self):
        raw = ("publication,title,claims,description,申请日\n"
               "CN99000101A,折叠机构,1. 一种机构,机构包含支架。,2026-04-28\n").encode()
        path = self.source(".csv", raw)
        full = materials.batch_records(path)
        preview = materials.batch_records(path, preview=True)
        self.assertEqual(full, [{"publication": "CN99000101A", "title": "折叠机构", "sheet": "CSV", "row": 2,
                                 "kind": "technical", "version": "A", "warnings": [],
                                 "columns": {"publication": "A", "title": "B", "claims": "C", "description": "D"},
                                 "claims": "1. 一种机构", "description": "机构包含支架。"}])
        self.assertEqual(preview, [{key: value for key, value in full[0].items() if key not in {"description", "claims"}}])
        with patch.object(materials, "bounded_bytes", side_effect=AssertionError("source read again")):
            self.assertEqual(materials.batch_records_extended(path, raw_bytes=raw), full)
            self.assertEqual(materials.batch_records_extended(path, preview=True, card_mode=True, raw_bytes=raw), preview)
            card, = materials.batch_records_extended(path, card_mode=True, raw_bytes=raw)
        self.assertEqual(card["biblio"], {"filing_date": "2026-04-28"})
        self.assertEqual(card["biblio_meta"], {"filing_date": {"column": "E", "header": "申请日",
                         "raw_value": "2026-04-28", "conversion": "text", "suspect_reason": None}})
        self.assertEqual({key: value for key, value in card.items() if not key.startswith("biblio")}, full[0])
        with (patch.object(materials, "MAX_BATCH_BYTES", len(raw) - 1),
              self.assertRaisesRegex(ValueError, "exceeds limit")):
            materials.batch_records_extended(path, raw_bytes=raw)
        link = self.root / "link.csv"
        link.symlink_to(path)
        with self.assertRaisesRegex(ValueError, "reparse point"):
            materials.batch_records_extended(link, card_mode=True, raw_bytes=raw)

    def test_card_alias_priority_empty_fallback_and_conflict(self):
        raw = ("publication\ttitle\t申请人\t当前申请（专利权）人\t当前申请专利权人\t申请人\t申请号\t申请日\t"
               "公开公告日\tIPC分类号\t简单同族\t当前法律状态\n"
               "CN99000101A\t折叠机构\t甲测试有限公司\t\t\t乙测试有限公司\t202519990101.1\t2026-04-28\t"
               "2026-08-11\tB25B 1/00\tWO2099000101A1\t公开\n"
               "CN99000102A\t折叠机构\t甲测试有限公司\t星河精工测试有限公司\t第三测试有限公司\t乙测试有限公司\n"
               "CN99000103A\t折叠机构\t甲测试有限公司\t\t\t甲测试有限公司\n"
               "CN99000104A\t折叠机构\n")
        first, preferred, identical, blank = materials.batch_records_extended(self.source(".tsv", raw), card_mode=True)
        self.assertEqual(first["biblio"], {"applicant": "甲测试有限公司", "application_number": "202519990101.1",
                         "filing_date": "2026-04-28", "publication_date": "2026-08-11", "ipc": "B25B 1/00",
                         "family": "WO2099000101A1", "legal_status": "公开"})
        self.assertEqual(first["biblio_meta"]["applicant"]["column"], "C")
        self.assertEqual(first["biblio_meta"]["applicant"]["conversion"], "suspect_kept")
        self.assertIsNotNone(first["biblio_meta"]["applicant"]["suspect_reason"])
        self.assertEqual(preferred["biblio"]["applicant"], "星河精工测试有限公司")
        self.assertIsNone(preferred["biblio_meta"]["applicant"]["suspect_reason"])
        self.assertIsNone(identical["biblio_meta"]["applicant"]["suspect_reason"])
        self.assertTrue({"biblio", "biblio_meta", "source_defects", "identity_facts"}.isdisjoint(blank))

    def test_card_xlsx_1900_serial_dates_and_precision(self):
        values = [(("n", "59"), "1900-02-28", "excel_serial_1900"),
                  (("n", "60"), "60", "suspect_kept"), (("n", "61"), "1900-03-01", "excel_serial_1900"),
                  (("n", "-1"), "-1", "suspect_kept"), (("n", "2958466"), "2958466", "suspect_kept"),
                  (("n", "20260428"), "20260428", "suspect_kept"), ("20260428", "20260428", "suspect_kept"),
                  (("n", "61.25"), "61.25", "suspect_kept"), (("d", "2026-04-28"), "2026-04-28", "iso_date"),
                  (("d", "2026-02-30"), "2026-02-30", "suspect_kept"),
                  (("d", "2026-04-28T12:01:00Z"), "2026-04-28T12:01:00Z", "suspect_kept")]
        identifiers = [("n", "9.900000000000000E+17"), ("n", "990000000000000001"), "009900000000000001"]
        rows = [["publication", "title", "申请日", "申请号"]]
        rows.extend([f"CN99000{index:03d}A", "折叠机构", source, identifiers[index % len(identifiers)]]
                    for index, (source, _, _) in enumerate(values))
        path = self.card_xlsx([("发明", rows)])
        records = materials.batch_records_extended(path, card_mode=True)
        for row, (source, expected, conversion) in zip(records, values, strict=True):
            with self.subTest(source=source):
                self.assertEqual(row["biblio"]["filing_date"], expected)
                meta = row["biblio_meta"]["filing_date"]
                self.assertEqual(meta["conversion"], conversion)
                self.assertEqual(meta["raw_value"], source[1] if isinstance(source, tuple) else source)
                self.assertEqual(bool(meta["suspect_reason"]), conversion == "suspect_kept")
                self.assertEqual(row["biblio_meta"]["application_number"]["conversion"], "suspect_kept")
        self.assertEqual([row["biblio"]["application_number"] for row in records[:3]],
                         [identifiers[0][1], identifiers[1][1], identifiers[2]])
        self.assertTrue(all("biblio" not in row for row in materials.batch_records(path)))

    def test_card_xlsx_1904_design_and_partial_sheet_order(self):
        tech = [["publication", "title", "申请日", "公开日", "claims", "description"],
                ["CN99000101A", "折叠机构", ("n", "0"), ("n", "60"), "1. 支架包括：", "机构包含支架。"],
                ["CN99000102A", "折叠机构", ("n", "2"), "", ("n", "3"), "机构包含支架。"]]
        design = [["publication", "title", "当前法律状态", "申请日"],
                  ["CN99000201S", "折叠器外壳", "公开", ("n", "1")]]
        path = self.card_xlsx([("发明", tech), ("待核", [["记录"]]), ("外观", design)], date1904="true")
        with self.assertRaises(materials.BatchRowsError) as caught:
            materials.batch_records_extended(path, card_mode=True)
        result = caught.exception
        self.assertFalse(result.count_known)
        self.assertEqual(result.sheet_order, ["发明", "待核", "外观"])
        self.assertEqual([(issue["sheet"], issue["row"]) for issue in result.row_issues], [("发明", 3), ("待核", 0)])
        first, second = result.partial_rows
        self.assertEqual(first["biblio"], {"filing_date": "1904-01-01", "publication_date": "1904-03-01"})
        self.assertEqual(first["biblio_meta"]["filing_date"]["conversion"], "excel_serial_1904")
        self.assertEqual(first["source_defects"][0]["code"], "claims_truncated")
        self.assertEqual(second["biblio"], {"legal_status": "公开", "filing_date": "1904-01-02"})
        self.assertEqual(second["kind"], "design")
        self.assertTrue({"source_defects", "identity_facts"}.isdisjoint(second))
        for extra in ("xl/vbaProject.bin", "xl/externalLinks/externalLink1.xml"):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, "宏、外部链接"):
                materials.batch_records_extended(self.card_xlsx([("外观", design)], extra={extra: b"fixture"}),
                                                 card_mode=True)

    def test_card_xlsx_formula_errors_and_typed_core_cells_still_rejected(self):
        for cell, message in (("formula", "公式"), ("e", "错误值"), ("d", "必须为文字"), ("b", "必须为文字")):
            with self.subTest(cell=cell), self.assertRaisesRegex(materials.BatchRowsError, message):
                path = self.card_xlsx([("发明", [["publication", "title", "description", "filing date"],
                                                 ["CN99000101A", "折叠机构", (cell, "1"), ("n", "61")]])])
                materials.batch_records_extended(path, card_mode=True, raw_bytes=path.read_bytes())
        with self.assertRaisesRegex(materials.BatchRowsError, "公式"):
            path = self.card_xlsx([("发明", [["publication", "title", "filing date"],
                                             ["CN99000101A", "折叠机构", ("formula", "1+1")]])])
            materials.batch_records_extended(path, card_mode=True)

    def test_card_xlsx_losing_aliases_count_against_shared_string_expansion(self):
        rows = [["publication", "title", "当前申请(专利权)人", "申请人", "assignee", "applicant"],
                ["CN99000101A", "折叠机构", "测试有限公司", ("s", "0"), ("s", "0"), ("s", "0")]]
        path = self.card_xlsx([("发明", rows)], shared=("字" * 1000,))
        raw = path.read_bytes()
        self.assertLess(len(raw), 8192)
        with patch.object(materials, "MAX_BATCH_BYTES", 8192):
            self.assertEqual(len(materials.batch_records_extended(path, raw_bytes=raw)), 1)
            with self.assertRaisesRegex(ValueError, "cumulative text byte limit"):
                materials.batch_records_extended(path, card_mode=True, raw_bytes=raw)

    def test_xlsx_card_date_preserves_a_leading_zero_lexeme(self):
        path = self.card_xlsx([("虚构清单", [
            ["publication", "title", "申请日"],
            ["CN99000101A", "精读用阀部件", ("n", "00061")],
        ])])
        card, = materials.batch_records_extended(path, card_mode=True)
        self.assertEqual(card["biblio"]["filing_date"], "00061")
        meta = card["biblio_meta"]["filing_date"]
        self.assertEqual(meta["raw_value"], "00061")
        self.assertEqual(meta["conversion"], "suspect_kept")
        self.assertIn("前导零", meta["suspect_reason"])
        legacy, = materials.batch_records(path)
        self.assertNotIn("biblio", legacy)

    def test_card_bibliography_payload_uses_the_combined_size_limit(self):
        raw = "publication,title,申请日\nCN99000101A,折叠机构,2026-04-28\n".encode()
        path = self.source(".csv", raw)
        with patch.object(materials, "MAX_BATCH_BYTES", len(raw) + 10):
            self.assertEqual(len(materials.batch_records(path)), 1)
            with self.assertRaisesRegex(ValueError, "扩展数据容量"):
                materials.batch_records_extended(path, card_mode=True, raw_bytes=raw)

    def test_card_xls_datemode_and_cell_types_with_legacy_adapter_fallback(self):
        def item(code, data=b""):
            return struct.pack("<HH", code, len(data)) + data

        workbook_bof = item(0x0809, struct.pack("<HH", 0x600, 0x0005))
        sheet_bof = item(0x0809, struct.pack("<HH", 0x600, 0x0010))
        stream = workbook_bof + item(0x000A) + sheet_bof + item(0x000A)
        path = self.source(".xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        rows = [["publication", "title", "申请日", "公开日", "申请号"],
                ["CN99000101A", "折叠机构", 60.0, 61.0, "202519990101.1"]]
        sheet = SimpleNamespace(name="发明", nrows=2, ncols=5, row_values=rows.__getitem__,
                                cell_type=lambda _row, col: [1, 1, 3, 2, 1][col])
        book = SimpleNamespace(nsheets=1, datemode=0, sheet_by_index=lambda _: sheet, release_resources=lambda: None)
        pkg = SimpleNamespace(dirlist=[SimpleNamespace(etype=2, name="Workbook")],
                              get_named_stream=lambda _: stream)
        xlrd = SimpleNamespace(XLRDError=RuntimeError, open_workbook=lambda **_: book)
        compdoc = SimpleNamespace(CompDoc=lambda *_args, **_kwargs: pkg, CompDocError=RuntimeError)
        with patch.object(materials.importlib, "import_module", side_effect=[xlrd, compdoc] * 3):
            dated_1900, = materials.batch_records_extended(path, card_mode=True)
            book.datemode = 1
            dated_1904, = materials.batch_records_extended(path, card_mode=True)
            del book.datemode
            del sheet.cell_type
            legacy, = materials.batch_records_extended(path, card_mode=True)
        self.assertEqual(dated_1900["biblio"]["filing_date"], "60.0")
        self.assertEqual(dated_1900["biblio_meta"]["filing_date"]["conversion"], "suspect_kept")
        self.assertEqual(dated_1904["biblio"]["filing_date"], "1904-03-01")
        self.assertEqual(dated_1904["biblio_meta"]["filing_date"]["conversion"], "xls_date")
        self.assertEqual(dated_1904["biblio_meta"]["filing_date"]["raw_value"], "60.0")
        self.assertEqual(dated_1904["biblio"]["publication_date"], "61.0")
        self.assertEqual(legacy["biblio"]["filing_date"], "60.0")
        self.assertEqual(legacy["biblio_meta"]["filing_date"]["conversion"], "suspect_kept")

    def test_card_non_spreadsheets_keep_structured_guards(self):
        item = {"publication": "CN99000101A", "title": "折叠机构", "description": "机构包含支架。"}
        xml = ("<patent><publication>CN99000101A</publication><title>折叠机构</title>"
               "<description>机构包含支架。</description></patent>")
        html = ("<table><tr><th>publication</th><th>title</th><th>description</th><th>filing date</th></tr>"
                "<tr><td>CN99000101A</td><td>折叠机构</td><td>机构包含支架。</td><td>2026-04-28</td></tr></table>")
        safe = {".json": json.dumps(item | {"filing date": "2026-04-28"}), ".xml": xml, ".html": html}
        unsafe = {".json": json.dumps([item | {"filing date": [{"publication": "CN99000102A"}]}, item]),
                  ".xml": "<records>" + xml.replace("机构包含支架。", '<span class="schema:patent">异文</span>') + xml + "</records>",
                  ".html": html + '<span class="schema:patent">CN99000102A</span>'}
        for suffix, raw in safe.items():
            with self.subTest(suffix=suffix):
                path = self.source(suffix, raw)
                self.assertEqual(materials.batch_records_extended(path, card_mode=True), materials.batch_records(path))
                path = self.source(suffix, unsafe[suffix])
                with self.assertRaises(materials.BatchRowsError) as old:
                    materials.batch_records(path)
                with self.assertRaises(materials.BatchRowsError) as new:
                    materials.batch_records_extended(path, card_mode=True, raw_bytes=path.read_bytes())
                for attr in ("partial_rows", "row_issues", "count_known", "sheet_order"):
                    self.assertEqual(getattr(new.exception, attr), getattr(old.exception, attr))
        record = item | {"description": "机构包含支架[截断]", "filing date": "2026-04-28"}
        card, = materials.batch_records_extended(self.source(".json", json.dumps(record)), card_mode=True)
        self.assertEqual(card["source_defects"][0]["code"], "description_truncated")
        self.assertEqual(card["warnings"], ["权利要求缺失或只有占位符", "说明书末尾不是中英文句号，疑似截断，需回查原件"])
        self.assertTrue({"biblio", "biblio_meta"}.isdisjoint(card))

    def test_card_defects_leave_benign_text_intact(self):
        descriptions = (("折叠器说明书\n摘要\n本申请的清洁滚筒由底座、铰链、弹性组件以及可逆接头组成。\n"
                         "Abstract\nA reversible folding roller includes a base, a hinge and an elastic member."),
                        "This invention provides a folding roller.\nAbstract\nA roller assembly includes an elastic member.",
                        "具体实施方式\n序列可取 a₁, a₂, …, aₙ。末端系列另写作 x, y, ...",
                        "发明内容\n参数如表1所示。\n表 1 所示结果适用。\n表2 试验数据\n\n项目\t测值\n甲\t3",
                        "背景技术\n公开号：CN99000102A\n该对比文件披露一种滚筒。")
        for description in descriptions:
            with self.subTest(description=description):
                record = {"publication": "HK99000101A", "description": description,
                          "claims": "1. 一种折叠机构，包括铰链（1）与支架（2）"}
                before = record.copy()
                self.assertEqual(materials.detect_card_record_defects(record), ([], []))
                self.assertEqual(record, before)

    def test_card_defects_tail_recheck_and_unicode_offsets(self):
        body = "具体实施方式\r\n实施例的滚筒设置在底座上，清洁组件与支架的连接包括："
        english = "Abstract: A folding roller assembly has a hinge and a drive member."
        description = f"\ufeff{body}\r\n\r\n{english}\r\n"
        record = {"publication": "CN99000101A", "description": description, "claims": "1. 包括支架（1\n2."}
        defects, facts = materials.detect_card_record_defects(record)
        self.assertEqual([row["code"] for row in defects],
                         ["foreign_english_tail", "description_truncated", "claims_truncated"])
        self.assertEqual([row["id"] for row in defects], ["D01", "D02", "D03"])
        self.assertTrue(all(row["rules_version"] == 1 for row in defects))
        self.assertEqual(facts, [])
        for defect in defects:
            self.assertEqual(set(defect), {"id", "rules_version", "code", "kind", "severity", "field", "start", "end", "detail"})
        clean = description.removeprefix("\ufeff")
        self.assertEqual(clean[defects[0]["start"]:defects[0]["end"]], english)
        self.assertEqual(clean[defects[1]["start"]:defects[1]["end"]], "：")
        self.assertEqual(record["description"], description)

    def test_card_defects_explicit_length_sentence_and_empty_table_cases(self):
        cases = (("description", "清洁组件[内容已截断]", "description_truncated", "confirmed_missing"),
                 ("description", "描述。" * 10900, "description_truncated", "suspect"),
                 ("description", "其上设置铰接连接。" * 160 + "清洁组件和滚筒通过底座上的多组连接件", "description_truncated", "suspect"),
                 ("description", "表1 试验参数\n\n具体实施方式\n组件通过铰链连接。", "empty_table_placeholder", "confirmed_missing"),
                 ("claims", "1. 所述支架[truncated]", "claims_truncated", "confirmed_missing"),
                 ("claims", "支架。" * 10900, "claims_truncated", "suspect"),
                 ("claims", "1. 一种支架，包括底座和", "claims_truncated", "suspect"),
                 ("claims", "1. 一种支架（参见图1", "claims_truncated", "suspect"),
                 ("claims", "1. 一种支架。\n2", "claims_truncated", "suspect"))
        for field, value, code, kind in cases:
            with self.subTest(code=code, kind=kind, length=len(value)):
                (defect,), facts = materials.detect_card_record_defects({field: value})
                self.assertEqual((defect["code"], defect["kind"], defect["field"]), (code, kind, field))
                self.assertTrue(0 <= defect["start"] < defect["end"] <= len(value))
                self.assertEqual(facts, [])

    def test_card_directed_identity_fields_and_date_only_conflict(self):
        record = {"publication": "HK99000101A", "biblio": {"filing_date": "2026-04-28"},
                  "description": "\ufeff(10)申请公布号 CN99000101A\r\n(21)申请号 202519990101.1\r\n"
                                 "(22)申请日 2025.12.30\r\n背景技术\r\n对比文件 CN99000102A。"}
        defects, facts = materials.detect_card_record_defects(record)
        self.assertEqual([item["code"] for item in defects], ["identity_conflict", "identity_conflict"])
        self.assertEqual([fact["conflict_type"] for fact in facts], ["embedded_pub_mismatch", "filing_date_mismatch"])
        for index, fact in enumerate(facts, 1):
            self.assertEqual(fact, {"fact_id": f"ID{index:02d}", "table_pub": "HK99000101A",
                             "embedded_publication": "CN99000101A", "application_number": "202519990101.1",
                             "filing_date_table": "2026-04-28", "filing_date_embedded": "2025-12-30",
                             "parent_application": None, "parent_filing_date": None,
                             "conflict_type": fact["conflict_type"], "span": fact["span"], "detail": fact["detail"]})
            start, end = fact["span"]
            self.assertEqual(record["description"].removeprefix("\ufeff")[start:end],
                             "(10)申请公布号 CN99000101A\r\n(21)申请号 202519990101.1\r\n(22)申请日 2025.12.30")
        date_only = record | {"publication": "WO2099000101A1", "description": "(22)申请日：2025年12月30日\n技术领域\n甲。"}
        (defect,), (fact,) = materials.detect_card_record_defects(date_only)
        self.assertEqual((defect["code"], fact["conflict_type"]), ("identity_conflict", "filing_date_mismatch"))
        self.assertIsNone(fact["embedded_publication"])
        self.assertIsNone(fact["application_number"])
        suspect = date_only | {"biblio_meta": {"filing_date": {"suspect_reason": "同优先级列有不同非空值"}}}
        no_defects, (fact,) = materials.detect_card_record_defects(suspect)
        self.assertEqual(no_defects, [])
        self.assertEqual(fact["conflict_type"], "unknown")

    def test_card_distinct_repeat_inid_fields_preserve_each_alternative(self):
        cases = (
            ("10", "embedded_publication", ["CN99000101A", "CN99000102A"]),
            ("21", "application_number", ["202519990101.1", "202519990102.2"]),
            ("22", "filing_date_embedded", ["2025-12-30", "2026-04-28"]),
        )
        for code, field, alternatives in cases:
            with self.subTest(code=code):
                header = f"({code}) {alternatives[0]}\r\n({code}) {alternatives[1]}\r\n"
                source = header + "具体实施方式\r\n膜片推动滑块调整旁通流量。"
                record = {"publication": "HK99000101A", "description": source}
                defects, facts = materials.detect_card_record_defects(record)
                self.assertEqual([fact[field] for fact in facts], alternatives)
                self.assertEqual([fact["fact_id"] for fact in facts], ["ID01", "ID02"])
                self.assertEqual([defect["code"] for defect in defects], ["identity_conflict", "identity_conflict"])
                for fact in facts:
                    start, end = fact["span"]
                    self.assertIn(fact[field], source[start:end])

    def test_card_identity_application_only_and_parent_notice(self):
        record = {"publication": "WO2099000101A1", "description": "（21）申请号：\n202519990101.1\n技术领域\n阀门。"}
        defects, (fact,) = materials.detect_card_record_defects(record)
        self.assertEqual(defects, [])
        self.assertEqual((fact["conflict_type"], fact["application_number"]), ("unknown", "202519990101.1"))
        self.assertIsNone(fact["embedded_publication"])
        parent = record | {"description": "(62) 分案原申请数据 202519990102.1 2025.12.30\n发明内容\n阀门。",
                           "biblio": {"filing_date": "2026-04-28"}}
        defects, (fact,) = materials.detect_card_record_defects(parent)
        self.assertEqual(defects, [])
        self.assertEqual((fact["conflict_type"], fact["parent_application"], fact["parent_filing_date"]),
                         ("divisional_notice", "202519990102.1", "2025-12-30"))
        self.assertIsNone(fact["application_number"])
        self.assertIsNone(fact["filing_date_embedded"])
        for source in (record | {"publication": "CN99000101A"},
                       record | {"description": "试" * 1500 + "\n(21)申请号 202519990101.1"}):
            self.assertEqual(materials.detect_card_record_defects(source), ([], []))
