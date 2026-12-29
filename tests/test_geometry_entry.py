"""Explicit selected-page CLI and GUI action/revision contract."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import queue
import threading
import unittest
from unittest.mock import Mock, patch

from indexary.cli import main
from indexary.gui import IndexaryWindow
from indexary.library import ocr_revision
from indexary.pdf_geometry import MAP_KEY, geometry_page_available


def record():
    return {"id":7,"format":"pdf","status":"ok","stale":False,
            "source":{"sha256":"a"*64,"path":"synthetic.pdf"},"metadata":{"page_count":2},
            "sections":[{"kind":"page","locator":{"page":1},"text":"FIRST"},
                        {"kind":"page","locator":{"page":2},"text":"SECOND"}]}


class GeometryEntryTests(unittest.TestCase):
    def test_explicit_cli_map_and_export(self):
        before=record()
        mapped={**before,"metadata":{**before["metadata"],MAP_KEY:[{"page":2,"regions":[]}]}}
        stdout=StringIO()
        with patch("indexary.cli.Library") as lib, redirect_stdout(stdout):
            opened=lib.return_value.__enter__.return_value
            opened.get_document.return_value=before
            opened.map_pdf_geometry.return_value=mapped
            self.assertEqual(main(["map-page","7","--page","2"]),0)
            opened.map_pdf_geometry.assert_called_once_with(7,2,expected_revision=ocr_revision(before))
        self.assertEqual(json.loads(stdout.getvalue()),{"page":2,"regions":[]})
        self.assertNotIn("synthetic.pdf",stdout.getvalue())
        with patch("indexary.cli.Library") as lib,redirect_stdout(StringIO()):
            opened=lib.return_value.__enter__.return_value
            opened.export_json.return_value=Path("fixture.json")
            self.assertEqual(main(["export","7","fixture.json","--include-geometry"]),0)
            opened.export_json.assert_called_once_with(7,Path("fixture.json"),False,include_layout=False,include_geometry=True)

    def test_gui_captures_exact_page_revision_and_cancel(self):
        app=IndexaryWindow.__new__(IndexaryWindow)
        before=record()
        app.current_doc=before;app.selected={"id":7};app._selected_page=Mock(return_value=2)
        app.scan_busy=app.action_busy=app.geometry_busy=app.closing=False
        app.geometry_cancel=threading.Event();app.action_generation=0
        app.workspace=Path(".");app.output=queue.Queue();app.geometry_target=None
        app._close_page_preview=Mock();app._update_action_states=Mock()
        for name in ("add_files_button","add_folder_button","cancel_button","progress","scan_var"):
            setattr(app,name,Mock())
        app._selected_page.return_value=None
        app._start_geometry();self.assertFalse(app.geometry_busy)
        app._selected_page.return_value=2
        entered=threading.Event()
        lib=Mock();lib.__enter__=Mock(return_value=lib);lib.__exit__=Mock(return_value=False)
        def worker(doc_id,page,*,expected_revision,cancel):
            self.assertEqual((doc_id,page,expected_revision),(7,2,ocr_revision(before)))
            entered.set();self.assertTrue(app.geometry_cancel.wait(3));self.assertTrue(cancel())
            raise ValueError("synthetic cancellation")
        lib.map_pdf_geometry.side_effect=worker
        with patch("indexary.gui.os.name","nt"),patch("indexary.library.Library",return_value=lib):
            app._start_geometry()
            self.assertTrue(entered.wait(3));self.assertTrue(app.geometry_busy)
            app._cancel_scan()
            kind,token,data,error=app.output.get(timeout=3)
        self.assertEqual((kind,token,data),("geometry_done",1,None))
        self.assertIn("cancel",error)
        lib.map_pdf_geometry.assert_called_once()
        self.assertEqual(app.geometry_target,(7,2,ocr_revision(before)))
        self.assertFalse(geometry_page_available({**before,"stale":True},2))


if __name__=="__main__":unittest.main()
