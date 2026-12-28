"""Proof for bounded mapped-region contextual preview; synthetic documents only."""
from contextlib import closing
import ctypes
import copy
import hashlib
import importlib.util
import math
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from indexary import pdf_geometry as geo
from indexary.page_overlay import (DisplayRegion, expected_corners, snapshot_maps, project_regions,
                                  filter_regions, hit_test)
from indexary.visual_preview import render_pdf_page, png_dimensions, PreviewError

DIGEST="a"*64


def receipt(rotation=0):
    return {"provider":geo.PROVIDER,"provider_version":geo.PROVIDER_VERSION,"pdfium_version":geo.PDFIUM_VERSION,
            "coordinates":geo.COORDINATES,"page":1,"source_sha256":DIGEST,"page_bbox":[10,20,110,220],
            "rotation":rotation,"native_chars":12,"regions_reported":3,"status":"ok","reason":None,
            "regions":[{"index":0,"bbox":[0,10,60,120],"text":"Alpha [literal]"},
                       {"index":1,"bbox":[20,40,40,60],"text":"ALPHA small"},
                       {"index":2,"bbox":[120,30,160,80],"text":"Outside"}]}


def mapping(value,size):
    return {"page":value["page"],"sha256":value["source_sha256"],"provider_version":geo.PROVIDER_VERSION,
            "pdfium_version":geo.PDFIUM_VERSION,"coordinates":geo.COORDINATES,"bbox":value["page_bbox"],
            "rotation":value["rotation"],"size":list(size),"corners":expected_corners(value["rotation"],*size)}


class PureOverlay(unittest.TestCase):
    def test_all_rotation_projection_clip_filter_and_overlap(self):
        cases = {0: ((0,100,50,200),(10,160,30,180)),
                 90: ((0,0,100,50),(20,10,40,30)),
                 180: ((50,0,100,100),(70,20,90,40)),
                 270: ((100,50,200,100),(160,70,180,90))}
        for rot,(first,second) in cases.items():
            with self.subTest(rot=rot):
                value=receipt(rot);size=(100,200) if rot in (0,180) else (200,100)
                regions=project_regions(value,mapping(value,size),1,DIGEST,size)
                self.assertEqual([r.index for r in regions],[0,1])
                self.assertEqual(regions[0].box,first)
                self.assertEqual(regions[1].box,second)
                self.assertEqual(len(filter_regions(regions,"aLpHa")),2)
                self.assertEqual([r.index for r in filter_regions(regions,"[literal]")],[0])
                self.assertEqual(filter_regions(regions,"alpha|"),())
                self.assertEqual(hit_test(regions,(second[0]+second[2])/2,(second[1]+second[3])/2).index,1)
        with self.assertRaises(ValueError):filter_regions(regions,"x"*2001)

    def test_wrong_provenance_unknown_mapping_and_partial_refused(self):
        value=receipt();size=(100,200);valid=mapping(value,size)
        for change in (
            {"sha256":"b"*64},{"page":2},{"provider_version":"different"},{"rotation":180},
            {"bbox":[10,20,110,221]},{"size":[100,201]},
            {"corners":[[0,200],[100,200],[100,1],[0,0]]},{"corners":[[False,200],[100,200],[100,0],[0,0]]}
        ):
            invalid=copy.deepcopy(valid);invalid.update(change)
            with self.subTest(change=change),self.assertRaises(geo.GeometryError):
                project_regions(value,invalid,1,DIGEST,size)
        with self.assertRaises(geo.GeometryError):project_regions(value,None,1,DIGEST,size)
        partial=receipt();partial.update(status="partial",reason="text_limit",regions_reported=4)
        with self.assertRaises(geo.GeometryError):project_regions(partial,valid,1,DIGEST,size)
        self.assertEqual(snapshot_maps([value,value],DIGEST),{})
        self.assertEqual(snapshot_maps([value],"b"*64),{})
        stored=snapshot_maps([value],DIGEST)
        value["regions"][0]["text"]="changed after capture"
        self.assertEqual(stored[1]["regions"][0]["text"],"Alpha [literal]")

def write_rotated_fixture(path):
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject,NameObject,DecodedStreamObject,RectangleObject
    writer=PdfWriter()
    font=writer._add_object(DictionaryObject({NameObject("/Type"):NameObject("/Font"),
        NameObject("/Subtype"):NameObject("/Type1"),NameObject("/BaseFont"):NameObject("/Helvetica")}))
    for rotation in (0,90,180,270):
        page=writer.add_blank_page(width=610,height=800)
        page.mediabox=RectangleObject([10,20,610,800])
        page.cropbox=RectangleObject([20,40,500,750])
        page.rotate(rotation)
        page[NameObject("/Resources")]=DictionaryObject({NameObject("/Font"):DictionaryObject({NameObject("/F1"):font})})
        data=DecodedStreamObject()
        data.set_data(b"0 0 0 rg BT /F1 18 Tf 70 620 Td (ALPHA FIRST) Tj ET "
                      b"BT /F1 18 Tf 300 140 Td (BETA SECOND) Tj ET")
        page[NameObject("/Contents")]=writer._add_object(data)
    writer.write(path)

def dark_pixels(png):
    """Renderer emits bounded filter-0 RGB PNG. Independent raw pixel oracle."""
    w,h=png_dimensions(png)
    offset=8; compressed=[]
    while offset<len(png):
        length=struct.unpack_from(">I",png,offset)[0];tag=png[offset+4:offset+8]
        if tag==b"IDAT":compressed.append(png[offset+8:offset+8+length])
        offset+=12+length
    pixels=zlib.decompress(b"".join(compressed));stride=1+w*3
    assert len(pixels)==stride*h
    result=[]
    for y in range(h):
        row=pixels[y*stride:(y+1)*stride]
        assert row[0]==0
        for x in range(w):
            pos=1+x*3
            if max(row[pos:pos+3])<110:
                result.append((x,y))
    return result


@unittest.skipUnless(os.name=="nt" and importlib.util.find_spec("pypdfium2"),"Pinned Windows PDFium required")
class ActualOverlay(unittest.TestCase):
    def test_context_local_guard_refuses_before_legacy_stat_or_spawn(self):
        with patch("indexary.ocr._local_stat",side_effect=OSError("synthetic fixed alias")), \
             patch("indexary.visual_preview.safe_open_target") as legacy, \
             patch("indexary.visual_preview.subprocess.Popen") as spawn:
            for options in ({"include_mapping":True},{"strict_local":True}):
                with self.assertRaises(PreviewError):
                    render_pdf_page(Path("Z:/synthetic.pdf"),DIGEST,1,workspace=Path("Z:/synthetic"),**options)
            legacy.assert_not_called()
            spawn.assert_not_called()

    def test_worker_render_and_map_same_page_corner_and_pixel_oracle(self):
        import pypdfium2 as pdfium
        import pypdfium2.raw as raw
        self.assertEqual(str(pdfium.PYPDFIUM_INFO),geo.PROVIDER_VERSION)
        self.assertEqual(str(pdfium.PDFIUM_INFO),geo.PDFIUM_VERSION)
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp);pdf=folder/"synthetic-crop-rotations.pdf"
            write_rotated_fixture(pdf)
            original=pdf.read_bytes();digest=hashlib.sha256(original).hexdigest()
            with pdfium.PdfDocument(original) as doc:
                for number in range(1,5):
                    saved=geo.map_pdf_page(pdf,digest,number,workspace=folder)
                    self.assertEqual(saved["status"],"ok")
                    self.assertEqual(len(saved["regions"]),2)
                    with closing(doc[number-1]) as native_page:
                        for edge in (256,1000):
                            png,metadata=render_pdf_page(pdf,digest,number,workspace=folder,max_edge=edge,include_mapping=True)
                            size=png_dimensions(png)
                            if number==1 and edge==256:
                                ordinary=render_pdf_page(pdf,digest,number,workspace=folder,max_edge=edge,strict_local=True)
                                self.assertEqual(ordinary,png)
                            regions=project_regions(saved,metadata,number,digest,size)
                            self.assertEqual(len(regions),2)
                            for region in regions:
                                src=saved["regions"][region.index]["bbox"]
                                independently=[]
                                for x in (src[0],src[2]):
                                    for y in (src[1],src[3]):
                                        px,py=ctypes.c_int(),ctypes.c_int()
                                        self.assertTrue(raw.FPDF_PageToDevice(native_page,0,0,*size,0,x,y,ctypes.byref(px),ctypes.byref(py)))
                                        independently.append((px.value,py.value))
                                oracle=(min(v[0] for v in independently),min(v[1] for v in independently),
                                        max(v[0] for v in independently),max(v[1] for v in independently))
                                for actual,expected in zip(region.box,oracle):
                                    self.assertLessEqual(abs(actual-expected),1.1)
                            dark=dark_pixels(png)
                            self.assertGreater(len(dark),10)
                            # Dark fixture pixels independently land inside one
                            # projected native rectangle with anti-alias margin.
                            self.assertTrue(all(any(r.box[0]-3<=x<=r.box[2]+3 and r.box[1]-3<=y<=r.box[3]+3 for r in regions) for x,y in dark))
                            for region in regions:
                                self.assertTrue(any(region.box[0]-1<=x<=region.box[2]+1 and region.box[1]-1<=y<=region.box[3]+1 for x,y in dark))
                            self.assertEqual(len(filter_regions(regions,"alpha")),1)
                            self.assertEqual(len(filter_regions(regions,"beta")),1)
            self.assertEqual(pdf.read_bytes(),original)
            self.assertEqual(list(folder.iterdir()),[pdf])
            # Same-length file substitution still cannot display stale map.
            changed=original.replace(b"ALPHA FIRST",b"GAMMA FIRST")
            self.assertNotEqual(changed,original)
            pdf.write_bytes(changed)
            with self.assertRaises(PreviewError):render_pdf_page(pdf,digest,1,workspace=folder,include_mapping=True)

if __name__=="__main__":unittest.main()
