"""Synthetic extraction/enrichment contract; native roundtrip in test_ocr_pdf."""
import copy
import unittest
from pathlib import Path
from unittest.mock import patch

from indexary import ocr_pdf
from indexary.ocr import OCRCapability, OCRResult

DIGEST = "a" * 64
CAP = OCRCapability(True, "tesseract v5.4", "b" * 64, "c" * 64, "eng")
FILE = Path("synthetic.pdf")
WORK = Path(".")


def baseline(pages):
    sections = [{"kind": "page", "label": f"Page {i}", "locator": {"page": i}, "text": text}
                for i, text in enumerate(pages, 1)]
    empty = [i for i, text in enumerate(pages, 1) if not text.strip()]
    return {"format": "pdf", "status": "partial" if any(text.strip() for text in pages) else "needs_ocr",
            "metadata": {"page_count": len(pages), "pages_without_text": empty,
                         "text_method": "native text"},
            "sections": sections, "warnings": [ocr_pdf.NATIVE_EMPTY_WARNING]}


class FakeProvider:
    def __init__(self, results):
        self.results = iter(results)
        self.cap = CAP
        self.calls = 0

    def capability(self):
        return self.cap

    def recognize_png(self, data, *, timeout, cancel):
        assert data == b"synthetic raster"
        assert 0 < timeout <= ocr_pdf.MAX_RECOGNIZE_SECONDS
        self.calls += 1
        return next(self.results)


class EnrichmentTests(unittest.TestCase):
    def enrich(self, data, provider, **kwargs):
        return ocr_pdf.enrich_pdf_ocr(data, FILE, DIGEST, provider, workspace=WORK, **kwargs)

    def test_only_empty_pages_append_provenance_and_no_text_completion(self):
        original = baseline(["Native page", "", " ", ""])
        # Layout provider's existing text is a reason NOT to OCR this page.
        original["sections"].append({"kind": "table", "label": "Existing table",
                                     "locator": {"page": 4}, "text": "Existing table text"})
        before = copy.deepcopy(original)
        provider = FakeProvider([OCRResult("ok", "MINT\x00 NEEDLE"), OCRResult("no_text")])
        progress = []
        with patch.object(ocr_pdf, "_render", return_value=b"synthetic raster") as render:
            result = self.enrich(original, provider, progress=lambda *args: progress.append(args))
        self.assertEqual([call.args[2] for call in render.call_args_list], [2, 3])
        self.assertTrue(all(call.args[:2] == (FILE, DIGEST) for call in render.call_args_list))
        self.assertTrue(all(call.kwargs["workspace"] == WORK and 0 < call.kwargs["timeout"] <= 20
                            for call in render.call_args_list))
        self.assertEqual(progress, [(2, 1, 2), (3, 2, 2)])
        self.assertEqual(result["sections"][:-1], original["sections"])
        self.assertEqual(result["sections"][-1], {"kind": "ocr_page", "label": "PDF page 2 (OCR)",
                                                  "locator": {"page": 2, "source": "ocr"},
                                                  "text": "MINT NEEDLE"})
        self.assertEqual(result["metadata"]["pages_without_text"], [2, 3, 4])
        self.assertEqual(result["metadata"]["ocr_completed_pages"], [2, 3])
        self.assertEqual([entry["status"] for entry in result["metadata"]["ocr_pages"]], ["ok", "no_text"])
        for item in result["metadata"]["ocr_pages"]:
            self.assertEqual(item["source_sha256"], DIGEST)
            self.assertEqual(item["executable_sha256"], CAP.executable_sha256)
            self.assertEqual(item["model_sha256"], CAP.model_sha256)
            self.assertEqual(item["version"], CAP.version)
            self.assertEqual(item["language"], CAP.language)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["warnings"][:len(original["warnings"])], original["warnings"])
        self.assertEqual(original, before)
        # Prior successful/no-text completions and existing layout text never repeat.
        with patch.object(ocr_pdf, "_render") as render:
            self.assertEqual(self.enrich(result, FakeProvider([])), result)
            render.assert_not_called()

    def test_eight_page_limit_then_repeat_cumulative_no_status_promotion(self):
        original = baseline([""] * 10)
        with patch.object(ocr_pdf, "_render", return_value=b"synthetic raster") as render:
            first = self.enrich(original, FakeProvider([OCRResult("ok", "Recognized")] * 8))
        self.assertEqual(render.call_count, 8)
        self.assertEqual(first["metadata"]["ocr_completed_pages"], list(range(1, 9)))
        self.assertEqual(first["status"], "partial")
        with patch.object(ocr_pdf, "_render", return_value=b"synthetic raster") as render:
            second = self.enrich(first, FakeProvider([OCRResult("ok", "Recognized")] * 2))
        self.assertEqual([call.args[2] for call in render.call_args_list], [9, 10])
        self.assertEqual(second["metadata"]["ocr_completed_pages"], list(range(1, 11)))
        self.assertEqual(second["metadata"]["pages_without_text"], list(range(1, 11)))
        self.assertEqual(second["sections"][:len(first["sections"])], first["sections"])
        self.assertEqual(second["warnings"][:len(first["warnings"])], first["warnings"])
        self.assertEqual(second["status"], "partial")

    def test_no_text_does_not_claim_successful_transcription(self):
        original = baseline([""])
        with patch.object(ocr_pdf, "_render", return_value=b"synthetic raster"):
            result = self.enrich(original, FakeProvider([OCRResult("no_text")]))
        self.assertEqual(result["status"], "needs_ocr")
        self.assertEqual(result["sections"], original["sections"])
        self.assertEqual(result["metadata"]["ocr_completed_pages"], [1])
        self.assertEqual(result["metadata"]["ocr_pages"][0]["status"], "no_text")

    def test_all_or_nothing_after_first_page_success(self):
        original = baseline(["", ""])
        before = copy.deepcopy(original)
        cases = [("timeout", ocr_pdf.OCRPassTimeout), ("cancelled", ocr_pdf.OCRPassCancelled),
                 ("failed", ocr_pdf.OCRPassError), ("unavailable", ocr_pdf.OCRPassError),
                 ("limit", ocr_pdf.OCRPassError), ("invalid_image", ocr_pdf.OCRPassError)]
        for status, error in cases:
            with self.subTest(status=status), patch.object(ocr_pdf, "_render", return_value=b"synthetic raster"):
                with self.assertRaises(error):
                    self.enrich(original, FakeProvider([OCRResult("ok", "First"), OCRResult(status)]))
            self.assertEqual(original, before)
        with patch.object(ocr_pdf, "_render", side_effect=[b"synthetic raster",
                          ocr_pdf.OCRPassError("second render failed")]):
            with self.assertRaises(ocr_pdf.OCRPassError):
                self.enrich(original, FakeProvider([OCRResult("ok", "First")]))
        self.assertEqual(original, before)

    def test_cancel_deadline_and_changed_capability_discard(self):
        original = baseline(["", ""])
        with patch.object(ocr_pdf, "_render") as render:
            with self.assertRaises(ocr_pdf.OCRPassCancelled):
                self.enrich(original, FakeProvider([]), cancel=lambda: True)
            render.assert_not_called()
        with patch.object(ocr_pdf.time, "monotonic", side_effect=[0, 0, 91]), patch.object(ocr_pdf, "_render") as render:
            with self.assertRaises(ocr_pdf.OCRPassTimeout):
                self.enrich(original, FakeProvider([]))
            render.assert_not_called()
        provider = FakeProvider([OCRResult("ok", "First")])
        changed = OCRCapability(True, CAP.version, CAP.executable_sha256, "f" * 64, CAP.language)
        def change(*args, **kwargs):
            provider.cap = changed
            return OCRResult("ok", "Do not index")
        with patch.object(provider, "recognize_png", side_effect=change), patch.object(ocr_pdf, "_render", return_value=b"synthetic raster"):
            with self.assertRaisesRegex(ocr_pdf.OCRPassError, "capability changed"):
                self.enrich(original, provider)
        self.assertEqual(original["sections"][0]["text"], "")
        self.assertNotIn("ocr_pages", original["metadata"])

    def test_sanitization_and_section_total_limits(self):
        original = baseline(["Native", "", ""])
        provider = FakeProvider([OCRResult("ok", "A" * 10 + "\ud800"), OCRResult("ok", "second")])
        with patch.object(ocr_pdf, "MAX_SECTION_CHARS", 8), patch.object(ocr_pdf, "MAX_TOTAL_CHARS", 14), patch.object(
                ocr_pdf, "_render", return_value=b"synthetic raster") as render:
            result = self.enrich(original, provider)
        self.assertEqual(render.call_count, 1)
        self.assertEqual(result["sections"][-1]["text"], "A" * 8)
        self.assertEqual(result["metadata"]["ocr_completed_pages"], [2])
        self.assertTrue(result["metadata"]["ocr_pages"][0]["truncated"])
        self.assertEqual(sum(len(s["text"]) for s in result["sections"]), 14)
        self.assertIn("truncated", result["warnings"][-1])
        self.assertEqual(result["status"], "partial")
        with patch.object(ocr_pdf, "_render", return_value=b"synthetic raster"):
            clean = self.enrich(baseline([""]), FakeProvider([OCRResult("ok", "A\ud800B")]))
        self.assertEqual(clean["sections"][-1]["text"], "A?B")

    def test_supplemental_one_native_page_and_default_separate(self):
        original = baseline(["Native 1", "", "Native 3"])
        first = FakeProvider([OCRResult("ok", "Native 3\nRaster signal")])
        with patch.object(ocr_pdf, "_render", return_value=b"synthetic raster") as render:
            mixed = self.enrich(original, first, supplemental_page=3)
            self.assertEqual([call.args[2] for call in render.call_args_list], [3])
        self.assertEqual(mixed["sections"][:-1], original["sections"])
        self.assertEqual(mixed["sections"][-1]["locator"], {"page": 3, "source": "ocr_supplemental"})
        self.assertEqual(mixed["metadata"]["ocr_supplemental_completed_pages"], [3])
        self.assertEqual(mixed["metadata"]["ocr_supplemental_pages"][0]["scope"], "whole-page-supplemental")
        with patch.object(ocr_pdf, "_render", return_value=b"synthetic raster") as render:
            empty = self.enrich(mixed, FakeProvider([OCRResult("ok", "Other raster")]))
            self.assertEqual([call.args[2] for call in render.call_args_list], [2])
        with patch.object(ocr_pdf, "_render", return_value=b"synthetic raster") as render:
            other = self.enrich(empty, FakeProvider([OCRResult("no_text")]), supplemental_page=1)
            self.assertEqual([call.args[2] for call in render.call_args_list], [1])
        self.assertEqual(other["metadata"]["ocr_supplemental_completed_pages"], [3, 1])
        self.assertEqual(other["metadata"]["ocr_completed_pages"], [2])
        self.assertEqual(other["sections"], empty["sections"])
        with patch.object(ocr_pdf, "_render") as render:
            self.assertEqual(self.enrich(other, FakeProvider([]), supplemental_page=3), other)
            self.assertEqual(self.enrich(other, FakeProvider([])), other)
            render.assert_not_called()

    def test_supplemental_rejects_failed_empty_unvisited_stale_and_cancel(self):
        original = baseline(["Native", "", "Native failed"])
        original["metadata"]["failed_pages"] = [3]
        original["metadata"]["page_count"] = 4
        for page in (True, 0, -1, 2, 3, 4, 5):
            with self.subTest(page=page), patch.object(ocr_pdf, "_render") as render:
                with self.assertRaises(ocr_pdf.OCRPassError):
                    self.enrich(original, FakeProvider([]), supplemental_page=page)
                render.assert_not_called()
        before = copy.deepcopy(original)
        with patch.object(ocr_pdf, "_render", return_value=b"synthetic raster"):
            with self.assertRaises(ocr_pdf.OCRPassCancelled):
                self.enrich(original, FakeProvider([OCRResult("cancelled")]), supplemental_page=1)
        self.assertEqual(original, before)
        with patch.object(ocr_pdf, "_render", return_value=b"synthetic raster"):
            mixed = self.enrich(original, FakeProvider([OCRResult("ok", "Image")]), supplemental_page=1)
        mixed["metadata"]["ocr_supplemental_pages"][0]["source_sha256"] = "d"*64
        with patch.object(ocr_pdf, "_render") as render, self.assertRaises(ocr_pdf.OCRPassError):
            self.enrich(mixed, FakeProvider([]), supplemental_page=1)
        render.assert_not_called()

    def test_missing_or_bad_provenance_refused_no_render(self):
        original = baseline([""])
        cases = []
        bad = copy.deepcopy(original); bad["metadata"]["pages_without_text"] = [True]; cases.append(bad)
        bad = copy.deepcopy(original); bad["metadata"]["pages_without_text"] = [2]; cases.append(bad)
        bad = copy.deepcopy(original); bad["sections"] = []; cases.append(bad)
        bad = copy.deepcopy(original); bad["metadata"]["ocr_pages"] = [{"page": 1, "status": "ok", "source_sha256": "d" * 64}]; cases.append(bad)
        for bad in cases:
            with patch.object(ocr_pdf, "_render") as render, self.assertRaises(ocr_pdf.OCRPassError):
                self.enrich(bad, FakeProvider([]))
            render.assert_not_called()


if __name__ == "__main__":
    unittest.main()
