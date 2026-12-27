import hashlib
import importlib.util
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from indexary.extractors import SUPPORTED_EXTENSIONS, extract_document
from indexary import extractors as e


class ExtractorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def file(self, name, contents):
        path = self.root / name
        path.write_bytes(contents)
        return path

    def zip(self, name, members):
        path = self.root / name
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for key, value in members.items():
                z.writestr(key, value)
        return path

    def extract(self, path):
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        result = extract_document(path)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)
        self.assertEqual(set(result), {"format", "status", "metadata", "sections", "warnings"})
        self.assertEqual(json.loads(json.dumps(result, ensure_ascii=False)), result)
        for section in result["sections"]:
            self.assertEqual(set(section), {"kind", "label", "locator", "text"})
            self.assertIsInstance(section["text"], str)
        return result

    def test_text_unicode_and_original_line_locations(self):
        result = self.extract(self.file("book.txt", "第一章 café\nsecond line\n\nnext paragraph\n".encode("utf-8")))
        self.assertEqual(result["status"], "ok")
        self.assertEqual([x["locator"] for x in result["sections"]],
                         [{"line_start": 1, "line_end": 2}, {"line_start": 4, "line_end": 4}])
        self.assertIn("第一章 café", result["sections"][0]["text"])

    def test_markdown_heading_and_bom(self):
        result = self.extract(self.file("doc.md", "# Heading\nBody α\n\n## Next\n".encode("utf-16")))
        self.assertEqual(result["status"], "ok")
        self.assertEqual([x["kind"] for x in result["sections"]], ["heading", "paragraph", "heading"])
        self.assertEqual(result["sections"][2]["locator"], {"line_start": 4, "line_end": 4})

    def test_csv_real_record_positions_and_quoted_newline(self):
        result = self.extract(self.file("data.csv", b'Name,Note\r\nA,"one\r\ntwo"\r\nB,"comma,inside"\r\n'))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sections"][1]["locator"], {"row": 2, "line_start": 2, "line_end": 3})
        self.assertEqual(result["sections"][1]["text"], "A\tone\r\ntwo")
        self.assertEqual(result["sections"][2]["text"], "B\tcomma,inside")

    def test_static_html_does_not_execute_or_load_external_resources(self):
        result = self.extract(self.file("web.html", b'<h1>Visible title</h1>\n<script>secret JS</script>\n'
                                             b'<p>Hello &amp; world</p><style>.secret{display:none}</style>'
                                             b'<img src="https://example.invalid/no"><p>Last</p>'))
        self.assertEqual(result["status"], "ok")
        texts = "\n".join(x["text"] for x in result["sections"])
        self.assertIn("Visible title", texts)
        self.assertIn("Hello & world", texts)
        self.assertNotIn("secret JS", texts)
        self.assertNotIn(".secret", texts)
        self.assertNotIn("https:", texts)

    def test_binary_malformed_and_unsupported(self):
        for name, contents in [("bad.txt", b"bad\x00text"), ("bad2.txt", b"\xff\x88"),
                               ("bad.csv", b'"unfinished'), ("bad.pdf", b"not a pdf")]:
            result = self.extract(self.file(name, contents))
            self.assertEqual(result["status"], "error", result)
            self.assertEqual(result["sections"], [])
        self.assertEqual(extract_document(self.root / "bad.exe")["status"], "unsupported")

    def test_archive_inventory_never_extracts(self):
        path = self.zip("bundle.zip", {"docs/readme.txt": "document words", "docs/more.txt": "second"})
        result = self.extract(path)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sections"][0]["locator"], {"entry": "docs/readme.txt"})
        self.assertNotIn("document words", result["sections"][0]["text"])
        self.assertFalse((self.root / "docs").exists())

    def test_archive_unsafe_paths_and_case_ambiguity(self):
        for index, members in enumerate([
            {"../escape.txt": "x"}, {"/absolute.txt": "x"},
            {"A.txt": "a", "a.txt": "b"},
        ]):
            result = self.extract(self.zip(f"unsafe{index}.zip", members))
            self.assertEqual(result["status"], "error", result)
            self.assertEqual(result["sections"], [])

    def test_archive_literal_backslash_rejected(self):
        # ZipInfo normalizes OS path separators when writing on Windows.
        # Replace an equal-length marker in both ZIP headers, so the fixture
        # contains a genuine malformed member name even on that platform.
        path = self.zip("unsafe_backslash.zip", {"a!b": "x"})
        raw = path.read_bytes()
        self.assertEqual(raw.count(b"a!b"), 2)
        path.write_bytes(raw.replace(b"a!b", b"a\\b"))
        self.assertEqual(path.read_bytes().count(b"a\\b"), 2)
        with zipfile.ZipFile(path) as archive:
            self.assertEqual([info.orig_filename for info in archive.infolist()], ["a\\b"])
        result = self.extract(path)
        self.assertEqual(result["status"], "error", result)
        self.assertEqual(result["sections"], [])
        self.assertIn("Unsafe archive member path", result["warnings"][0])

    def test_zip_symlink_rejected(self):
        path = self.root / "link.zip"
        with zipfile.ZipFile(path, "w") as z:
            info = zipfile.ZipInfo("link")
            info.create_system = 3
            info.external_attr = 0o120777 << 16
            z.writestr(info, "target")
        self.assertEqual(self.extract(path)["status"], "error")

    def test_zip_limits(self):
        path = self.zip("big.zip", {"one.txt": "A"*100, "two.txt": "B"*100})
        with patch.object(e, "MAX_ZIP_BYTES", 150):
            result = self.extract(path)
            self.assertEqual(result["status"], "error")
            self.assertIn("expanded size", result["warnings"][0])
        with patch.object(e, "MAX_ZIP_ENTRIES", 1):
            self.assertEqual(self.extract(path)["status"], "error")

    def test_oversize_and_truncation_explicit(self):
        path = self.file("bounded.txt", b"abcdefgh\n\nijklmnop\n")
        with patch.object(e, "MAX_TEXT_BYTES", 5):
            self.assertEqual(self.extract(path)["status"], "error")
        with patch.object(e, "MAX_SECTION_CHARS", 4):
            result = self.extract(path)
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["sections"][0]["text"], "abcd")
        with patch.object(e, "MAX_SECTIONS", 1):
            result = self.extract(path)
            self.assertEqual(result["status"], "partial")
            self.assertEqual(len(result["sections"]), 1)

    def test_xml_dtd_utf8_and_utf16_rejected(self):
        content = '<!DOCTYPE doc [<!ENTITY bomb "expanded">]><doc>&bomb;</doc>'
        for index, enc in enumerate(("utf-8", "utf-16")):
            p = self.zip(f"unsafe{index}.docx", {"word/document.xml": content.encode(enc)})
            result = self.extract(p)
            self.assertEqual(result["status"], "error")
            self.assertIn("DTD/entity", result["warnings"][0])

    def test_xml_depth_and_byte_limit(self):
        content = '<a>'*12 + '</a>'*12
        path = self.zip("deep.docx", {"word/document.xml": content})
        with patch.object(e, "MAX_XML_DEPTH", 10):
            result = self.extract(path)
            self.assertEqual(result["status"], "error")
            self.assertIn("nesting", result["warnings"][0])
        with patch.object(e, "MAX_XML_BYTES", 20):
            self.assertEqual(self.extract(path)["status"], "error")

    def test_docx_body_tables_and_heading(self):
        ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        doc = f"""<w:document xmlns:w="{ns}"><w:body>
          <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Heading α</w:t></w:r></w:p>
          <w:p><w:r><w:t>One</w:t><w:tab/><w:t>Two</w:t></w:r></w:p>
          <w:tbl><w:tr><w:tc><w:p><w:r><w:t>A1</w:t></w:r></w:p></w:tc><w:tc>
             <w:p><w:r><w:t>B1</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
          <w:p><w:r><w:t>After table</w:t></w:r></w:p>
          </w:body></w:document>"""
        result = self.extract(self.zip("minimal.docx", {"word/document.xml": doc}))
        self.assertEqual(result["status"], "ok", result)
        secs = result["sections"]
        self.assertEqual([s["kind"] for s in secs], ["heading", "paragraph", "table_row", "paragraph"])
        self.assertEqual(secs[0]["locator"], {"paragraph": 1, "style": "Heading1"})
        self.assertEqual(secs[1]["text"], "One\tTwo")
        self.assertEqual(secs[2]["locator"], {"table": 1, "row": 1})
        self.assertEqual(secs[2]["text"], "A1\tB1")
        self.assertEqual(secs[3]["locator"], {"paragraph": 3})

    def test_xlsx_mapping_names_sparse_rows_shared_formulas(self):
        ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        rns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        relns = "http://schemas.openxmlformats.org/package/2006/relationships"
        workbook = f'<workbook xmlns="{ns}" xmlns:r="{rns}"><sheets><sheet name="Budget 2026" sheetId="5" r:id="rId9"/></sheets></workbook>'
        relationships = f'<Relationships xmlns="{relns}"><Relationship Id="rId9" Type="{rns}/worksheet" Target="/xl/worksheets/custom.xml"/><Relationship Id="s" Type="{rns}/sharedStrings" Target="sharedStrings.xml"/></Relationships>'
        shared = f'<sst xmlns="{ns}"><si><r><t>Rich</t></r><r><t> text</t></r><rPh sb="0" eb="1"><t>phonetic</t></rPh></si></sst>'
        sheet = f'<worksheet xmlns="{ns}"><sheetData><row r="7"><c r="A7" t="s"><v>0</v></c><c r="D7" t="inlineStr"><is><t>Привет</t></is></c><c r="F7"><f>1+2</f><v>3</v></c></row><row r="14"><c r="B14"><f>2+3</f></c></row></sheetData></worksheet>'
        result = self.extract(self.zip("book.xlsx", {"xl/workbook.xml": workbook,
            "xl/_rels/workbook.xml.rels": relationships, "xl/sharedStrings.xml": shared,
            "xl/worksheets/custom.xml": sheet}))
        self.assertEqual(result["status"], "partial", result)
        self.assertEqual(result["sections"][0]["locator"], {"sheet": "Budget 2026", "row": 7})
        self.assertEqual(result["sections"][0]["text"], "A7: Rich text\tD7: Привет\tF7: 3 [formula =1+2]")
        self.assertEqual(result["sections"][1]["locator"]["row"], 14)
        self.assertIn("no cached result", result["sections"][1]["text"])

    def test_external_sheet_not_followed(self):
        ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        rns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        relns = "http://schemas.openxmlformats.org/package/2006/relationships"
        workbook = f'<workbook xmlns="{ns}" xmlns:r="{rns}"><sheets><sheet name="External" r:id="rId1"/></sheets></workbook>'
        rels = f'<Relationships xmlns="{relns}"><Relationship Id="rId1" Type="{rns}/worksheet" TargetMode="External" Target="https://example.invalid/sheet"/></Relationships>'
        result = self.extract(self.zip("external.xlsx", {"xl/workbook.xml": workbook, "xl/_rels/workbook.xml.rels": rels}))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["sections"], [])

    def test_pptx_real_order_table_and_notes(self):
        pns = "http://schemas.openxmlformats.org/presentationml/2006/main"
        ans = "http://schemas.openxmlformats.org/drawingml/2006/main"
        rns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        relns = "http://schemas.openxmlformats.org/package/2006/relationships"
        presentation = f'<p:presentation xmlns:p="{pns}" xmlns:r="{rns}"><p:sldIdLst><p:sldId id="300" r:id="z"/><p:sldId id="301" r:id="a"/></p:sldIdLst></p:presentation>'
        rels = f'<Relationships xmlns="{relns}"><Relationship Id="z" Type="{rns}/slide" Target="slides/slide7.xml"/><Relationship Id="a" Type="{rns}/slide" Target="slides/slide1.xml"/></Relationships>'
        slide7 = f'<p:sld xmlns:p="{pns}" xmlns:a="{ans}"><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Actual first</a:t></a:r></a:p></p:txBody></p:sp><a:tbl><a:tr><a:tc><a:txBody><a:p><a:r><a:t>Cell A</a:t></a:r></a:p></a:txBody></a:tc></a:tr></a:tbl></p:spTree></p:cSld></p:sld>'
        slide1 = f'<p:sld xmlns:p="{pns}" xmlns:a="{ans}"><p:cSld><p:spTree><p:sp><a:p><a:r><a:t>Actual second</a:t></a:r></a:p></p:sp></p:spTree></p:cSld></p:sld>'
        srels = f'<Relationships xmlns="{relns}"><Relationship Id="note" Type="{rns}/notesSlide" Target="../notesSlides/notesSlide2.xml"/></Relationships>'
        note = f'<p:notes xmlns:p="{pns}" xmlns:a="{ans}"><p:cSld><p:spTree><p:sp><p:nvSpPr><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr><p:txBody><a:p><a:r><a:t>Speaker says this</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:notes>'
        result = self.extract(self.zip("deck.pptx", {"ppt/presentation.xml": presentation,
            "ppt/_rels/presentation.xml.rels": rels, "ppt/slides/slide7.xml": slide7,
            "ppt/slides/slide1.xml": slide1, "ppt/slides/_rels/slide7.xml.rels": srels,
            "ppt/notesSlides/notesSlide2.xml": note}))
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual([x["kind"] for x in result["sections"]], ["slide", "table_row", "speaker_notes", "slide"])
        self.assertEqual(result["sections"][0]["text"], "Actual first")
        self.assertEqual(result["sections"][1]["locator"], {"slide": 1, "table": 1, "row": 1})
        self.assertEqual(result["sections"][2]["text"], "Speaker says this")
        self.assertEqual(result["sections"][3]["locator"], {"slide": 2})

    @unittest.skipUnless(importlib.util.find_spec("pypdf"), "pypdf missing")
    def test_pdf_text_pages_blank_and_encrypted(self):
        from pypdf import PdfWriter
        from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
        writer = PdfWriter()
        page = writer.add_blank_page(612, 792)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
        contents = DecodedStreamObject()
        contents.set_data(b"BT /F1 12 Tf 72 720 Td (Indexary PDF text) Tj ET")
        page[NameObject("/Contents")] = writer._add_object(contents)
        writer.add_blank_page(612, 792)
        source = self.root / "mixed.pdf"
        with source.open("wb") as f:
            writer.write(f)
        result = self.extract(source)
        self.assertEqual(result["status"], "partial", result)
        self.assertIn("Indexary PDF text", result["sections"][0]["text"])
        self.assertEqual(result["sections"][0]["locator"], {"page": 1})
        self.assertEqual(result["metadata"]["pages_without_text"], [2])
        blank = PdfWriter()
        blank.add_blank_page(100,100)
        source = self.root / "blank.pdf"
        with source.open("wb") as f:
            blank.write(f)
        self.assertEqual(self.extract(source)["status"], "needs_ocr")
        blank.encrypt("secret")
        source = self.root / "encrypted.pdf"
        with source.open("wb") as f:
            blank.write(f)
        result = self.extract(source)
        self.assertEqual(result["status"], "error")
        self.assertIn("Encrypted PDF", result["warnings"][0])

    @unittest.skipUnless(importlib.util.find_spec("docx"), "python-docx fixture library missing")
    def test_real_docx_fixture(self):
        from docx import Document
        d = Document()
        d.add_heading("Real Word heading", 1)
        d.add_paragraph("Real Word paragraph")
        table = d.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "first"
        table.cell(0, 1).text = "second"
        p = self.root / "actual.docx"
        d.save(p)
        result = self.extract(p)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual([s["kind"] for s in result["sections"]], ["heading", "paragraph", "table_row"])
        self.assertEqual(result["sections"][2]["text"], "first\tsecond")

    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "openpyxl fixture library missing")
    def test_real_xlsx_fixture(self):
        from openpyxl import Workbook
        w = Workbook()
        w.active.title = "Real Sheet"
        w.active["C9"] = "Needle"
        w.active["D9"] = 12
        p = self.root / "actual.xlsx"
        w.save(p)
        result = self.extract(p)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["sections"][0]["locator"], {"sheet":"Real Sheet","row":9})
        self.assertIn("C9: Needle\tD9: 12", result["sections"][0]["text"])

    @unittest.skipUnless(importlib.util.find_spec("pptx"), "python-pptx fixture library missing")
    def test_real_pptx_fixture(self):
        from pptx import Presentation
        from pptx.util import Inches
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
        box.text = "Real Slide"
        slide.notes_slide.notes_text_frame.text = "Actual notes"
        p = self.root / "actual.pptx"
        deck.save(p)
        result = self.extract(p)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["sections"][0]["text"], "Real Slide")
        self.assertEqual(result["sections"][1]["text"], "Actual notes")

    def test_symlink_refusal(self):
        source = self.file("source.txt", b"secret")
        link = self.root / "link.txt"
        try:
            link.symlink_to(source)
        except OSError:
            self.skipTest("No symlink privileges")
        result = extract_document(link)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["sections"], [])

    def test_supported_extensions(self):
        self.assertEqual(SUPPORTED_EXTENSIONS,
                         {".pdf", ".docx", ".xlsx", ".pptx", ".txt", ".md", ".csv", ".html", ".htm", ".zip"})


if __name__ == "__main__":
    unittest.main()
