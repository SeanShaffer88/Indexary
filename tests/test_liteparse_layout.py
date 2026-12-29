"""Synthetic layout adapter tests; actual portable worker requires an explicit pin path."""
import copy
import hashlib
import json
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from indexary import liteparse_layout as lp

SHA = "a" * 64


def sample():
    return {"total_pages":2,"pages":[
        {"page":1,"width":600,"height":780,"text":"ALPHA","text_items":[{"text":"ALPHA","x":10,"y":20,"width":30,"height":10,"font_name":"Helvetica"}],
         "blocks":[{"kind":"table","bbox":{"x":0,"y":0,"width":100,"height":80},"text_item_indices":[0],"rows":[[{"text":"ALPHA","bbox":{"x":0,"y":0,"width":100,"height":80},"text_item_indices":[0]}]]}]},
        {"page":2,"width":780,"height":600,"text":"","text_items":[],"blocks":[]}]}


class SchemaTests(unittest.TestCase):
    def parse(self, obj): return lp._parse(json.dumps(obj).encode(),((600,780),(780,600)),SHA)
    def test_typed_exact_projected_geometry(self):
        s=sample();s["private_path"]="not retained";s["pages"][0]["text_items"][0]["uri"]="not retained"
        v=self.parse(s)
        self.assertEqual(v["coordinates"],lp.COORDINATES)
        self.assertEqual(v["source_sha256"],SHA)
        self.assertEqual(v["pages"][0]["items"],[{"text":"ALPHA","bbox":[10,20,40,30]}])
        self.assertEqual(v["pages"][0]["tables"][0]["rows"][0][0]["item_indices"],[0])
        self.assertEqual(v["pages"][1]["status"],"no_native_text")
        self.assertNotIn("not retained",repr(v))
    def test_partial_duplicate_out_of_range_bad_dimensions(self):
        for change in (lambda s:s["pages"].pop(), lambda s:s["pages"].clear(),lambda s:s["pages"][1].update(page=1),
                       lambda s:s["pages"][0].update(page=99),lambda s:s.update(total_pages=1),
                       lambda s:s["pages"][0].update(width=780),lambda s:s["pages"][0].update(page=True)):
            with self.subTest(change=change):
                s=sample();change(s)
                with self.assertRaises(lp.LiteParseError):self.parse(s)
    def test_bad_boxes_and_text(self):
        for change in (dict(x=-1),dict(y=float("nan")),dict(height=0),dict(width=700),dict(x=True),dict(font_name="OCR"),dict(text="\0")):
            s=sample();s["pages"][0]["text_items"][0].update(change)
            with self.assertRaises(lp.LiteParseError):self.parse(s)
    def test_bad_table_indices(self):
        for refs in ([1],[0,0],[True],[]):
            s=sample();s["pages"][0]["blocks"][0]["rows"][0][0]["text_item_indices"]=refs
            with self.assertRaises(lp.LiteParseError):self.parse(s)
    def test_table_item_bbox_and_text_must_match_cell(self):
        s=sample();s["pages"][0]["text_items"][0]["x"]=200
        with self.assertRaisesRegex(lp.LiteParseError,"does not intersect"):self.parse(s)
        s=sample();s["pages"][0]["blocks"][0]["rows"][0][0]["text"]="different"
        with self.assertRaisesRegex(lp.LiteParseError,"text does not match"):self.parse(s)
        s=sample();s["pages"][0]["text_items"][0].update(x=99.75,width=.25)
        self.assertEqual(self.parse(s)["status"],"ok")
        s["pages"][0]["text_items"][0]["x"]=100.1
        with self.assertRaisesRegex(lp.LiteParseError,"does not intersect"):self.parse(s)
    def test_table_overlapping_cells_and_rows(self):
        for rows_only in (False,True):
            s=sample();table=s["pages"][0]["blocks"][0]
            other={"text":"","bbox":{"x":50 if not rows_only else 0,
                   "y":40 if rows_only else 0,"width":50 if not rows_only else 100,
                   "height":40 if rows_only else 80},"text_item_indices":[]}
            if rows_only:table["rows"].append([other])
            else:table["rows"][0].append(other)
            with self.assertRaisesRegex(lp.LiteParseError,"Overlapping or unordered"):self.parse(s)
    def test_table_empty_cell_and_boundary_rounding(self):
        s=sample();table=s["pages"][0]["blocks"][0]
        table["rows"][0][0]["bbox"]["width"]=50.2
        table["rows"][0].append({"text":"","bbox":{"x":50,"y":0,"width":50,"height":80},"text_item_indices":[]})
        self.assertEqual(self.parse(s)["pages"][0]["tables"][0]["rows"][0][1]["text"],"")

    def test_duplicate_json_and_caps(self):
        with self.assertRaises(lp.LiteParseError): lp._parse(b'{"total_pages":2,"total_pages":2}',((600,780),(780,600)),SHA)
        with patch.object(lp,"MAX_OUTPUT",10):
            with self.assertRaises(lp.LiteParseError):self.parse(sample())
        with patch.object(lp,"MAX_ENTRIES",1):
            with self.assertRaises(lp.LiteParseError):self.parse(sample())
    def test_experimental_result_cannot_be_used_as_native_page_map(self):
        from indexary import pdf_geometry as geo
        from indexary.page_overlay import snapshot_maps, project_regions, expected_corners

        result = self.parse(sample())
        self.assertEqual(result["status"], "ok")
        self.assertNotEqual(result["coordinates"], geo.COORDINATES)
        self.assertEqual(snapshot_maps([result], SHA), {})
        with self.assertRaises(geo.GeometryError):
            geo.validate_geometry(result, 1, SHA)

        # A receipt with native map keys, an exact source digest and a
        # plausible renderer mapping still needs matching provider identity.
        # LiteParse viewport points are not native canvas coordinates.
        native = {"provider": geo.PROVIDER, "provider_version": geo.PROVIDER_VERSION,
                  "pdfium_version": geo.PDFIUM_VERSION, "coordinates": geo.COORDINATES,
                  "page": 1, "source_sha256": SHA, "page_bbox": [0, 0, 600, 780],
                  "rotation": 0, "native_chars": 5, "regions_reported": 1,
                  "status": "ok", "reason": None,
                  "regions": [{"index": 0, "bbox": [10, 20, 40, 30], "text": "ALPHA"}]}
        mapping = {"page": 1, "sha256": SHA, "provider_version": geo.PROVIDER_VERSION,
                   "pdfium_version": geo.PDFIUM_VERSION, "coordinates": geo.COORDINATES,
                   "bbox": native["page_bbox"], "rotation": 0, "size": [600, 780],
                   "corners": expected_corners(0, 600, 780)}
        self.assertEqual(len(project_regions(native, mapping, 1, SHA, (600, 780))), 1)
        for foreign in (dict(native, provider=result["provider"]),
                        dict(native, coordinates=result["coordinates"])):
            self.assertEqual(snapshot_maps([foreign], SHA), {})
            with self.assertRaises(geo.GeometryError):
                project_regions(foreign, mapping, 1, SHA, (600, 780))

    def test_all_blank_is_not_success(self):
        s=sample();s["pages"][0].update(text="",text_items=[],blocks=[])
        self.assertEqual(self.parse(s)["status"],"no_native_text")


EXE=os.environ.get("INDEXARY_LITEPARSE_TEST_EXE")
FIXTURES=os.environ.get("INDEXARY_LITEPARSE_TEST_FIXTURES")
SCRATCH=os.environ.get("INDEXARY_LITEPARSE_TEST_SCRATCH")


@unittest.skipUnless(os.name=="nt" and EXE and FIXTURES and SCRATCH,"Explicit pinned local runtime and synthetic fixtures required")
class ActualPortableTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=SCRATCH);self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.source=self.root/"fixture.pdf"
        self.source.write_bytes((Path(FIXTURES)/"native geometry.pdf").read_bytes())
        self.sha=hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.assertEqual(self.sha,"1bf577df0a05fab48de91b6a915f8540f8a6acb34e071561d2297451425d5a4e")
        self.sizes=((600,780),(710,480),(600,780))
    def extract(self, exe=None):return lp.extract(self.source,Path(exe or EXE),self.root,self.sha,self.sizes,lambda:None)
    def test_actual_geometry_simple_table_and_blank(self):
        got=self.extract()
        self.assertEqual(got["page_count"],3)
        self.assertEqual([[c["text"] for c in row] for row in got["pages"][0]["tables"][0]["rows"]],[["ALPHA","BETA"],["GAMMA","DELTA"]])
        self.assertEqual(got["pages"][1]["text"],"ROTATED REGION")
        self.assertEqual(got["pages"][2]["status"],"no_native_text")
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(),self.sha)
    def test_bad_source_and_executable_refused_before_launch(self):
        fake=self.root/"lit.exe";fake.write_bytes(b"synthetic wrong executable")
        with patch.object(lp,"_capture") as cap:
            with self.assertRaises(lp.LiteParseError):self.extract(fake)
            self.source.write_bytes(b"changed input")
            with self.assertRaises(lp.LiteParseError):self.extract()
            cap.assert_not_called()
    def test_source_change_after_capture_rejected(self):
        real=lp._capture
        def changed(*args):
            raw=real(*args)
            self.source.write_bytes(b"changed synthetic input after extraction")
            return raw
        with patch.object(lp,"_capture",side_effect=changed):
            with self.assertRaises(lp.LiteParseError):self.extract()
    def test_changed_staged_runtime_rejected_after_capture(self):
        real=lp._capture
        for leaf in ("lit.exe","pdfium.dll"):
            def changed(*args):
                raw=real(*args)
                (Path(args[1])/leaf).write_bytes(b"synthetic stage tampering")
                return raw
            with self.subTest(leaf=leaf),patch.object(lp,"_capture",side_effect=changed):
                with self.assertRaises(lp.LiteParseError):self.extract()
        self.assertEqual(hashlib.sha256(Path(EXE).read_bytes()).hexdigest(),lp.EXE_SHA256)
        self.assertEqual(hashlib.sha256(Path(EXE).with_name("pdfium.dll").read_bytes()).hexdigest(),lp.DLL_SHA256)

    def test_actual_blank_scan_not_ocr(self):
        self.source.write_bytes((Path(FIXTURES)/"synthetic scan.pdf").read_bytes())
        self.sha=hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.assertEqual(self.sha,"b0db32e1656771df603bdb39f157c406ce58004f4206114c54a16f62dc4059cb")
        self.sizes=((700,410),)
        got=self.extract()
        self.assertEqual(got["status"],"no_native_text")
        self.assertEqual(got["pages"][0]["items"],[])
    def test_actual_capture_output_and_deadline(self):
        env={"SystemRoot":os.environ["SystemRoot"]}
        with patch.object(lp,"MAX_OUTPUT",512):
            with self.assertRaises(lp.LiteParseError):
                lp._capture([sys.executable,"-I","-B","-c","print('x'*10000)"],self.root,env,lambda:None)
        with patch.object(lp,"TIMEOUT",.15):
            with self.assertRaises(lp.LiteParseError):
                lp._capture([sys.executable,"-I","-B","-c","import time;time.sleep(20)"],self.root,env,lambda:None)

    def test_wrong_expected_page_inventory_refused(self):
        self.sizes=self.sizes[:1]
        with self.assertRaises(lp.LiteParseError):self.extract()


if __name__=="__main__":unittest.main()
