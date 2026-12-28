"""Synthetic persistence tests; native OCR page quality is tested separately."""
import copy
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from indexary.library import Library, Cancelled, ocr_revision


class OcrLibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "sample.pdf"
        self.source.write_bytes(b"%PDF synthetic persistence fixture")
        self.original_bytes = self.source.read_bytes()
        self.sha = hashlib.sha256(self.original_bytes).hexdigest()
        self.library = Library(self.root / "index")
        self.addCleanup(self.library.close)
        self.baseline = {
            "format": "pdf", "status": "partial",
            "metadata": {"page_count": 3, "pages_without_text": [2,3],
                         "pdf_layout": {"status": "pending test metadata"}},
            "warnings": ["native text omitted on some pages"],
            "sections": [{"kind":"page","label":"Page 1","locator":{"page":1},"text":"native sentinel"}],
        }
        self.doc_id, _ = self.library._save(self.source, self.source.stat(), self.sha, self.baseline)
        self.before = self.library.get_document(self.doc_id)
        self.provider = object()

    def addition(self, baseline, path=None, expected_sha=None, provider=None, **kwargs):
        result = copy.deepcopy(baseline)
        assert baseline["metadata"]["pages_without_text"] == [2,3]
        assert path == self.source and expected_sha == self.sha and provider is self.provider
        result["sections"].append({"kind":"ocr_page","label":"PDF page 2 (OCR)",
                                   "locator":{"page":2,"source":"ocr"},"text":"recovered sentinel"})
        def provenance(page, status):
            return {"page":page,"status":status,"provider":"tesseract","version":"fixture","language":"eng",
                    "executable_sha256":"a"*64,"model_sha256":"b"*64,"source_sha256":self.sha,
                    "renderer":"fixture","renderer_version":"fixture","truncated":False}
        result["metadata"]["ocr_pages"] = [provenance(2,"ok"),provenance(3,"no_text")]
        result["metadata"]["ocr_completed_pages"] = [2,3]
        return result

    def mirror(self):
        return json.loads((self.library.records / f"document-{self.doc_id}.json").read_text("utf-8"))

    def test_explicit_enrichment_refresh_search_and_repeat(self):
        self.assertFalse(self.library.search("recovered"))
        with patch("indexary.ocr_pdf.enrich_pdf_ocr", side_effect=self.addition) as helper:
            record = self.library.enrich_pdf_ocr(self.doc_id, self.provider)
            repeat = self.library.enrich_pdf_ocr(self.doc_id, self.provider)
        self.assertEqual(helper.call_count, 1)
        self.assertEqual(record, repeat)
        self.assertEqual(record["id"], self.doc_id)
        self.assertEqual(record["sections"][0], self.before["sections"][0])
        self.assertEqual(record["metadata"]["pdf_layout"], self.before["metadata"]["pdf_layout"])
        self.assertEqual(record["metadata"]["ocr_completed_pages"], [2,3])
        self.assertEqual(record, self.mirror())
        hit = self.library.search("recovered")[0]
        self.assertEqual(hit["locator"], {"page":2,"source":"ocr"})
        self.assertEqual(self.library.search("native")[0]["locator"], {"page":1})
        self.assertEqual(self.source.read_bytes(), self.original_bytes)
        self.assertEqual(self.library.scan([self.source])["skipped"], 1)
        self.assertEqual(self.library.get_document(self.doc_id), record)
        with Library(self.library.workspace) as reopened:
            self.assertEqual(reopened.get_document(self.doc_id), record)
            self.assertEqual(reopened.search("recovered")[0]["locator"], hit["locator"])

    def test_supplemental_transaction_scope_revision_cancel_and_repeat(self):
        from indexary.ocr import OCRCapability, OCRResult
        from indexary import ocr_pdf
        from unittest.mock import Mock
        self.baseline["sections"].extend({"kind":"page","label":f"Page {n}","locator":{"page":n},"text":""} for n in (2,3))
        self.library._save(self.source,self.source.stat(),self.sha,self.baseline)
        self.before = self.library.get_document(self.doc_id)
        cap = OCRCapability(True,"fixture version","a"*64,"b"*64,"eng")
        provider = Mock()
        provider.capability.return_value = cap
        provider.recognize_png.return_value = OCRResult("ok","supplemental raster needle")
        rev = ocr_revision(self.before)
        with patch.object(ocr_pdf,"_render",return_value=b"fixture raster") as render:
            for kwargs in ({"supplemental_page":1}, {"supplemental_page":1,"expected_revision":"f"*64},
                           {"supplemental_page":False,"expected_revision":rev},
                           {"supplemental_page":3,"expected_revision":rev}):
                with self.assertRaises(ValueError):
                    self.library.enrich_pdf_ocr(self.doc_id,provider,**kwargs)
            render.assert_not_called()
            provider.recognize_png.assert_not_called()
            result = self.library.enrich_pdf_ocr(self.doc_id,provider,supplemental_page=1,expected_revision=rev)
            self.assertEqual(render.call_count,1)
            self.assertEqual(result["sections"][:-1],self.before["sections"])
            self.assertEqual(result["metadata"]["pages_without_text"],[2,3])
            self.assertEqual(result["metadata"]["ocr_supplemental_completed_pages"],[1])
            self.assertEqual(result["metadata"]["ocr_supplemental_pages"][0]["source_sha256"],self.sha)
            self.assertEqual(self.library.search("needle")[0]["locator"],{"page":1,"source":"ocr_supplemental"})
            self.assertEqual(result,self.mirror())
            self.assertEqual(self.library.enrich_pdf_ocr(self.doc_id,provider,supplemental_page=1,
                             expected_revision=ocr_revision(result)),result)
            self.assertEqual(render.call_count,1)
            self.assertEqual(provider.recognize_png.call_count,1)
        self.assertEqual(self.source.read_bytes(),self.original_bytes)

    def test_supplemental_cancel_and_concurrent_reindex_do_not_commit(self):
        from indexary.ocr import OCRCapability, OCRResult
        from indexary import ocr_pdf
        from unittest.mock import Mock
        self.baseline["sections"].extend({"kind":"page","label":f"Page {n}","locator":{"page":n},"text":""} for n in (2,3))
        self.library._save(self.source,self.source.stat(),self.sha,self.baseline)
        self.before = self.library.get_document(self.doc_id)
        provider = Mock()
        provider.capability.return_value = OCRCapability(True,"fixture","a"*64,"b"*64,"eng")
        rev = ocr_revision(self.before)
        provider.recognize_png.return_value = OCRResult("cancelled")
        with patch.object(ocr_pdf,"_render",return_value=b"fixture raster"):
            with self.assertRaises(ocr_pdf.OCRPassCancelled):
                self.library.enrich_pdf_ocr(self.doc_id,provider,supplemental_page=1,expected_revision=rev)
        self.assertEqual(self.library.get_document(self.doc_id),self.before)
        self.assertEqual(self.mirror(),self.before)
        replacement = b"%PDF newer synthetic revision"
        sha = hashlib.sha256(replacement).hexdigest()
        def interleave(*args,**kwargs):
            self.source.write_bytes(replacement)
            with Library(self.library.workspace,reconcile=False) as other:
                fresh = copy.deepcopy(self.baseline)
                fresh["sections"][0]["text"] = "replacement native marker"
                other._save(self.source,self.source.stat(),sha,fresh)
            return OCRResult("ok","old raster marker")
        provider.recognize_png.side_effect = interleave
        with patch.object(ocr_pdf,"_render",return_value=b"fixture raster"):
            with self.assertRaisesRegex(ValueError,"Source changed"):
                self.library.enrich_pdf_ocr(self.doc_id,provider,supplemental_page=1,expected_revision=rev)
        current = self.library.get_document(self.doc_id)
        self.assertFalse(current["stale"])
        self.assertEqual(current["source"]["sha256"],sha)
        self.assertEqual(self.mirror(),current)
        self.assertTrue(self.library.search("replacement native"))
        self.assertFalse(self.library.search("old raster"))

    @unittest.skipUnless(os.name == "nt", "Windows drive-remap admission")
    def test_remapped_drive_refused_before_stat_digest_or_provider(self):
        # Model a previously indexed local drive changing category. Never open
        # the network or a real remapped path; only the drive-category call is
        # substituted. Sidecar metadata and search suppress the old revision.
        import ctypes
        from unittest.mock import Mock
        from indexary.library import _safe_stat
        path = self.source
        with patch.object(ctypes.windll.kernel32, "GetDriveTypeW", Mock(return_value=4)), patch(
                "indexary.library._safe_stat", wraps=_safe_stat) as safe, patch("indexary.library._digest") as digest, patch(
                "indexary.ocr_pdf.enrich_pdf_ocr") as helper, patch("indexary.ocr._local_stat") as strict:
            with self.assertRaisesRegex(ValueError,r"Source changed"):
                self.library.enrich_pdf_ocr(self.doc_id,self.provider,
                                            supplemental_page=1,expected_revision=ocr_revision(self.before))
            self.assertNotIn(path,[call.args[0] for call in safe.call_args_list])
            digest.assert_not_called();helper.assert_not_called();strict.assert_not_called()
            self.assertTrue(self.library.get_document(self.doc_id)["stale"])
            self.assertTrue(self.mirror()["stale"])
        self.assertFalse(self.library.search("native"))
        self.assertEqual(path.read_bytes(),self.original_bytes)

    @unittest.skipUnless(os.name == "nt", "Windows drive-remap admission")
    def test_stale_lookup_remapped_drive_refuses_before_stat(self):
        import ctypes
        from unittest.mock import Mock
        from indexary.library import _safe_stat
        with patch.object(ctypes.windll.kernel32,"GetDriveTypeW",Mock(return_value=4)), patch(
                "indexary.library._safe_stat",wraps=_safe_stat) as safe, patch("indexary.library._digest") as digest:
            record=self.library.get_document(self.doc_id)
            self.assertTrue(record["stale"])
            self.assertNotIn(self.source,[call.args[0] for call in safe.call_args_list])
            digest.assert_not_called()
        self.assertFalse(self.library.search("native"))

    @unittest.skipUnless(os.name == "nt", "Windows strict local OCR admission")
    def test_ocr_refuses_fixed_drive_alias_before_component_stat_or_digest(self):
        # GetDriveTypeW may still see a fixed drive; strict admission separately
        # rejects a DOS alias/unknown mapping before visiting components.
        with patch("indexary.ocr._drive_is_local",return_value=False), patch(
                "indexary.ocr._local_component_stat") as component, patch(
                "indexary.library._digest") as digest, patch("indexary.ocr_pdf.enrich_pdf_ocr") as helper:
            with self.assertRaisesRegex(ValueError,"Source changed"):
                self.library.enrich_pdf_ocr(self.doc_id,self.provider,
                                            supplemental_page=1,expected_revision=ocr_revision(self.before))
            component.assert_not_called();digest.assert_not_called();helper.assert_not_called()
        self.assertFalse(self.library.search("native"))

    @unittest.skipUnless(os.name == "nt", "Windows drive alias admission")
    def test_fixed_alias_stale_lookup_refuses_before_source_stat(self):
        import ctypes
        from unittest.mock import Mock
        from indexary.library import _safe_stat
        def alias(drive, buffer, length):
            buffer.value = r"\??\C:\synthetic-aliased-root"
            return len(buffer.value) + 1
        with patch.object(ctypes.windll.kernel32,"GetDriveTypeW",Mock(return_value=3)), patch.object(
                ctypes.windll.kernel32,"QueryDosDeviceW",side_effect=alias), patch(
                "indexary.library._safe_stat",wraps=_safe_stat) as safe, patch(
                "indexary.library._digest") as digest, patch("indexary.ocr_pdf.enrich_pdf_ocr") as helper:
            record=self.library.get_document(self.doc_id)
            self.assertTrue(record["stale"])
            self.assertNotIn(self.source,[call.args[0] for call in safe.call_args_list])
            digest.assert_not_called();helper.assert_not_called()
        self.assertTrue(self.mirror()["stale"])
        self.assertFalse(self.library.search("native"))

    @unittest.skipUnless(os.name == "nt", "Windows drive alias admission")
    def test_fixed_alias_scan_rejected_without_source_walk(self):
        import ctypes
        from unittest.mock import Mock
        from indexary.library import _safe_stat
        def alias(drive, buffer, length):
            buffer.value = r"\??\C:\synthetic-aliased-root"
            return len(buffer.value) + 1
        with patch.object(ctypes.windll.kernel32,"GetDriveTypeW",Mock(return_value=3)), patch.object(
                ctypes.windll.kernel32,"QueryDosDeviceW",side_effect=alias), patch(
                "indexary.library._safe_stat",wraps=_safe_stat) as safe, patch(
                "indexary.library._digest") as digest, patch.object(self.library,"_walk") as walk:
            result=self.library.scan([self.source])
            self.assertEqual(result["errors"],1)
            walk.assert_not_called();digest.assert_not_called()
            self.assertNotIn(self.source,[call.args[0] for call in safe.call_args_list])
        self.assertEqual(self.source.read_bytes(),self.original_bytes)

    def test_provider_failure_and_invalid_replacement_preserve_index(self):
        for error in (ValueError("provider unavailable"), TimeoutError("provider timeout")):
            with patch("indexary.ocr_pdf.enrich_pdf_ocr", side_effect=error):
                with self.assertRaises(type(error)):
                    self.library.enrich_pdf_ocr(self.doc_id, self.provider)
            self.assertEqual(self.library.get_document(self.doc_id), self.before)
            self.assertEqual(self.mirror(), self.before)
        def corrupt(*args, **kwargs):
            result = self.addition(*args, **kwargs)
            result["sections"][0]["text"] = "changed native text"
            return result
        with patch("indexary.ocr_pdf.enrich_pdf_ocr", side_effect=corrupt):
            with self.assertRaisesRegex(ValueError,"replace indexed text"):
                self.library.enrich_pdf_ocr(self.doc_id, self.provider)
        self.assertEqual(self.library.get_document(self.doc_id), self.before)
        self.assertEqual(self.library.search("native")[0]["text"], "native sentinel")
        self.assertFalse(self.library.search("recovered"))

    def test_cancel_before_commit_rolls_back_fts_and_canonical(self):
        def cancel():
            row = self.library.conn.execute("SELECT canonical_json FROM documents WHERE id=?", (self.doc_id,)).fetchone()
            return "ocr_completed_pages" in row[0]
        with patch("indexary.ocr_pdf.enrich_pdf_ocr", side_effect=self.addition):
            with self.assertRaises(Cancelled):
                self.library.enrich_pdf_ocr(self.doc_id, self.provider, cancel=cancel)
        self.assertEqual(self.library.get_document(self.doc_id), self.before)
        self.assertEqual(self.mirror(), self.before)
        self.assertFalse(self.library.search("recovered"))
        self.assertTrue(self.library.search("native"))

    def test_concurrent_same_source_metadata_refresh_wins_cas(self):
        newer = {"status":"ok","provider":"newer layout"}
        def interleave(*args, **kwargs):
            result = self.addition(*args, **kwargs)
            with Library(self.library.workspace, reconcile=False) as other:
                expected = other.conn.execute("SELECT canonical_json FROM documents WHERE id=?", (self.doc_id,)).fetchone()[0]
                self.assertEqual(other._save_layout_only(self.doc_id, expected, newer), (True,True))
            return result
        with patch("indexary.ocr_pdf.enrich_pdf_ocr", side_effect=interleave):
            with self.assertRaisesRegex(ValueError,"index changed"):
                self.library.enrich_pdf_ocr(self.doc_id, self.provider)
        current = self.library.get_document(self.doc_id)
        self.assertEqual(current["metadata"]["pdf_layout"], newer)
        self.assertEqual(self.mirror(), current)
        self.assertFalse(self.library.search("recovered"))
        self.assertTrue(self.library.search("native"))

    def test_failure_of_later_pass_preserves_earlier_ocr(self):
        def first_pass(*args, **kwargs):
            result = self.addition(*args, **kwargs)
            result["metadata"]["ocr_pages"].pop()
            result["metadata"]["ocr_completed_pages"].pop()
            return result
        with patch("indexary.ocr_pdf.enrich_pdf_ocr", side_effect=first_pass):
            first = self.library.enrich_pdf_ocr(self.doc_id, self.provider)
        with patch("indexary.ocr_pdf.enrich_pdf_ocr", side_effect=TimeoutError("later pass")):
            with self.assertRaises(TimeoutError):
                self.library.enrich_pdf_ocr(self.doc_id, self.provider)
        self.assertEqual(self.library.get_document(self.doc_id), first)
        self.assertEqual(self.mirror(), first)
        self.assertEqual(self.library.search("recovered")[0]["locator"]["page"], 2)

    def test_changed_byte_concurrent_reindex_is_not_staled_by_ocr(self):
        replacement = b"%PDF synthetic newer source revision"
        newer_sha = hashlib.sha256(replacement).hexdigest()
        def interleave(*args, **kwargs):
            result = self.addition(*args, **kwargs)
            self.source.write_bytes(replacement)
            with Library(self.library.workspace, reconcile=False) as other:
                newer = copy.deepcopy(self.baseline)
                newer["sections"][0]["text"] = "new revision sentinel"
                self.assertEqual(other._save(self.source, self.source.stat(), newer_sha, newer)[0], self.doc_id)
            return result
        with patch("indexary.ocr_pdf.enrich_pdf_ocr", side_effect=interleave):
            with self.assertRaisesRegex(ValueError, "Source changed"):
                self.library.enrich_pdf_ocr(self.doc_id, self.provider)
        current = self.library.get_document(self.doc_id)
        self.assertFalse(current["stale"])
        self.assertEqual(current["source"]["sha256"], newer_sha)
        self.assertEqual(self.mirror(), current)
        self.assertFalse(self.library.search("native"))
        self.assertFalse(self.library.search("recovered"))
        self.assertTrue(self.library.search("new revision"))

    def test_reviewed_revision_guard_refuses_changed_record_before_provider(self):
        # GUI selects/approves exactly the canonical revision it displays.
        approved = ocr_revision(self.library.get_document(self.doc_id))
        with Library(self.library.workspace, reconcile=False) as other:
            metadata = copy.deepcopy(self.baseline)
            metadata["metadata"]["pages_without_text"] = [3]
            metadata["sections"].append({"kind":"page","label":"Page 2","locator":{"page":2},"text":"new indexed text"})
            other._save(self.source, self.source.stat(), self.sha, metadata)
        current = self.library.get_document(self.doc_id)
        self.assertNotEqual(ocr_revision(current), approved)
        with patch("indexary.ocr_pdf.enrich_pdf_ocr") as helper:
            with self.assertRaisesRegex(ValueError, "changed since OCR approval"):
                self.library.enrich_pdf_ocr(self.doc_id, self.provider, expected_revision=approved)
        helper.assert_not_called()
        self.assertEqual(self.library.get_document(self.doc_id), current)
        self.assertEqual(self.mirror(), current)
        self.assertEqual(self.library.search("new indexed text")[0]["locator"]["page"], 2)
        self.assertFalse(self.library.search("recovered"))

    def test_exact_reviewed_revision_allows_approved_ocr(self):
        approved = ocr_revision(self.before)
        with patch("indexary.ocr_pdf.enrich_pdf_ocr", side_effect=self.addition):
            record = self.library.enrich_pdf_ocr(self.doc_id, self.provider, expected_revision=approved)
        self.assertEqual(record["metadata"]["ocr_completed_pages"], [2,3])
        self.assertNotEqual(ocr_revision(record), approved)

    def test_changed_source_with_restored_metadata_refuses_ocr(self):
        old_stat = self.source.stat()
        self.source.write_bytes(b"X" * len(self.original_bytes))
        os.utime(self.source, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        with patch("indexary.ocr_pdf.enrich_pdf_ocr") as helper:
            with self.assertRaisesRegex(ValueError,"Source changed"):
                self.library.enrich_pdf_ocr(self.doc_id, self.provider)
        helper.assert_not_called()
        self.assertTrue(self.library.get_document(self.doc_id)["stale"])
        self.assertFalse(self.library.search("native"))
        self.assertEqual(self.source.read_bytes(), b"X" * len(self.original_bytes))

if __name__ == "__main__":
    unittest.main()
