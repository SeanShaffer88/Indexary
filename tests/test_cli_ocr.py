"""Explicit OCR CLI dispatch and privacy-preserving summary contract."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
import unittest
from unittest.mock import patch

from indexary.cli import main
from indexary.library import ocr_revision


class OcrCliTests(unittest.TestCase):
    def test_ocr_requires_explicit_local_configuration(self):
        with patch("indexary.cli.Library") as lib, redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as exc:
                main(["ocr", "42"])
        self.assertEqual(exc.exception.code, 2)
        lib.assert_not_called()

    def test_explicit_ocr_binds_current_revision_and_returns_summary(self):
        record = {"id":42, "status":"needs_ocr", "source":{"path":"private.pdf"},
                  "metadata":{"pages_without_text":[1]},"sections":[]}
        enriched = {**record, "status":"partial", "metadata":{"ocr_completed_pages":[1],
                    "ocr_pages":[{"page":1,"status":"ok"}]}, "sections":[{"text":"private OCR text"}]}
        args = ["ocr","42","--tesseract","engine.exe","--tessdata","models","--language","eng"]
        stdout, stderr = StringIO(), StringIO()
        with patch("indexary.cli.Library") as lib, patch("indexary.ocr.TesseractOCR") as provider, redirect_stdout(stdout), redirect_stderr(stderr):
            library = lib.return_value.__enter__.return_value
            library.get_document.return_value = record
            library.enrich_pdf_ocr.return_value = enriched
            self.assertEqual(main(args), 0)
            library.enrich_pdf_ocr.assert_called_once_with(42, provider.return_value, expected_revision=ocr_revision(record))
        self.assertEqual(json.loads(stdout.getvalue()), {"id":42, "status":"partial",
            "ocr_completed_pages":[1], "ocr_pages":[{"page":1,"status":"ok"}]})
        self.assertNotIn("private", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

    def test_selected_page_cli_explicit_revision_scope(self):
        record = {"id":42,"status":"ok","metadata":{}}
        args = ["ocr","42","--page","7","--tesseract","engine.exe","--tessdata","models"]
        stdout = StringIO()
        with patch("indexary.cli.Library") as lib, patch("indexary.ocr.TesseractOCR") as provider, redirect_stdout(stdout):
            library = lib.return_value.__enter__.return_value
            library.get_document.return_value = record
            library.enrich_pdf_ocr.return_value = record
            self.assertEqual(main(args),0)
            library.enrich_pdf_ocr.assert_called_once_with(42,provider.return_value,expected_revision=ocr_revision(record),supplemental_page=7)
        self.assertEqual(json.loads(stdout.getvalue())["selected_page"],7)

    def test_failed_ocr_returns_error_not_success_json(self):
        args = ["ocr","42","--tesseract","engine.exe","--tessdata","models"]
        stdout, stderr = StringIO(), StringIO()
        with patch("indexary.cli.Library") as lib, patch("indexary.ocr.TesseractOCR"), redirect_stdout(stdout), redirect_stderr(stderr):
            library = lib.return_value.__enter__.return_value
            library.get_document.return_value = {"id":42}
            library.enrich_pdf_ocr.side_effect = ValueError("provider unavailable")
            self.assertEqual(main(args), 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("provider unavailable", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
