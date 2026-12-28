"""Opt-in real Tk OCR smoke on Windows. Only synthetic in-memory art and local files."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import traceback
import tkinter as tk
from unittest.mock import patch

from .gui import IndexaryWindow
from .gui_smoke import wait_for
from .ocr_ui_logic import eligible_ocr_pages


def _image_only_pdf(jpeg: bytes, *, mixed: bool = False) -> bytes:
    # Same simple PDF raster structure as the independent OCR integration fixture.
    content = b'q 700 0 0 410 0 0 cm /Im0 Do Q'
    resources = b'/XObject << /Im0 4 0 R >>'
    if mixed:
        content += b' BT /F1 8 Tf 8 400 Td (Typed header) Tj ET'
        resources += b' /Font << /F1 6 0 R >>'
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>', b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 700 410] /Resources << '+resources+b' >> /Contents 5 0 R >>',
        b'<< /Type /XObject /Subtype /Image /Width 1400 /Height 820 /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length '+str(len(jpeg)).encode()+b' >>\nstream\n'+jpeg+b'\nendstream',
        b'<< /Length '+str(len(content)).encode()+b' >>\nstream\n'+content+b'\nendstream']
    if mixed:
        objects.append(b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>')
    pdf=bytearray(b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n');offsets=[0]
    for i,obj in enumerate(objects,1):
        offsets.append(len(pdf));pdf.extend(f'{i} 0 obj\n'.encode()+obj+b'\nendobj\n')
    start=len(pdf);pdf.extend(f'xref\n0 {len(offsets)}\n0000000000 65535 f \n'.encode())
    for offset in offsets[1:]:pdf.extend(f'{offset:010d} 00000 n \n'.encode())
    pdf.extend(f'trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n'.encode());return bytes(pdf)


def write_fixture(pdf: Path, *, mixed: bool = False) -> None:
    """Paint invented text into an offscreen bitmap, never capture desktop pixels."""
    jpeg=pdf.with_suffix('.jpg')
    powershell=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    script=r'''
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
  $b.Save($env:INDEXARY_GUI_OCR_JPEG, [Drawing.Imaging.ImageFormat]::Jpeg)
} finally { $f.Dispose(); $g.Dispose(); $b.Dispose() }
'''
    subprocess.run([str(powershell),'-NoProfile','-NonInteractive','-Command',script],
        env=dict(os.environ,INDEXARY_GUI_OCR_JPEG=str(jpeg)),check=True,timeout=20,capture_output=True,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    pdf.write_bytes(_image_only_pdf(jpeg.read_bytes(), mixed=mixed));jpeg.unlink()


def run(scratch: Path | None = None) -> int:
    if os.name!='nt' or not os.environ.get('INDEXARY_TEST_TESSERACT') or not os.environ.get('INDEXARY_TEST_TESSDATA'):
        raise ValueError('GUI OCR smoke needs explicitly supplied local Windows Tesseract and tessdata paths.')
    config=(Path(os.environ['INDEXARY_TEST_TESSERACT']),Path(os.environ['INDEXARY_TEST_TESSDATA']),'eng')
    with tempfile.TemporaryDirectory(prefix='indexary-gui-ocr-proof-',dir=scratch) as tmp:
        base=Path(tmp);pdf=base/'synthetic scanned document.pdf';write_fixture(pdf)
        original=pdf.read_bytes();digest=hashlib.sha256(original).hexdigest()
        root=tk.Tk();errors=[]
        root.report_callback_exception=lambda kind,value,tb:errors.append(''.join(traceback.format_exception(kind,value,tb)))
        app=IndexaryWindow(root,base/'library')
        try:
            wait_for(root,lambda:app.initialized,'open synthetic OCR library',errors)
            app._start_scan([pdf])
            wait_for(root,lambda:not app.scan_busy and app.current_doc is not None and eligible_ocr_pages(app.current_doc)==(1,),'scan image-only PDF with one eligible textless page',errors)
            assert not app.ocr_busy and str(app.ocr_button.cget('state'))=='normal'
            app.search_var.set('7362')
            wait_for(root,lambda:app.result_var.get().startswith('Search') and not app.rows,'unrecognized raster text not searchable before opt-in',errors)
            app.search_var.set('')
            wait_for(root,lambda:app.result_var.get().startswith('Library') and app.current_doc is not None and eligible_ocr_pages(app.current_doc)==(1,),'return to selected original PDF',errors)
            # Explicit cancel path, real app worker/library; only the provider config
            # dialog return is substituted. We don't assert cancellation while native
            # Tesseract was already rendering, which cannot be guaranteed by timing.
            with patch('indexary.gui.choose_ocr_provider',return_value=config) as chooser:
                app.ocr_button.invoke()
                assert app.ocr_busy and app.action_busy
                app.cancel_button.invoke()
                wait_for(root,lambda:not app.ocr_busy and app.current_doc is not None and eligible_ocr_pages(app.current_doc)==(1,),'explicit early cancel leaves prior extraction unchanged',errors,limit=110)
                chooser.assert_called_once()
            assert 'OCR stopped' in app.scan_var.get()
            assert not app.current_doc['metadata'].get('ocr_completed_pages')
            assert not app.current_doc['metadata'].get('ocr_pages')
            assert not any(s.get('kind')=='ocr_page' for s in app.current_doc['sections'])
            with patch('indexary.gui.choose_ocr_provider',return_value=config) as chooser:
                app.ocr_button.invoke()
                assert app.ocr_busy and app.action_busy
                wait_for(root,lambda:not app.ocr_busy and app.current_doc is not None and app.current_doc.get('metadata',{}).get('ocr_completed_pages')==[1],'explicit OCR pass completed and canonical record refreshed',errors,limit=110)
                chooser.assert_called_once()
            assert '1 page checked, 1 with recognized text' in app.scan_var.get()
            assert str(app.ocr_button.cget('state'))=='disabled'
            app.search_var.set('SYNTHETIC ARCHIVE 7362')
            wait_for(root,lambda:app.current_doc is not None and app.selected is not None and app.selected.get('locator')=={'page':1,'source':'ocr'} and '7362' in app.preview.get('1.0','end') and app.result_var.get().startswith('Search'),'recognized terms searchable at exact PDF page locator',errors)
            assert 'OCR-generated text' in app.extracted_label.cget('text')
            assert app.current_doc.get('stale') is False
            assert app.current_doc.get('status')=='partial'
            assert app.current_doc['source']['sha256']==digest
            provenance=app.current_doc['metadata']['ocr_pages']
            assert len(provenance)==1
            observed=provenance[0]
            assert observed['page']==1 and observed['status']=='ok'
            assert observed['source_sha256']==digest and observed['provider']=='tesseract-local'
            assert observed['language']=='eng' and observed['version'] and observed['renderer']=='indexary-pdfium-preview-v1'
            assert observed['truncated'] is False
            # Provider provenance must match exact explicitly configured local files.
            with config[0].open('rb') as exe:
                assert hashlib.file_digest(exe,'sha256').hexdigest()==observed['executable_sha256']
            with (config[1]/'eng.traineddata').open('rb') as model:
                assert hashlib.file_digest(model,'sha256').hexdigest()==observed['model_sha256']
            assert not any(s.get('kind')=='page' and str(s.get('text') or '').strip() for s in app.current_doc['sections'])
            assert any(s.get('kind')=='ocr_page' and s.get('locator')=={'page':1,'source':'ocr'} and 'SYNTHETIC ARCHIVE 7362' in s.get('text','') for s in app.current_doc['sections'])
            assert hashlib.sha256(pdf.read_bytes()).hexdigest()==digest and pdf.read_bytes()==original
            assert set(p.name for p in base.iterdir())=={pdf.name,'library'}
            assert not any(p.is_file() and p.suffix.lower() in {'.png','.jpg','.jpeg','.ppm','.bmp','.tif','.tiff'} for p in base.rglob('*'))
            print('PASS real GUI explicit OCR, cancelled pass, search, provenance, exact locator, and original-preservation',flush=True)
            # Distinct mixed raster+native source, through actual GUI controls;
            # the original scan remains searchable, so assert identity/locator.
            mixed=base/'synthetic mixed document.pdf';write_fixture(mixed,mixed=True)
            mixed_original=mixed.read_bytes();mixed_digest=hashlib.sha256(mixed_original).hexdigest()
            app.search_var.set('')
            wait_for(root,lambda:app.result_var.get().startswith('Library'),'return to library for mixed-page fixture',errors)
            app._start_scan([mixed])
            wait_for(root,lambda:not app.scan_busy and len(app.rows)==2,'index second mixed PDF',errors)
            app.search_var.set('Typed header')
            wait_for(root,lambda:app.result_var.get().startswith('Search') and app.current_doc is not None and
                     app.current_doc.get('source',{}).get('sha256')==mixed_digest and 'Typed header' in app.preview.get('1.0','end'),
                     'mixed page native header is searchable',errors)
            native=app.current_doc
            assert native['status']=='ok' and not native['metadata'].get('pages_without_text')
            assert str(app.ocr_button.cget('state'))=='disabled'
            assert str(app.supplemental_button.cget('state'))=='normal'
            assert 'page 1' in app.supplemental_button.cget('text')
            app.search_var.set('SYNTHETIC ARCHIVE 7362')
            wait_for(root,lambda:app.result_var.get().startswith('Search') and len(app.rows)==1 and
                     app.selected is not None and app.selected.get('locator')=={'page':1,'source':'ocr'},
                     'mixed raster unavailable before explicit supplemental OCR',errors)
            app.search_var.set('Typed header')
            wait_for(root,lambda:app.current_doc is not None and app.current_doc.get('source',{}).get('sha256')==mixed_digest and
                     str(app.supplemental_button.cget('state'))=='normal','return to actual selected mixed page',errors)
            with patch('indexary.gui.choose_ocr_provider',return_value=None) as chooser:
                app.supplemental_button.invoke()
                chooser.assert_called_once_with(root,mixed.name,1,supplemental_page=1)
                assert not app.ocr_busy
            with patch('indexary.gui.choose_ocr_provider',return_value=config) as chooser:
                app.supplemental_button.invoke()
                assert app.ocr_busy and app.action_busy
                chooser.assert_called_once_with(root,mixed.name,1,supplemental_page=1)
                wait_for(root,lambda:not app.ocr_busy and app.current_doc is not None and
                    app.current_doc['metadata'].get('ocr_supplemental_completed_pages')==[1],
                    'selected mixed-page supplemental recognition committed',errors,limit=110)
            record=app.current_doc
            assert str(app.supplemental_button.cget('state'))=='disabled'
            assert record['status']==native['status'] and record['sections'][:len(native['sections'])]==native['sections']
            receipt=record['metadata']['ocr_supplemental_pages'][0]
            assert receipt['page']==1 and receipt['scope']=='whole-page-supplemental' and receipt['source_sha256']==mixed_digest
            assert receipt['status']=='ok' and receipt['model_sha256']==observed['model_sha256']
            app.search_var.set('SYNTHETIC ARCHIVE 7362')
            wait_for(root,lambda:app.result_var.get().startswith('Search') and len(app.rows)==2,
                     'both image-only and mixed OCR passages searchable',errors)
            supplemental_iid=next(i for i,row in app.rows.items() if row.get('locator')=={'page':1,'source':'ocr_supplemental'})
            app.tree.selection_set(supplemental_iid);app._selection_changed()
            wait_for(root,lambda:app.current_doc is not None and app.current_doc['source']['sha256']==mixed_digest and
                     app.selected.get('locator')=={'page':1,'source':'ocr_supplemental'} and '7362' in app.preview.get('1.0','end'),
                     'supplemental passage and exact page/source selected',errors)
            assert 'Supplemental whole-page OCR' in app.extracted_label.cget('text')
            assert mixed.read_bytes()==mixed_original and pdf.read_bytes()==original
            assert set(p.name for p in base.iterdir())=={pdf.name,mixed.name,'library'}
            assert not any(p.is_file() and p.suffix.lower() in {'.png','.jpg','.jpeg','.ppm','.bmp','.tif','.tiff'} for p in base.rglob('*'))
            print('PASS real selected mixed-page supplemental OCR, independent source/locator, native preservation, repeat disabled',flush=True)
        finally:
            if app.ocr_busy:
                app._cancel_scan()
                try:wait_for(root,lambda:not app.ocr_busy,'cleanup OCR pass',[],limit=110)
                except AssertionError:pass
            app._close_page_preview(); app.query_worker.close();app.detail_worker.close();root.destroy()
    return 0


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--scratch',type=Path)
    raise SystemExit(run(parser.parse_args().scratch))
