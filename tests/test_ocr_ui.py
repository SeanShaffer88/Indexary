"""Headless GUI state/oracle tests for explicit per-PDF OCR."""
from pathlib import Path
import hashlib
import json
import queue
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from indexary.gui import IndexaryWindow
from indexary.ocr_ui_logic import eligible_ocr_pages, ocr_page_counts, ocr_pass_summary, ocr_text_section, suggested_ocr_paths, validate_ocr_selection, supplemental_pass_summary


def revision(doc):
    return hashlib.sha256(json.dumps(doc,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode('utf-8')).hexdigest()


def record(completed=None, occupied=None):
    completed = completed or []
    occupied = occupied or []
    sections = [{'kind':'page','locator':{'page':n},'text':'native occupied text' if n in occupied else ''} for n in range(1,11)]
    sections.append({'kind':'page','locator':{'page':12},'text':'native text'})
    if 2 in completed:
        sections.append({'kind':'ocr_page','locator':{'page':2},'label':'PDF page 2 (OCR)','text':'recognized marker'})
    return {'id':7,'format':'pdf','status':'partial' if completed else 'needs_ocr',
        'source':{'sha256':'a'*64,'path':'synthetic.pdf'},'metadata':{'page_count':12,
        'pages_without_text':list(range(1,11)), 'ocr_completed_pages':completed,
        'ocr_pages':[{'page':n,'status':'ok' if n==2 else 'no_text'} for n in completed]},'sections':sections}


class OCRLogic(unittest.TestCase):
    def test_only_textless_unprocessed_pages(self):
        doc=record([2,4])
        self.assertEqual(eligible_ocr_pages(doc),(1,3,5,6,7,8,9,10))
        self.assertEqual(ocr_page_counts(doc)[1],{2,4})
        self.assertEqual(eligible_ocr_pages({**doc,'stale':True}),())
        self.assertEqual(eligible_ocr_pages({**doc,'format':'txt'}),())
        self.assertEqual(eligible_ocr_pages(record(list(range(1,11)))),())
        self.assertEqual(eligible_ocr_pages(None),())
        self.assertEqual(eligible_ocr_pages({**doc,'status':'error'}),())
        self.assertEqual(eligible_ocr_pages(record([2],occupied=[5])),(1,3,4,6,7,8,9,10))
        invalid=record();invalid['metadata']['pages_without_text']=[1,1,False,15]
        self.assertEqual(eligible_ocr_pages(invalid),())

    def test_summary_blank_and_recognized_separate(self):
        result=record([1,2,3])
        status=ocr_pass_summary((1,2,3,4,5,6,7,8,9,10),result)
        self.assertIn('3 pages checked, 1 with recognized text',status)
        self.assertIn('7 eligible pages remain',status)

    def test_supplemental_summary_distinguishes_no_text_and_truncation(self):
        doc={"metadata":{"ocr_supplemental_pages":[{"page":2,"status":"ok","truncated":True}]}}
        self.assertIn("truncated",supplemental_pass_summary(2,doc))
        self.assertIn("native text unchanged",supplemental_pass_summary(2,doc))
        doc["metadata"]["ocr_supplemental_pages"][0]={"page":2,"status":"no_text","truncated":False}
        self.assertIn("no supplemental text recognized",supplemental_pass_summary(2,doc))
        self.assertNotIn("searchable",supplemental_pass_summary(2,doc))

    def test_ocr_label_for_exact_and_shortened_result(self):
        doc=record([2]); section=next(s for s in doc['sections'] if s['kind']=='ocr_page')
        self.assertTrue(ocr_text_section(section,doc))
        self.assertTrue(ocr_text_section({'kind':'passage','label':section['label'],'locator':{'page':2},'text':'marker'},doc))
        self.assertFalse(ocr_text_section(doc['sections'][0],doc))
        self.assertFalse(ocr_text_section({'kind':'passage','label':'different','locator':{'page':2}},doc))

    def test_default_suggestion_does_not_probe_filesystem(self):
        with patch.object(Path,'is_file') as is_file, patch.object(Path,'is_dir') as is_dir, patch.object(Path,'stat') as stat:
            exe,model=suggested_ocr_paths('nt')
            self.assertTrue(exe.endswith(r'Tesseract-OCR\tesseract.exe'))
            self.assertTrue(model.endswith(r'Tesseract-OCR\tessdata'))
            self.assertEqual(suggested_ocr_paths('posix'),('', ''))
            is_file.assert_not_called();is_dir.assert_not_called();stat.assert_not_called()

    def test_lexical_config_validation(self):
        for args in (('','x','eng'),('relative.exe','models','eng'),(r'\\server\a\t.exe','models','eng'),
                     (str(Path.home()/'a.exe'),str(Path.home()/'models'),'eng+fra')):
            with self.assertRaises(ValueError): validate_ocr_selection(*args)
        exe=Path.home()/'Tesseract.exe'; model=Path.home()/'tessdata'
        self.assertEqual(validate_ocr_selection(str(exe),str(model),'eng'),(exe,model,'eng'))


class UIState(unittest.TestCase):
    def setUp(self):
        token_patch=patch('indexary.library.ocr_revision',new=revision,create=True)
        token_patch.start();self.addCleanup(token_patch.stop)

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
            app._choose_ocr();app._start_ocr.assert_called_once_with(config,expected_revision=revision(app.current_doc))
            dialog.assert_called_once()

    def test_supplemental_page_dialog_captures_page_and_revision(self):
        app=self.app();app._start_ocr=Mock();app._selected_page=Mock(return_value=12)
        config=(Path('trusted.exe'),Path('tessdata'),'eng')
        with patch('indexary.gui.choose_ocr_provider',return_value=None):
            app._choose_supplemental_ocr();app._start_ocr.assert_not_called()
        def changed(*args,**kwargs):
            app._selected_page.return_value=10;return config
        with patch('indexary.gui.choose_ocr_provider',side_effect=changed):
            app._choose_supplemental_ocr();app._start_ocr.assert_not_called()
        app._selected_page.return_value=12
        with patch('indexary.gui.choose_ocr_provider',return_value=config) as dialog:
            app._choose_supplemental_ocr()
            dialog.assert_called_once_with(app.root,'Synthetic',1,supplemental_page=12)
            app._start_ocr.assert_called_once_with(config,expected_revision=revision(app.current_doc),supplemental_page=12)

    def test_background_ocr_action_and_refresh(self):
        app=self.app(); config=(Path('trusted.exe'),Path('tessdata'),'eng')
        provider=Mock(); lib=Mock(); lib.__enter__=Mock(return_value=lib); lib.__exit__=Mock(return_value=False)
        lib.get_document.return_value=record()
        lib.enrich_pdf_ocr.return_value=record([1,2,3])
        with patch.dict(sys.modules,{'indexary.ocr':SimpleNamespace(TesseractOCR=Mock(return_value=provider))}), patch('indexary.library.Library',return_value=lib):
            app._start_ocr(config,expected_revision=revision(app.current_doc))
            self.assertTrue(app.ocr_busy and app.action_busy)
            event,token,data,error=app.output.get(timeout=5)
        self.assertEqual((event,token,error),('ocr_done',1,None))
        args,kwargs=lib.enrich_pdf_ocr.call_args
        self.assertEqual(args,(7,provider));self.assertFalse(kwargs['cancel']());self.assertEqual(kwargs['expected_revision'],revision(record()))
        app._finish_ocr(data,error)
        self.assertFalse(app.ocr_busy or app.action_busy)
        app._refresh.assert_called_once()
        self.assertIsNone(app.current_doc)
        self.assertIn('3 pages checked, 1 with recognized text',app.scan_var.set.call_args.args[0])
        app.cancel_button.configure.assert_called_with(text='Cancel scan',state='disabled')

    def test_changed_record_before_worker_refuses_ocr(self):
        app=self.app();config=(Path('trusted.exe'),Path('tessdata'),'eng')
        provider=Mock();lib=Mock();lib.__enter__=Mock(return_value=lib);lib.__exit__=Mock(return_value=False)
        newer=record([2])
        def reject_revision(doc_id,provider,*,cancel,expected_revision):
            self.assertEqual(expected_revision,revision(record()))
            self.assertNotEqual(expected_revision,revision(newer))
            raise ValueError('PDF canonical revision changed before OCR')
        lib.enrich_pdf_ocr.side_effect=reject_revision
        with patch.dict(sys.modules,{'indexary.ocr':SimpleNamespace(TesseractOCR=Mock(return_value=provider))}), patch('indexary.library.Library',return_value=lib):
            app._start_ocr(config,expected_revision=revision(app.current_doc));event,token,data,error=app.output.get(timeout=5)
        self.assertEqual(event,'ocr_done');self.assertIsNone(data);self.assertIn('changed before OCR',error)
        lib.enrich_pdf_ocr.assert_called_once()
        lib.get_document.assert_not_called()
        self.assertEqual(lib.enrich_pdf_ocr.call_args.kwargs['expected_revision'],revision(record()))
        app._finish_ocr(data,error)
        self.assertIsNone(app.current_doc)

    def test_cancel_active_job_uses_same_event(self):
        app=self.app(); config=(Path('trusted.exe'),Path('tessdata'),'eng')
        provider=Mock(); lib=Mock();lib.__enter__=Mock(return_value=lib);lib.__exit__=Mock(return_value=False)
        lib.get_document.return_value=record()
        entered=threading.Event()
        def work(doc_id,provider,*,cancel,expected_revision):
            self.assertEqual(expected_revision,revision(record()))
            entered.set()
            self.assertTrue(app.ocr_cancel.wait(timeout=5));self.assertTrue(cancel())
            raise ValueError('cancelled synthetic pass')
        lib.enrich_pdf_ocr.side_effect=work
        with patch.dict(sys.modules,{'indexary.ocr':SimpleNamespace(TesseractOCR=Mock(return_value=provider))}), patch('indexary.library.Library',return_value=lib):
            app._start_ocr(config,expected_revision=revision(app.current_doc));self.assertTrue(entered.wait(timeout=5))
            app._cancel_scan();event,token,data,error=app.output.get(timeout=5)
        self.assertEqual(event,'ocr_done');self.assertIsNone(data);self.assertIn('cancelled',error)
        app._finish_ocr(data,error)
        self.assertIn('OCR stopped',app.scan_var.set.call_args.args[0]); self.assertFalse(app.ocr_busy or app.action_busy)
        app._refresh.assert_called_once()


if __name__=='__main__': unittest.main()
