"""Optional actual image-only PDF -> shared renderer -> local OCR proof."""
import hashlib
import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from indexary.ocr import TesseractOCR


def image_only_pdf(jpeg: bytes) -> bytes:
    """Small valid PDF containing a raster image, never searchable text."""
    content = b"q 700 0 0 410 0 0 cm /Im0 Do Q"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 700 410] "
        b"/Resources << /XObject << /Im0 4 0 R >> >> /Contents 5 0 R >>",
        (b"<< /Type /XObject /Subtype /Image /Width 1400 /Height 820 /ColorSpace /DeviceRGB "
         b"/BitsPerComponent 8 /Filter /DCTDecode /Length " + str(len(jpeg)).encode()
         + b" >>\nstream\n" + jpeg + b"\nendstream"),
        (b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n"
         + content + b"\nendstream"),
    ]
    pdf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for num, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{num} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(pdf)


@unittest.skipUnless(os.name == "nt" and os.environ.get("INDEXARY_TEST_TESSERACT")
                     and os.environ.get("INDEXARY_TEST_TESSDATA")
                     and importlib.util.find_spec("pypdf") and importlib.util.find_spec("pypdfium2")
                     and importlib.util.find_spec("indexary.visual_preview"),
                     "Native OCR and optional shared PDF page renderer required.")
class ScannedPdfOcrTest(unittest.TestCase):
    def test_image_only_pdf_native_ocr_no_source_change(self):
        from pypdf import PdfReader
        from indexary.visual_preview import png_dimensions, render_pdf_page

        # Generate by painting invented text in memory, not desktop capture.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            raster, page = root / "synthetic.jpg", root / "scanned.pdf"
            ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            script = """
Add-Type -AssemblyName System.Drawing
$b = New-Object Drawing.Bitmap(1400,820)
$g = [Drawing.Graphics]::FromImage($b)
$f = New-Object Drawing.Font('Arial', 54, [Drawing.FontStyle]::Regular, [Drawing.GraphicsUnit]::Pixel)
try {
  $g.Clear([Drawing.Color]::White)
  $g.TextRenderingHint = [Drawing.Text.TextRenderingHint]::AntiAliasGridFit
  $g.DrawString('SCANNED DOCUMENT', $f, [Drawing.Brushes]::Black, 80, 110)
  $g.DrawString('SYNTHETIC ARCHIVE 7362', $f, [Drawing.Brushes]::Black, 80, 245)
  $g.DrawString('NO EMBEDDED TEXT LAYER', $f, [Drawing.Brushes]::Black, 80, 380)
  $b.Save($env:INDEXARY_OCR_PDF_JPEG, [Drawing.Imaging.ImageFormat]::Jpeg)
} finally { $f.Dispose(); $g.Dispose(); $b.Dispose() }
"""
            subprocess.run([str(ps), "-NoProfile", "-NonInteractive", "-Command", script],
                           env=dict(os.environ, INDEXARY_OCR_PDF_JPEG=str(raster)),
                           check=True, timeout=20, capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            page.write_bytes(image_only_pdf(raster.read_bytes()))
            source = page.read_bytes()
            digest = hashlib.sha256(source).hexdigest()
            with page.open("rb") as f:
                reader = PdfReader(f)
                self.assertEqual(len(reader.pages), 1)
                self.assertFalse(reader.pages[0].extract_text().strip())
            rendered = render_pdf_page(page, digest, 1, workspace=root, max_edge=2400)
            width, height = png_dimensions(rendered)
            self.assertLessEqual(max(width, height), 2400)
            self.assertGreaterEqual(width, 2390)
            self.assertAlmostEqual(width / height, 700 / 410, delta=0.01)
            provider = TesseractOCR(Path(os.environ["INDEXARY_TEST_TESSERACT"]),
                                    Path(os.environ["INDEXARY_TEST_TESSDATA"]))
            self.assertTrue(provider.capability().available)
            result = provider.recognize_png(rendered, timeout=10)
            self.assertEqual(result.status, "ok", result.warning)
            actual = [line for line in result.text.splitlines() if line.strip()]
            self.assertEqual(actual, ["SCANNED DOCUMENT", "SYNTHETIC ARCHIVE 7362", "NO EMBEDDED TEXT LAYER"])
            # Actual pure enrichment, starting from the real baseline extractor.
            from indexary.extractors import extract_document
            from indexary.ocr_pdf import enrich_pdf_ocr
            baseline = extract_document(page)
            self.assertEqual(baseline["status"], "needs_ocr")
            self.assertEqual(baseline["metadata"]["pages_without_text"], [1])
            enriched = enrich_pdf_ocr(baseline, page, digest, provider, workspace=root)
            self.assertEqual(enriched["status"], "partial")
            self.assertEqual(enriched["sections"][:len(baseline["sections"])], baseline["sections"])
            self.assertEqual(enriched["sections"][-1]["locator"], {"page": 1, "source": "ocr"})
            self.assertEqual([line for line in enriched["sections"][-1]["text"].splitlines() if line.strip()], actual)
            self.assertEqual(enriched["metadata"]["ocr_completed_pages"], [1])
            self.assertEqual(enriched["metadata"]["ocr_pages"][0]["source_sha256"], digest)
            self.assertEqual(enriched["metadata"]["ocr_pages"][0]["model_sha256"], provider.capability().model_sha256)
            self.assertEqual(enrich_pdf_ocr(enriched, page, digest, provider, workspace=root), enriched)
            self.assertNotIn("ocr_pages", baseline["metadata"])
            self.assertEqual(page.read_bytes(), source)
            self.assertEqual(set(item.name for item in root.iterdir()), {"synthetic.jpg", "scanned.pdf"})

            # Product transaction path: real source extractor, actual renderer
            # and local Tesseract, canonical JSON, FTS, and repeat opt-in.
            from indexary.library import Library
            library_path = root / "index"
            with Library(library_path) as library:
                self.assertEqual(library.scan([page])["indexed"], 1)
                doc_id = library.list_documents()[0]["id"]
                before = library.get_document(doc_id)
                self.assertEqual(before["status"], "needs_ocr")
                self.assertFalse(library.search('"SYNTHETIC ARCHIVE"'))
                record = library.enrich_pdf_ocr(doc_id, provider)
                self.assertEqual(record["source"]["sha256"], digest)
                self.assertEqual(record["sections"][:len(before["sections"])], before["sections"])
                self.assertEqual(record["metadata"]["ocr_completed_pages"], [1])
                self.assertEqual(record["metadata"]["ocr_pages"][0]["source_sha256"], digest)
                self.assertEqual(record["metadata"]["ocr_pages"][0]["executable_sha256"], provider.capability().executable_sha256)
                self.assertEqual(record["metadata"]["ocr_pages"][0]["model_sha256"], provider.capability().model_sha256)
                self.assertEqual(record["metadata"]["ocr_pages"][0]["status"], "ok")
                hit = library.search('"SYNTHETIC ARCHIVE"')[0]
                self.assertEqual(hit["id"], doc_id)
                self.assertEqual(hit["locator"], {"page":1,"source":"ocr"})
                self.assertIn("7362", hit["text"])
                self.assertEqual(library.enrich_pdf_ocr(doc_id, provider), record)
                self.assertEqual(library.scan([page])["skipped"], 1)
                self.assertEqual(library.get_document(doc_id), record)
                self.assertEqual(library.search('"SYNTHETIC ARCHIVE"')[0], hit)
            with Library(library_path) as reopened:
                self.assertEqual(reopened.get_document(doc_id), record)
                self.assertEqual(reopened.search('"SYNTHETIC ARCHIVE"')[0], hit)
            self.assertEqual(page.read_bytes(), source)
            self.assertEqual(hashlib.sha256(page.read_bytes()).hexdigest(), digest)
            self.assertEqual(set(item.name for item in root.iterdir()), {"synthetic.jpg", "scanned.pdf", "index"})
            allowed_files = {"indexary.sqlite3", "indexary.sqlite3-shm", "indexary.sqlite3-wal",
                             f"document-{doc_id}.json"}
            self.assertTrue(all(p.name in allowed_files for p in library_path.rglob("*") if p.is_file()))

            # An image-only scan with an added tiny native header is a mixed
            # page. Default OCR must still skip it; explicit selected-page
            # supplemental recognition is a distinct action.
            from pypdf import PdfWriter
            from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
            from unittest.mock import patch
            mixed = root / "mixed.pdf"
            overlay_writer = PdfWriter()
            overlay = overlay_writer.add_blank_page(700, 410)
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                     NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            overlay[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): overlay_writer._add_object(font)})})
            native_content = DecodedStreamObject()
            native_content.set_data(b"BT /F1 8 Tf 8 400 Td (Typed header) Tj ET")
            overlay[NameObject("/Contents")] = overlay_writer._add_object(native_content)
            with page.open("rb") as original_pdf:
                mixed_writer = PdfWriter()
                original_page = PdfReader(original_pdf).pages[0]
                original_page.merge_page(overlay)
                mixed_writer.add_page(original_page)
                with mixed.open("wb") as f:
                    mixed_writer.write(f)
            mixed_original = mixed.read_bytes()
            with Library(root / "mixed-index") as library:
                self.assertEqual(library.scan([mixed])["indexed"], 1)
                mixed_id = library.list_documents()[0]["id"]
                native = library.get_document(mixed_id)
                self.assertIn("Typed header", native["sections"][0]["text"])
                self.assertFalse(native["metadata"].get("pages_without_text"))
                self.assertFalse(library.search('"SYNTHETIC ARCHIVE"'))
                with patch("indexary.ocr_pdf.enrich_pdf_ocr") as helper:
                    self.assertEqual(library.enrich_pdf_ocr(mixed_id, provider), native)
                helper.assert_not_called()
                self.assertFalse(library.search('"SYNTHETIC ARCHIVE"'))
                from indexary.library import ocr_revision
                mixed_digest = hashlib.sha256(mixed_original).hexdigest()
                supplemented = library.enrich_pdf_ocr(mixed_id, provider, supplemental_page=1,
                                                       expected_revision=ocr_revision(native))
                self.assertEqual(supplemented["status"], native["status"])
                self.assertEqual(supplemented["sections"][:len(native["sections"])], native["sections"])
                self.assertEqual(supplemented["metadata"]["ocr_supplemental_completed_pages"], [1])
                receipt = supplemented["metadata"]["ocr_supplemental_pages"][0]
                self.assertEqual((receipt["page"],receipt["source_sha256"],receipt["scope"],receipt["status"]),
                                 (1,mixed_digest,"whole-page-supplemental","ok"))
                hit = library.search('"SYNTHETIC ARCHIVE"')[0]
                self.assertEqual(hit["locator"], {"page":1,"source":"ocr_supplemental"})
                self.assertIn("7362", hit["text"])
                self.assertIn("supplemental OCR",hit["label"])
                self.assertTrue(any(result["locator"] == {"page":1} for result in library.search("Typed header")))
                with patch.object(provider,"recognize_png") as recognize:
                    self.assertEqual(library.enrich_pdf_ocr(mixed_id,provider,supplemental_page=1,
                        expected_revision=ocr_revision(supplemented)),supplemented)
                    recognize.assert_not_called()
                self.assertEqual(library.scan([mixed])["skipped"],1)
                self.assertEqual(library.get_document(mixed_id),supplemented)
            with Library(root / "mixed-index") as reopened:
                self.assertEqual(reopened.get_document(mixed_id),supplemented)
                self.assertEqual(reopened.search('"SYNTHETIC ARCHIVE"')[0],hit)
            allowed_files = {"indexary.sqlite3", "indexary.sqlite3-shm", "indexary.sqlite3-wal",
                             f"document-{mixed_id}.json"}
            self.assertTrue(all(p.name in allowed_files for p in (root / "mixed-index").rglob("*") if p.is_file()))
            self.assertEqual(mixed.read_bytes(), mixed_original)




if __name__ == "__main__":
    unittest.main()
