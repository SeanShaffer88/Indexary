"""Synthetic PDF/preview regression tests. No desktop or user files needed."""
import hashlib
import importlib.util
from pathlib import Path
import os
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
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

    def test_unc_refused_without_child(self):
        with patch('indexary.visual_preview.subprocess.Popen') as spawn:
            with self.assertRaisesRegex(PreviewError, 'local regular file'):
                render_pdf_page(Path(r"\\not-a-real-server\shares\document.pdf"), 'a'*64, 1, workspace=Path('.'))
            spawn.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows remote-drive classification')
    def test_remote_drive_classification_refused_without_child(self):
        import ctypes
        with patch.object(ctypes.windll.kernel32, 'GetDriveTypeW', return_value=4), patch('indexary.visual_preview.subprocess.Popen') as spawn:
            with self.assertRaisesRegex(PreviewError, 'local regular file'):
                render_pdf_page(Path(r'Z:\synthetic.pdf'), 'a'*64, 1, workspace=Path('.'))
            spawn.assert_not_called()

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

    def test_reparse_source_refused_without_child(self):
        original_lstat = Path.lstat
        def fake_lstat(path, *args, **kwargs):
            if path == self.pdf:
                return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400)
            return original_lstat(path, *args, **kwargs)
        with patch.object(Path, 'lstat', fake_lstat), patch('indexary.visual_preview.subprocess.Popen') as spawn:
            with self.assertRaisesRegex(PreviewError, 'local regular file'):
                self.render()
            spawn.assert_not_called()

    def test_opened_identity_and_regular_file_mismatch_refused(self):
        from indexary.preview_worker import _snapshot
        expected = self.pdf.lstat()
        for mode, inode in ((stat.S_IFCHR, expected.st_ino), (stat.S_IFREG, expected.st_ino+1)):
            with patch('indexary.preview_worker.os.fstat', return_value=SimpleNamespace(st_mode=mode, st_dev=expected.st_dev,
                    st_ino=inode, st_size=expected.st_size, st_mtime_ns=expected.st_mtime_ns)):
                with self.assertRaisesRegex(PreviewError, 'changed or was replaced'):
                    _snapshot(self.pdf, self.digest)

    def test_malformed_and_encrypted_pdf_refused(self):
        bad=self.base/'bad.pdf'
        bad.write_bytes(b'%PDF-1.7\nnot a usable PDF\n%%EOF')
        from pypdf import PdfWriter
        locked=self.base/'locked.pdf'
        writer=PdfWriter(); writer.add_blank_page(300,200); writer.encrypt('synthetic-secret'); writer.write(locked)
        for p in (bad, locked):
            before=p.read_bytes()
            with self.assertRaisesRegex(PreviewError, 'could not be rendered'):
                render_pdf_page(p,hashlib.sha256(before).hexdigest(),1,workspace=self.base)
            self.assertEqual(p.read_bytes(),before)

    def test_cleanup_failure_preserves_cancellation_or_timeout(self):
        child=MagicMock()
        child.poll.return_value=None
        child.kill.side_effect=OSError('synthetic kill failure')
        with patch('indexary.visual_preview.subprocess.Popen',return_value=child):
            cancel=MagicMock(side_effect=[False,True])
            with self.assertRaisesRegex(PreviewCancelled, 'termination could not be confirmed'):
                self.render(cancel=cancel)
            child.kill.assert_called_once()
        child=MagicMock();child.poll.return_value=None
        child.wait.side_effect=subprocess.TimeoutExpired('synthetic',5)
        with patch('indexary.visual_preview.subprocess.Popen',return_value=child), patch('indexary.visual_preview.time.monotonic',side_effect=[0,1]):
            with self.assertRaisesRegex(PreviewError, 'timed out.*termination could not be confirmed'):
                self.render(timeout=.15)
            child.kill.assert_called_once();child.wait.assert_called_once_with(timeout=5)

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
