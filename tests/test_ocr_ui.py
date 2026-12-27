"""Headless GUI state/oracle tests for explicit per-PDF OCR."""
from pathlib import Path
import queue
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from indexary.gui import IndexaryWindow
from indexary.ocr_ui_logic import eligible_ocr_pages, ocr_page_counts, ocr_pass_summary, ocr_text_section, validate_ocr_selection


def record(completed=None):
    return {'id':7,'format':'pdf','source':{'sha256':'a'*64,'path':'synthetic.pdf'},'metadata':{'page_count':12,
        'pages_without_text':[1,2,3,4,5,6,7,8,9,10,False,0,15], 'ocr_completed_pages':completed or []},
        'sections':[{'kind':'page','locator':{'page':12},'text':'native text'},
                    {'kind':'ocr_page','locator':{'page':2},'label':'PDF page 2 (OCR)','text':'recognized marker'}]}


class OCRLogic(unittest.TestCase):
    def test_only_textless_unprocessed_pages(self):
        doc=record([2,4,12])
        self.assertEqual(eligible_ocr_pages(doc),(1,3,5,6,7,8,9,10))
        self.assertEqual(ocr_page_counts(doc)[1],{2,4})
        self.assertEqual(eligible_ocr_pages({**doc,'stale':True}),())
        self.assertEqual(eligible_ocr_pages({**doc,'format':'txt'}),())
        self.assertEqual(eligible_ocr_pages(record(list(range(1,11)))),())
        self.assertEqual(eligible_ocr_pages(None),())

    def test_summary_blank_and_recognized_separate(self):
        result=record([1,2,3])
        status=ocr_pass_summary((1,2,3,4,5,6,7,8,9,10),result)
        self.assertIn('3 pages checked, 1 with recognized text',status)
        self.assertIn('7 eligible pages remain',status)

    def test_ocr_label_for_exact_and_shortened_result(self):
        doc=record([2]); section=doc['sections'][1]
        self.assertTrue(ocr_text_section(section,doc))
        self.assertTrue(ocr_text_section({'kind':'passage','label':section['label'],'locator':{'page':2},'text':'marker'},doc))
        self.assertFalse(ocr_text_section(doc['sections'][0],doc))
        self.assertFalse(ocr_text_section({'kind':'passage','label':'different','locator':{'page':2}},doc))

    def test_lexical_config_validation(self):
        for args in (('','x','eng'),('relative.exe','models','eng'),(r'\\server\a\t.exe','models','eng'),
                     (str(Path.home()/'a.exe'),str(Path.home()/'models'),'eng+fra')):
            with self.assertRaises(ValueError): validate_ocr_selection(*args)
        exe=Path.home()/'Tesseract.exe'; model=Path.home()/'tessdata'
        self.assertEqual(validate_ocr_selection(str(exe),str(model),'eng'),(exe,model,'eng'))


class UIState(unittest.TestCase):
    def app(self):
        # Real production methods, only Tk controls and provider/library substituted.
        app=IndexaryWindow.__new__(IndexaryWindow)
        app.current_doc=record();app.selected={'id':7,'name':'Synthetic'}
        app.scan_busy=app.ocr_busy=app.action_busy=app.closing=False
        app.ocr_cancel=threading.Event();app.action_generation=0;app.detail_generation=0;app.ocr_pending_pages=()
        app.root=Mock();app.workspace=Path('.');app.output=queue.Queue()
        for name in ('add_files_button','add_folder_button','cancel_button','progress','scan_var'):
            setattr(app,name,Mock())
        app._update_action_states=Mock();app._close_page_preview=Mock();app._refresh=Mock()
        return app

    def test_explicit_choice_cancel_and_selection_guard(self):
        app=self.app();app._start_ocr=Mock()
        with patch('indexary.gui.choose_ocr_provider',return_value=None):
            app._choose_ocr();app._start_ocr.assert_not_called()
        config=(Path('trusted.exe'),Path('tessdata'),'eng')
        def changed(*args):
            app.selected={'id':8};return config
        with patch('indexary.gui.choose_ocr_provider',side_effect=changed):
            app._choose_ocr();app._start_ocr.assert_not_called()
        app.selected={'id':7}
        def changed_revision(*args):
            app.current_doc["source"]["sha256"]="b"*64
            return config
        with patch("indexary.gui.choose_ocr_provider",side_effect=changed_revision):
            app._choose_ocr();app._start_ocr.assert_not_called()
        with patch('indexary.gui.choose_ocr_provider',return_value=config) as dialog:
            app._choose_ocr();app._start_ocr.assert_called_once_with(config)
            dialog.assert_called_once()

    def test_background_ocr_action_and_refresh(self):
        app=self.app(); config=(Path('trusted.exe'),Path('tessdata'),'eng')
        provider=Mock(); lib=Mock(); lib.__enter__=Mock(return_value=lib); lib.__exit__=Mock(return_value=False)
        lib.get_document.return_value=record()
        lib.enrich_pdf_ocr.return_value=record([1,2,3])
        with patch.dict(sys.modules,{'indexary.ocr':SimpleNamespace(TesseractOCR=Mock(return_value=provider))}), patch('indexary.library.Library',return_value=lib):
            app._start_ocr(config)
            self.assertTrue(app.ocr_busy and app.action_busy)
            event,token,data,error=app.output.get(timeout=5)
        self.assertEqual((event,token,error),('ocr_done',1,None))
        args,kwargs=lib.enrich_pdf_ocr.call_args
        self.assertEqual(args,(7,provider));self.assertFalse(kwargs['cancel']())
        app._finish_ocr(data,error)
        self.assertFalse(app.ocr_busy or app.action_busy)
        app._refresh.assert_called_once()
        self.assertIsNone(app.current_doc)
        self.assertIn('3 pages checked, 1 with recognized text',app.scan_var.set.call_args.args[0])
        app.cancel_button.configure.assert_called_with(text='Cancel scan',state='disabled')

    def test_changed_record_before_worker_refuses_ocr(self):
        app=self.app();config=(Path('trusted.exe'),Path('tessdata'),'eng')
        provider=Mock();lib=Mock();lib.__enter__=Mock(return_value=lib);lib.__exit__=Mock(return_value=False)
        lib.get_document.return_value=record([2])
        with patch.dict(sys.modules,{'indexary.ocr':SimpleNamespace(TesseractOCR=Mock(return_value=provider))}), patch('indexary.library.Library',return_value=lib):
            app._start_ocr(config);event,token,data,error=app.output.get(timeout=5)
        self.assertEqual(event,'ocr_done');self.assertIsNone(data);self.assertIn('changed before OCR',error)
        lib.enrich_pdf_ocr.assert_not_called()
        app._finish_ocr(data,error)
        self.assertIsNone(app.current_doc)

    def test_cancel_active_job_uses_same_event(self):
        app=self.app(); config=(Path('trusted.exe'),Path('tessdata'),'eng')
        provider=Mock(); lib=Mock();lib.__enter__=Mock(return_value=lib);lib.__exit__=Mock(return_value=False)
        lib.get_document.return_value=record()
        entered=threading.Event()
        def work(doc_id,provider,*,cancel):
            entered.set()
            self.assertTrue(app.ocr_cancel.wait(timeout=5));self.assertTrue(cancel())
            raise ValueError('cancelled synthetic pass')
        lib.enrich_pdf_ocr.side_effect=work
        with patch.dict(sys.modules,{'indexary.ocr':SimpleNamespace(TesseractOCR=Mock(return_value=provider))}), patch('indexary.library.Library',return_value=lib):
            app._start_ocr(config);self.assertTrue(entered.wait(timeout=5))
            app._cancel_scan();event,token,data,error=app.output.get(timeout=5)
        self.assertEqual(event,'ocr_done');self.assertIsNone(data);self.assertIn('cancelled',error)
        app._finish_ocr(data,error)
        self.assertIn('OCR stopped',app.scan_var.set.call_args.args[0]); self.assertFalse(app.ocr_busy or app.action_busy)
        app._refresh.assert_called_once()


if __name__=='__main__': unittest.main()
