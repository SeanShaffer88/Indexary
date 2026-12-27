"""Synthetic PDF/preview regression tests. No desktop or user files needed."""
import hashlib
import importlib.util
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zlib

from indexary.visual_preview import (PreviewCancelled, PreviewError, png_dimensions,
                                     preview_page, render_pdf_page, search_summary)


def make_pdf(path):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, NameObject
    writer = PdfWriter()
    for shade in ('1 0 0', '0 0 1'):
        page = writer.add_blank_page(width=300, height=200)
        stream = DecodedStreamObject()
        stream.set_data(f'{shade} rg 0 0 300 200 re f'.encode('ascii'))
        page[NameObject('/Contents')] = writer._add_object(stream)
    writer.write(path)


def center_pixel(png):
    width, height = png_dimensions(png)
    cursor = 8
    idat = bytearray()
    while cursor < len(png):
        length = struct.unpack('>I', png[cursor:cursor+4])[0]
        tag = png[cursor+4:cursor+8]
        if tag == b'IDAT':
            idat.extend(png[cursor+8:cursor+8+length])
        cursor += length + 12
    raw = zlib.decompress(idat)
    offset = (width*3+1)*(height//2)+1+(width//2)*3
    return tuple(raw[offset:offset+3])


class PreviewLogicTests(unittest.TestCase):
    def test_page_selection(self):
        doc = {"format":"pdf", "source":{"path":"test.pdf", "sha256":"a"*64}, "metadata":{"page_count":3}}
        self.assertEqual(preview_page(doc, {"page":2}), 2)
        self.assertEqual(preview_page(doc, None), 1)
        for loc in ({"page":0}, {"page":4}, {"page":True}, {"page":"2"}, {"line":2}):
            self.assertIsNone(preview_page(doc, loc))
        self.assertIsNone(preview_page({**doc,"stale":True}, {"page":2}))
        self.assertIsNone(preview_page({**doc,"format":"docx"}, {"page":2}))
        self.assertIsNone(preview_page({**doc,"source":{"path":"fake"}}, {"page":2}))

    def test_incomplete_search_is_not_zero_match_claim(self):
        for total in (0, 12):
            heading, status = search_summary(total, False)
            self.assertIn('partial', heading)
            self.assertIn('incomplete', status.lower())
            self.assertNotIn('No matching text', status)
        self.assertIn('No matching text', search_summary(0, True)[1])
        self.assertIn('limit 200', search_summary(200, True)[1])

    def test_cancel_before_file_access(self):
        with self.assertRaises(PreviewCancelled):
            render_pdf_page(Path('not-existent.pdf'), 'a'*64, 1, workspace=Path('.'), cancel=lambda:True)

    def test_malformed_png_dimensions(self):
        with self.assertRaises(PreviewError):
            png_dimensions(b'not an image')


@unittest.skipUnless(importlib.util.find_spec('pypdfium2') and importlib.util.find_spec('pypdf'), 'Optional PDF renderer and extractor not installed')
class RenderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).absolute()
        self.pdf = self.base/'two colored pages.pdf'
        make_pdf(self.pdf)
        self.original = self.pdf.read_bytes()
        self.digest = hashlib.sha256(self.original).hexdigest()

    def render(self, page=1, **kwargs):
        return render_pdf_page(self.pdf, self.digest, page, workspace=self.base, **kwargs)

    def test_exact_page_colors_and_capped_output(self):
        self.assertEqual(center_pixel(self.render(1, max_edge=128)), (255,0,0))
        self.assertEqual(center_pixel(self.render(2, max_edge=1000)), (0,0,255))
        width,height = png_dimensions(self.render(2, max_edge=2400))
        self.assertLessEqual(max(width,height),2400)
        self.assertEqual(self.pdf.read_bytes(), self.original)
        self.assertEqual(list(self.base.iterdir()), [self.pdf])

    def test_stale_hash_rejected(self):
        self.pdf.write_bytes(self.original+b'\n% altered')
        with self.assertRaisesRegex(PreviewError, 'changed since indexing'):
            self.render()

    def test_invalid_page_rejected(self):
        with self.assertRaisesRegex(PreviewError, 'outside'):
            self.render(3)

    def test_cancel_and_timeout_running_child(self):
        fake_cmd=([sys.executable,'-c','import time; time.sleep(15)'], self.base)
        with patch('indexary.visual_preview._worker_command',return_value=fake_cmd):
            with self.assertRaisesRegex(PreviewError, 'timed out'):
                self.render(timeout=.15)
            cancel=threading.Event()
            timer=threading.Timer(.2,cancel.set); timer.start()
            try:
                with self.assertRaises(PreviewCancelled):
                    self.render(cancel=cancel.is_set)
            finally:
                timer.cancel(); timer.join()
        self.assertEqual(list(self.base.iterdir()), [self.pdf])

    def test_non_pdf_refusal(self):
        txt=self.base/'source.txt'; txt.write_text('synthetic')
        with self.assertRaisesRegex(PreviewError, 'PDF only'):
            render_pdf_page(txt,hashlib.sha256(txt.read_bytes()).hexdigest(),1,workspace=self.base)


if __name__ == '__main__':
    unittest.main()
