"""Opt-in real Tk PDF preview smoke; synthetic inputs only. Requires renderer."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import tempfile
import traceback
import tkinter as tk
from unittest.mock import patch

from .gui import IndexaryWindow
from .gui_smoke import wait_for


def _write_fixture(path: Path) -> None:
    from pypdf import PdfWriter
    from pypdf.generic import (DecodedStreamObject, DictionaryObject, NameObject)
    writer = PdfWriter()
    font = DictionaryObject({NameObject('/Type'):NameObject('/Font'),
                             NameObject('/Subtype'):NameObject('/Type1'),
                             NameObject('/BaseFont'):NameObject('/Helvetica')})
    ref = writer._add_object(font)
    for shade, text in (('1 0 0','firstsyntheticpage'), ('0 0 1','onlysecondpage')):
        page = writer.add_blank_page(width=300,height=200)
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'):DictionaryObject({NameObject('/F1'):ref})})
        stream = DecodedStreamObject()
        stream.set_data(f'{shade} rg 0 0 300 200 re f 1 1 1 rg BT /F1 12 Tf 20 20 Td ({text}) Tj ET'.encode('ascii'))
        page[NameObject('/Contents')] = writer._add_object(stream)
    writer.write(path)


def run(scratch: Path | None = None) -> int:
    with tempfile.TemporaryDirectory(prefix='indexary-pdf-preview-proof-',dir=scratch) as tmp:
        base = Path(tmp)
        pdf = base/'synthetic pages.pdf'; _write_fixture(pdf)
        original = pdf.read_bytes(); digest=hashlib.sha256(original).hexdigest()
        txt=base/'synthetic plain.txt';txt.write_text('onlyplaintext',encoding='utf-8')
        root=tk.Tk(); errors=[]
        root.report_callback_exception=lambda kind,value,tb: errors.append(''.join(traceback.format_exception(kind,value,tb)))
        app=IndexaryWindow(root,base/'library')
        try:
            wait_for(root,lambda:app.initialized,'open synthetic library',errors)
            app._start_scan([pdf,txt])
            wait_for(root,lambda:not app.scan_busy and len(app.rows)==2,'index two synthetic originals',errors)
            app.search_var.set('onlysecondpage')
            wait_for(root,lambda: app.current_doc is not None and app.selected and app.selected.get('locator')=={'page':2} and str(app.page_button.cget('state'))=='normal','exact page 2 search selection',errors)
            assert app.visual_dialog is None,'render must be opt-in'
            app.page_button.invoke()
            wait_for(root,lambda:app.visual_dialog is not None and app.visual_dialog.image is not None,'real Tk page image via isolated renderer',errors)
            dialog=app.visual_dialog
            assert dialog.page==2 and dialog.image.get(dialog.image.width()//2,dialog.image.height()//2)==(0,0,255)
            dialog.go(-1)
            wait_for(root,lambda:dialog.image is not None and dialog.page==1,'previous page image',errors)
            assert dialog.image.get(dialog.image.width()//2,dialog.image.height()//2)==(255,0,0)
            dialog.zoom(2200)
            wait_for(root,lambda:dialog.image is not None and not dialog.active,'larger image',errors)
            assert dialog.image.width()==1200
            dialog.close()
            assert app.visual_dialog is None
            assert hashlib.sha256(pdf.read_bytes()).hexdigest()==digest
            # Actual native text-region map, selected exact page and separate
            # metadata. Source text remains the same search passage.
            before=app.current_doc
            assert not before["metadata"].get("pdf_page_geometry")
            assert str(app.geometry_button.cget("state"))=="normal"
            app.geometry_button.invoke()
            wait_for(root,lambda:not app.geometry_busy and app.geometry_dialog is not None and
                     app.current_doc is not None and app.current_doc["metadata"].get("pdf_page_geometry"),
                     "explicit selected PDF page 2 text geometry dialog",errors)
            mapped=app.current_doc
            regions=mapped["metadata"]["pdf_page_geometry"]
            assert len(regions)==1 and regions[0]["page"]==2 and regions[0]["source_sha256"]==digest
            assert mapped["sections"]==before["sections"] and mapped["status"]==before["status"]
            assert len(regions[0]["regions"])==1 and regions[0]["regions"][0]["text"].strip()=="onlysecondpage"
            assert abs(regions[0]["regions"][0]["bbox"][0]-20)<2
            def descendants(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from descendants(child)
            text=next(w for w in descendants(app.geometry_dialog) if isinstance(w,tk.Text))
            assert str(text.cget("state"))=="disabled"
            assert "onlysecondpage" in text.get("1.0","end") and "Page bounds:" in text.get("1.0","end")
            app.geometry_dialog.destroy()
            assert app.geometry_dialog is None
            assert str(app.include_geometry.cget("state"))=="normal"
            app.include_geometry.invoke()
            target=base/"mapped.json"
            with patch("indexary.gui.filedialog.asksaveasfilename",return_value=str(target)):
                app.export_button.invoke()
                wait_for(root,lambda:not app.action_busy and target.exists(),"explicit geometry-only JSON export",errors)
            exported=json.loads(target.read_text("utf-8"))
            assert "path" not in exported["source"] and exported["metadata"]=={"pdf_page_geometry":regions}
            assert hashlib.sha256(pdf.read_bytes()).hexdigest()==digest
            assert len(app.rows)==1
            print("PASS actual geometry map read-only region list, native search preservation and explicit export",flush=True)
            # Old indexed selection must refuse rendering modified original.
            pdf.write_bytes(original+b'\n% changed fixture')
            app.page_button.invoke()
            wait_for(root,lambda:app.visual_dialog is not None and 'changed since indexing' in app.visual_dialog.status.get(),'modified source refused',errors)
            app.visual_dialog.close()
            app.geometry_button.invoke()
            wait_for(root,lambda:not app.geometry_busy and not app.rows,
                     "modified source refuses saved geometry display",errors)
            assert app.geometry_dialog is None
            app.search_var.set('onlyplaintext')
            wait_for(root,lambda:app.current_doc is not None and app.current_doc.get('format')=='txt','plain text content inspection',errors)
            assert str(app.page_button.cget('state'))=='disabled'
            assert app.visual_dialog is None
            print('PASS exact original PDF page selection, static RGB fidelity, navigation, zoom, stale refusal and unsupported type',flush=True)
        finally:
            app._close_geometry_dialog(); app._close_page_preview(); app.query_worker.close(); app.detail_worker.close()
            root.destroy()
    return 0


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--scratch',type=Path)
    raise SystemExit(run(parser.parse_args().scratch))
