"""Synthetic PDFium geometry, metadata-only persistence, and refusal tests."""
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from indexary import pdf_geometry as geo
from indexary.library import Library, ocr_revision

DIGEST = "a" * 64


def write_fixture(path: Path, *, encrypted=False):
    # Distinct visual regions, draw order deliberately interleaved columns.
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject, RectangleObject
    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({NameObject("/Type"):NameObject("/Font"),
        NameObject("/Subtype"):NameObject("/Type1"),NameObject("/BaseFont"):NameObject("/Helvetica")}))
    first = (b"BT /F1 12 Tf 50 700 Td (LEFT TOP) Tj ET BT /F1 12 Tf 350 700 Td (RIGHT TOP) Tj ET "
             b"BT /F1 12 Tf 50 670 Td (LEFT BOTTOM) Tj ET BT /F1 12 Tf 350 670 Td (RIGHT BOTTOM) Tj ET "
             b"0.7 w 45 550 500 80 re S 295 550 m 295 630 l S 45 590 m 545 590 l S "
             b"BT /F1 12 Tf 60 608 Td (ALPHA) Tj ET BT /F1 12 Tf 320 608 Td (BETA) Tj ET "
             b"BT /F1 12 Tf 60 567 Td (GAMMA) Tj ET BT /F1 12 Tf 320 567 Td (DELTA) Tj ET")
    second = b"BT /F1 14 Tf 100 400 Td (ROTATED REGION) Tj ET"
    for n, content in enumerate((first, second, b"")):
        page = writer.add_blank_page(width=610,height=800)
        page.mediabox = RectangleObject([10,20,610,800])
        if n == 1:
            page.cropbox = RectangleObject([20,40,500,750])
            page.rotate(90)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"):DictionaryObject({NameObject("/F1"):font})})
        stream = DecodedStreamObject();stream.set_data(content)
        page[NameObject("/Contents")]=writer._add_object(stream)
    if encrypted:
        writer.encrypt("synthetic fixture password", algorithm="RC4-128")
    writer.write(path)


def receipt(page=1,digest=DIGEST):
    return {"provider":geo.PROVIDER,"provider_version":geo.PROVIDER_VERSION,"pdfium_version":geo.PDFIUM_VERSION,
            "coordinates":geo.COORDINATES,"page":page,"source_sha256":digest,"page_bbox":[0,0,500,700],
            "rotation":0,"native_chars":5,"regions_reported":1,"status":"ok","reason":None,
            "regions":[{"index":0,"bbox":[10,20,30,40],"text":"BLOCK"}]}


class GeometrySchema(unittest.TestCase):
    def test_valid_and_malformed_regions(self):
        value=receipt()
        self.assertEqual(geo.validate_geometry(value,1,DIGEST),value)
        for mutation in (lambda v:v.update(source_sha256="b"*64), lambda v:v.update(page=True),
                         lambda v:v.update(rotation=45),lambda v:v.update(native_chars=0),
                         lambda v:v.update(regions_reported=2),lambda v:v["regions"][0].update(index=True),
                         lambda v:v["regions"][0].update(bbox=[0,1,float("nan"),3]),
                         lambda v:v["regions"][0].update(bbox=[3,0,1,5]),
                         lambda v:v["regions"][0].update(text="x\0y"),
                         lambda v:v["regions"][0].update(text="x"*(geo.MAX_REGION_TEXT+1)),
                         lambda v:v["regions"][0].update(text="🦄"*(geo.MAX_REGION_TEXT//2+1)),
                         lambda v:v["regions"][0].update(text="\ud800")):
            bad=copy.deepcopy(value);mutation(bad)
            with self.subTest(bad=str(bad)[:100]),self.assertRaises(geo.GeometryError):
                geo.validate_geometry(bad,1,DIGEST)
        capped=receipt();capped.update(status="partial",reason="character_limit",native_chars=geo.MAX_NATIVE_CHARS+1,regions_reported=None,regions=[])
        self.assertEqual(geo.validate_geometry(capped,1,DIGEST),capped)
        blank=receipt();blank.update(status="no_text",reason="no_native_text",native_chars=0,regions_reported=0,regions=[])
        self.assertEqual(geo.validate_geometry(blank,1,DIGEST),blank)


@unittest.skipUnless(os.name=="nt" and importlib.util.find_spec("pypdfium2"),
                     "Actual Windows pinned PDFium geometry required")
class NativeGeometry(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.pdf=self.root/"synthetic.pdf"
        write_fixture(self.pdf)
        self.original=self.pdf.read_bytes();self.digest=hashlib.sha256(self.original).hexdigest()
        self.library=Library(self.root/"library");self.addCleanup(self.library.close)
        self.assertEqual(self.library.scan([self.pdf])["indexed"],1)
        self.did=self.library.list_documents()[0]["id"]
        self.before=self.library.get_document(self.did)

    def geometry(self,page,record=None):
        return self.library.map_pdf_geometry(self.did,page,expected_revision=ocr_revision(record or self.library.get_document(self.did)))

    def fts(self):
        return list(map(tuple,self.library.conn.execute("SELECT rowid,doc_id,label,text,locator FROM sections_fts ORDER BY rowid")))

    def test_actual_two_columns_table_crop_rotation_blank_persistence(self):
        fts=self.fts();hits=self.library.search("ALPHA")
        one=self.geometry(1)
        layout=one["metadata"][geo.MAP_KEY][0]
        self.assertEqual(layout["status"],"ok")
        self.assertEqual(layout["page_bbox"],[10,20,610,800])
        self.assertEqual(layout["rotation"],0)
        self.assertEqual(layout["regions_reported"],8)
        regions={r["text"].strip():r["bbox"] for r in layout["regions"]}
        self.assertEqual(set(regions),{"LEFT TOP","RIGHT TOP","LEFT BOTTOM","RIGHT BOTTOM","ALPHA","BETA","GAMMA","DELTA"})
        # Independent positions, not a promise of provider ordering.
        for name,x,y in (("LEFT TOP",50,700),("RIGHT TOP",350,700),("LEFT BOTTOM",50,670),
                         ("RIGHT BOTTOM",350,670),("ALPHA",60,608),("BETA",320,608),("GAMMA",60,567),("DELTA",320,567)):
            self.assertAlmostEqual(regions[name][0],x,delta=2)
            self.assertAlmostEqual(regions[name][1],y,delta=2)
        self.assertEqual(layout["source_sha256"],self.digest)
        with patch("indexary.pdf_geometry.map_pdf_page") as worker:
            self.assertEqual(self.geometry(1,one),one);worker.assert_not_called()
        two=self.geometry(2)
        rotated=two["metadata"][geo.MAP_KEY][1]
        self.assertEqual(rotated["page_bbox"],[20,40,500,750])
        self.assertEqual(rotated["rotation"],90)
        self.assertEqual(rotated["regions_reported"],1)
        self.assertEqual(rotated["regions"][0]["text"].strip(),"ROTATED REGION")
        self.assertAlmostEqual(rotated["regions"][0]["bbox"][0],100,delta=2)
        self.assertAlmostEqual(rotated["regions"][0]["bbox"][1],400,delta=2)
        three=self.geometry(3)
        blank=three["metadata"][geo.MAP_KEY][2]
        self.assertEqual((blank["status"],blank["reason"],blank["regions"]),("no_text","no_native_text",[]))
        self.assertEqual(three["sections"],self.before["sections"])
        self.assertEqual(three["warnings"],self.before["warnings"])
        self.assertEqual(three["status"],self.before["status"])
        self.assertEqual(self.fts(),fts);self.assertEqual(self.library.search("ALPHA"),hits)
        self.assertEqual(self.library.scan([self.pdf])["skipped"],1)
        with Library(self.library.workspace) as other:
            self.assertEqual(other.get_document(self.did),three)
        mirror=json.loads((self.library.records/f"document-{self.did}.json").read_text("utf-8"))
        self.assertEqual(mirror,three)
        self.library.export_json(self.did,self.root/"default.json")
        default=json.loads((self.root/"default.json").read_text("utf-8"))
        self.assertEqual(default["metadata"],{});self.assertNotIn("path",default["source"])
        self.library.export_json(self.did,self.root/"geometry.json",include_geometry=True)
        exported=json.loads((self.root/"geometry.json").read_text("utf-8"))
        self.assertNotIn("path",exported["source"])
        self.assertEqual(exported["metadata"],{geo.MAP_KEY:three["metadata"][geo.MAP_KEY]})
        self.assertEqual(self.pdf.read_bytes(),self.original)
        self.assertFalse(any(p.suffix.lower() in (".png",".jpg") for p in self.library.workspace.rglob("*")))

    def test_native_limits_and_document_map_cap_preserve_prior(self):
        from indexary import geometry_worker as gw
        # Real provider, reduced synthetic budgets so no giant fixture is needed.
        with patch.object(gw,"MAX_NATIVE_CHARS",10),patch.object(geo,"MAX_NATIVE_CHARS",10):
            capped=gw.geometry(self.pdf,self.digest,1)
            self.assertEqual((capped["status"],capped["reason"],capped["regions"]),("partial","character_limit",[]))
            self.assertIsNone(capped["regions_reported"])
        with patch.object(gw,"MAX_REGIONS",2),patch.object(geo,"MAX_REGIONS",2):
            capped=gw.geometry(self.pdf,self.digest,1)
            self.assertEqual((capped["status"],capped["reason"],len(capped["regions"]),capped["regions_reported"]),
                             ("partial","region_limit",2,8))
        with patch.object(gw,"MAX_REGION_TEXT",10),patch.object(geo,"MAX_REGION_TEXT",10):
            capped=gw.geometry(self.pdf,self.digest,1)
            self.assertEqual((capped["status"],capped["reason"]),("partial","text_limit"))
            self.assertLess(len(capped["regions"]),8)
        self.assertEqual(geo.MAX_MAP_PAGES,16)
        before=self.geometry(1)
        with patch.object(geo,"MAX_MAP_PAGES",1),patch("indexary.pdf_geometry.map_pdf_page") as worker:
            with self.assertRaisesRegex(ValueError,"limit reached"):
                self.geometry(2,before)
            self.assertEqual(self.geometry(1,before),before);worker.assert_not_called()
        self.assertEqual(self.library.get_document(self.did),before)

    def test_mapped_drive_refuses_geometry_before_worker(self):
        from indexary.library import _digest
        with patch("indexary.ocr._drive_is_local",return_value=False),patch("indexary.library._digest",wraps=_digest) as digest,patch(
                "indexary.pdf_geometry.map_pdf_page") as worker:
            with self.assertRaisesRegex(ValueError,"Source changed"):
                self.geometry(1,self.before)
            digest.assert_not_called();worker.assert_not_called()
        self.assertTrue(self.library.get_document(self.did)["stale"])

    def test_concurrent_changed_byte_rescan_and_cancel_preserve_newer_source(self):
        from indexary.library import Cancelled
        ran=False
        def fake(*args,**kwargs):
            nonlocal ran
            ran=True
            return receipt(1,self.digest)
        with patch("indexary.pdf_geometry.map_pdf_page",side_effect=fake):
            with self.assertRaises(Cancelled):
                self.library.map_pdf_geometry(self.did,1,expected_revision=ocr_revision(self.before),cancel=lambda:ran)
        self.assertEqual(self.library.get_document(self.did),self.before)
        replacement=self.original.replace(b"ALPHA",b"OMEGA",1)
        digest=hashlib.sha256(replacement).hexdigest()
        def competing(*args,**kwargs):
            self.pdf.write_bytes(replacement)
            with Library(self.library.workspace,reconcile=False) as other:
                self.assertEqual(other.scan([self.pdf])["indexed"],1)
                self.assertEqual(other.get_document(self.did)["source"]["sha256"],digest)
            return receipt(1,self.digest)
        with patch("indexary.pdf_geometry.map_pdf_page",side_effect=competing):
            with self.assertRaisesRegex(ValueError,"Source changed"):
                self.geometry(1,self.before)
        current=self.library.get_document(self.did)
        self.assertFalse(current["stale"]);self.assertNotIn(geo.MAP_KEY,current["metadata"])
        self.assertEqual(current["source"]["sha256"],digest)
        self.assertTrue(self.library.search("OMEGA"));self.assertFalse(self.library.search("ALPHA"))

    def test_actual_encrypted_and_invalid_page_refusal(self):
        encrypted=self.root/"encrypted.pdf";write_fixture(encrypted,encrypted=True)
        digest=hashlib.sha256(encrypted.read_bytes()).hexdigest()
        with self.assertRaises(geo.GeometryError):
            geo.map_pdf_page(encrypted,digest,1,workspace=self.root)
        with self.assertRaises(geo.GeometryError):
            geo.map_pdf_page(self.pdf,self.digest,4,workspace=self.root)
        with self.assertRaises(geo.GeometryError):
            geo.map_pdf_page(self.pdf,"0"*64,1,workspace=self.root)
        self.assertEqual(self.pdf.read_bytes(),self.original)

    def test_source_mode_alias_refused_before_component_probe_or_spawn(self):
        from indexary import ocr
        real_drive=ocr._drive_is_local
        real_component=ocr._local_component_stat
        def drive(root):
            return False if root.casefold()=="z:\\".casefold() else real_drive(root)
        for scope,field,value in ((geo,"__file__",r"Z:\synthetic\indexary\pdf_geometry.py"),
                                   (sys,"executable",r"Z:\synthetic\python.exe")):
            with self.subTest(field=field),patch.object(scope,field,value),patch(
                    "indexary.ocr._drive_is_local",side_effect=drive),patch(
                    "indexary.ocr._local_component_stat",wraps=real_component) as component,patch(
                    "indexary.pdf_geometry.subprocess.Popen") as spawn,patch.object(Path,"resolve",side_effect=AssertionError("must not resolve")):
                with self.assertRaisesRegex(geo.GeometryError,"ordinary local"):
                    geo.map_pdf_page(self.pdf,self.digest,1,workspace=self.root)
                spawn.assert_not_called()
                self.assertTrue(all(call.args[0].drive.casefold()!="z:" for call in component.call_args_list))

    def test_cancel_timeout_and_direct_child_cleanup(self):
        actual=subprocess.Popen;children=[]
        def spawn(*args,**kwargs):
            child=actual([sys.executable,"-c","import time;time.sleep(10)"],**kwargs)
            children.append(child);return child
        with patch("indexary.pdf_geometry.subprocess.Popen",side_effect=spawn):
            with self.assertRaises(geo.GeometryError):
                geo.map_pdf_page(self.pdf,self.digest,1,workspace=self.root,timeout=.1)
            with self.assertRaises(geo.GeometryCancelled):
                geo.map_pdf_page(self.pdf,self.digest,1,workspace=self.root,
                                 cancel=lambda:len(children)>1)
        self.assertEqual(len(children),2)
        self.assertTrue(all(p.poll() is not None for p in children))
        self.assertEqual(self.library.get_document(self.did),self.before)

    def test_source_identity_and_cas_failure_keep_newer_record(self):
        rev=ocr_revision(self.before)
        with patch("indexary.pdf_geometry.map_pdf_page") as worker:
            with self.assertRaises(ValueError):
                self.library.map_pdf_geometry(self.did,1,expected_revision="f"*64)
            worker.assert_not_called()
        def other_refresh(*args,**kwargs):
            with Library(self.library.workspace,reconcile=False) as other:
                canonical=other.conn.execute("SELECT canonical_json FROM documents WHERE id=?",(self.did,)).fetchone()[0]
                self.assertEqual(other._save_layout_only(self.did,canonical,{"status":"newer"}),(True,True))
            return receipt(1,self.digest)
        with patch("indexary.pdf_geometry.map_pdf_page",side_effect=other_refresh):
            with self.assertRaisesRegex(ValueError,"Document index changed"):
                self.library.map_pdf_geometry(self.did,1,expected_revision=rev)
        current=self.library.get_document(self.did)
        self.assertEqual(current["metadata"]["pdf_layout"],{"status":"newer"})
        self.assertNotIn(geo.MAP_KEY,current["metadata"])
        self.assertTrue(self.library.search("ALPHA"))

    def test_same_size_mtime_change_refuses_repeat_and_stale_export(self):
        mapped=self.geometry(1)
        st=self.pdf.stat()
        changed=self.original.replace(b"ALPHA",b"OMEGA",1)
        self.assertNotEqual(changed,self.original);self.assertEqual(len(changed),len(self.original))
        self.pdf.write_bytes(changed);os.utime(self.pdf,ns=(st.st_atime_ns,st.st_mtime_ns))
        with patch("indexary.pdf_geometry.map_pdf_page") as worker:
            with self.assertRaisesRegex(ValueError,"Source changed"):
                self.library.export_json(self.did,self.root/"stale.json",include_geometry=True)
            worker.assert_not_called()
        self.assertFalse((self.root/"stale.json").exists())
        stale=self.library.get_document(self.did)
        self.assertTrue(stale["stale"]);self.assertNotIn(geo.MAP_KEY,stale["metadata"])
        self.assertFalse(self.library.search("ALPHA"))
        self.assertEqual(self.pdf.read_bytes(),changed)


if __name__=="__main__":
    unittest.main()
