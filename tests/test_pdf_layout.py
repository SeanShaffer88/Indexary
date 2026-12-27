"""Synthetic-only qualification; actual provider opt-in via verified JAR path."""
import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from indexary import pdf_layout as p
from indexary.library import Library, Cancelled

JAR = os.environ.get("INDEXARY_ODL_TEST_JAR")


class SchemaTests(unittest.TestCase):
    def test_bounded_schema(self):
        sample = {"number of pages": 2, "kids": [
            {"type": "paragraph", "page number": 1, "bounding box": [0, 2, 10, 12],
             "content": "test", "external path": "not retained"}]}
        good = p._parse(json.dumps(sample).encode(), 2)
        self.assertEqual(good["blocks"][0], {"kind":"paragraph","page":1,"bbox":[0,2,10,12],"text":"test"})
        self.assertEqual(good["status"], "ok")
        self.assertTrue(p.current(good))
        for box in ([0,2,1,float("nan")], [1,2,0,10], [0,1,10**500,2], [True,2,10,12]):
            bad = copy.deepcopy(sample)
            bad["kids"][0]["bounding box"] = box
            with self.assertRaises(p.LayoutError):
                p._parse(json.dumps(bad).encode(), 2)
        with self.assertRaises(p.LayoutError):
            p._parse(json.dumps(sample).encode(), 3)
        with patch.object(p, "MAX_LAYOUT_BYTES", 2):
            with self.assertRaises(p.LayoutError):
                p._parse(b"123", 2)
        with patch.object(p, "MAX_TEXT", 2):
            with self.assertRaises(p.LayoutError):
                p._parse(json.dumps(sample).encode(), 2)

    def test_invalid_spans_and_duplicate_footprint(self):
        cell = {"page number":1,"bounding box":[0,0,10,10],"row number":1,
                "column number":1,"row span":1,"column span":2,"kids":[]}
        table = {"type":"table","page number":1,"bounding box":[0,0,20,10],
                 "number of rows":1,"number of columns":2,
                 "rows":[{"row number":1,"cells":[cell]}]}
        valid={"number of pages":1,"kids":[table]}
        self.assertEqual(p._parse(json.dumps(valid).encode(),1)["blocks"][0]["cells"][0]["column_span"],2)
        table["rows"][0]["cells"].append({**cell,"column span":1})
        with self.assertRaises(p.LayoutError):
            p._parse(json.dumps(valid).encode(),1)


@unittest.skipUnless(sys.platform == "win32", "Actual Windows fail-closed path")
class WindowsFailClosedTests(unittest.TestCase):
    def test_windows_optional_provider_refused_preserves_native_text(self):
        from pypdf import PdfWriter
        from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, jar = root / "sentinel.pdf", root / "not-an-engine.jar"
            writer = PdfWriter()
            page = writer.add_blank_page(612, 792)
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                     NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
            contents = DecodedStreamObject()
            contents.set_data(b"BT /F1 12 Tf 72 720 Td (Windows layout sentinel) Tj ET")
            page[NameObject("/Contents")] = writer._add_object(contents)
            with source.open("wb") as f:
                writer.write(f)
            original = source.read_bytes()
            sha = hashlib.sha256(original).hexdigest()
            jar.write_bytes(b"SYNTHETIC NOT AN EXECUTABLE")
            with Library(root / "library") as lib:
                with patch.object(p.subprocess, "Popen") as launch:
                    with self.assertRaisesRegex(p.LayoutError, "not qualified"):
                        p.extract_layout(source, jar, lib.workspace, 1, sha, lambda:None)
                    launch.assert_not_called()
                report = lib.scan([source], pdf_layout_jar=jar)
                self.assertEqual(report["indexed"], 1)
                self.assertEqual(report["layout_errors"], 1)
                hit = lib.search('"Windows layout sentinel"')[0]
                self.assertEqual(hit["locator"], {"page":1})
                record = lib.get_document(hit["id"])
                self.assertEqual(record["metadata"]["pdf_layout"]["status"], "error")
                self.assertIn("not qualified",record["metadata"]["pdf_layout"]["reason"])
                self.assertEqual(source.read_bytes(), original)


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux FD-relative admission")
class StageTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)

    def test_bounded_exact_staging_and_rejected_growth(self):
        source=self.root/"jar"; original=b"x"*(1024*1024+17)
        source.write_bytes(original)
        sha=hashlib.sha256(original).hexdigest()
        dest=self.root/"staged"
        p._stage_regular(source,dest,sha,len(original),lambda:None,exact_size=len(original))
        self.assertEqual(dest.read_bytes(),original)
        ticks=0
        def grow():
            nonlocal ticks
            ticks+=1
            if ticks==2:
                with source.open("ab") as f:f.write(b"unexpected growth")
        with self.assertRaises(p.LayoutError):
            p._stage_regular(source,self.root/"growing",sha,len(original),grow,exact_size=len(original))
        self.assertLessEqual((self.root/"growing").stat().st_size,len(original))

    def test_replacement_and_links_and_fifo_refused(self):
        source=self.root/"original"; source.write_bytes(b"same")
        sha=hashlib.sha256(b"same").hexdigest()
        ticks=0
        def replace():
            nonlocal ticks
            ticks+=1
            if ticks==1:
                source.rename(self.root/"renamed")
                source.write_bytes(b"same")
        with self.assertRaises(p.LayoutError):
            p._stage_regular(source,self.root/"staged",sha,4,replace,exact_size=4)
        link=self.root/"link";link.symlink_to(source)
        folder=self.root/"folder";folder.mkdir()
        (folder/"file").write_bytes(b"same")
        ancestor=self.root/"ancestor";ancestor.symlink_to(folder,target_is_directory=True)
        for n in (link,ancestor/"file"):
            with self.assertRaises((OSError,p.LayoutError)):
                p._stage_regular(n,self.root/"no-output",sha,4,lambda:None)
        fifo=self.root/"fifo";os.mkfifo(fifo)
        with self.assertRaises(p.LayoutError):
            p._stage_regular(fifo,self.root/"no-output",sha,4,lambda:None)
        with self.assertRaises(p.LayoutError):
            p._stage_regular(source,self.root/"bad-hash","0"*64,4,lambda:None)


@unittest.skipUnless(JAR and sys.platform.startswith("linux"), "explicit verified Linux provider JAR required")
class ActualProviderTests(unittest.TestCase):
    def setUp(self):
        try:
            from reportlab.pdfgen.canvas import Canvas
        except ImportError:
            self.skipTest("reportlab required for synthetic PDF fixture")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pdf = self.root / "table.pdf"
        self.txt = self.root / "plain.txt"
        self.txt.write_text("Plain synthetic words.", encoding="utf-8")
        c = Canvas(str(self.pdf), pagesize=(612,792), invariant=1)
        c.setFont("Helvetica-Bold",18)
        c.drawString(72,730,"A synthetic table record")
        c.setFont("Helvetica",12)
        xs=[72,225,378,531]; ys=[660,610,560,510]
        c.setLineWidth(1)
        for y in ys: c.line(xs[0],y,xs[-1],y)
        for x in [xs[0],xs[2],xs[3]]: c.line(x,ys[-1],x,ys[0])
        c.line(xs[1],ys[-1],xs[1],ys[1])
        for x,y,s in [(88,630,"Merged Header"),(395,630,"Amount"),(88,580,"Apples"),
                      (241,580,"Green"),(395,580,"12"),(88,530,"Pears"),(241,530,"Yellow"),(395,530,"34")]:
            c.drawString(x,y,s)
        c.showPage(); c.showPage(); c.save()
        self.jar = Path(JAR)
        self.lib = Library(self.root/"library")
        self.addCleanup(self.lib.close)
        self.sha = hashlib.sha256(self.pdf.read_bytes()).hexdigest()
        self.txt_sha = hashlib.sha256(self.txt.read_bytes()).hexdigest()

    def test_upgrade_repeat_failure_and_export(self):
        initial = self.lib.scan([self.pdf,self.txt])
        self.assertEqual(initial["indexed"],2)
        hit = self.lib.search("Apples")[0]
        identity = hit["id"]
        base = self.lib.get_document(identity)
        fts_before=list(map(tuple,self.lib.conn.execute("SELECT rowid,* FROM sections_fts ORDER BY rowid")))
        self.assertNotIn("pdf_layout",base["metadata"])
        upgrade = self.lib.scan([self.pdf,self.txt],pdf_layout_jar=self.jar)
        self.assertEqual((upgrade["indexed"],upgrade["skipped"],upgrade["layout_updated"],upgrade["layout_errors"]),(1,1,1,0),upgrade)
        enriched = self.lib.get_document(identity)
        self.assertEqual(enriched["sections"],base["sections"])
        self.assertEqual(enriched["status"],base["status"])
        self.assertEqual(enriched["source"],base["source"])
        self.assertEqual(enriched["metadata"]["page_count"],2)
        self.assertEqual(enriched["metadata"]["pages_without_text"],[2])
        layout=enriched["metadata"]["pdf_layout"]
        self.assertEqual(layout["page_count"],2)
        self.assertEqual(layout["provider"],"opendataloader-pdf")
        table=next(x for x in layout["blocks"] if x["kind"]=="table")
        self.assertEqual((table["page"],table["rows"],table["columns"]),(1,3,3))
        self.assertEqual([x["text"] for x in table["cells"]],["Merged Header","Amount","Apples","Green","12","Pears","Yellow","34"])
        self.assertEqual(table["cells"][0]["column_span"],2)
        for actual,expected in zip(table["bbox"],[72,510,531,660]):
            self.assertAlmostEqual(actual,expected,delta=1)
        self.assertEqual(list(map(tuple,self.lib.conn.execute("SELECT rowid,* FROM sections_fts ORDER BY rowid"))),fts_before)
        again=self.lib.scan([self.pdf,self.txt],pdf_layout_jar=self.jar)
        self.assertEqual((again["indexed"],again["skipped"],again["layout_updated"]),(0,2,0))
        bad=self.root/"unverified.jar"; bad.write_bytes(b"not the provider")
        failed=self.lib.scan([self.pdf,self.txt],pdf_layout_jar=bad,refresh_pdf_layout=True)
        self.assertEqual((failed["layout_errors"],failed["errors"],failed["skipped"]),(1,0,1))
        now=self.lib.get_document(identity)
        self.assertEqual(now["sections"],base["sections"])
        self.assertEqual(now["metadata"]["pdf_layout"]["last_attempt"]["status"],"error")
        self.assertEqual(self.lib.search("Apples")[0]["id"],identity)
        self.assertEqual(list(map(tuple,self.lib.conn.execute("SELECT rowid,* FROM sections_fts ORDER BY rowid"))),fts_before)
        exported=self.lib.export_json(identity,self.root/"alternate.json",include_layout=True)
        package=json.loads(exported.read_text("utf-8"))
        self.assertNotIn("path",package["source"])
        self.assertEqual(set(package["metadata"]),{"pdf_layout"})
        default=self.lib.export_json(identity,self.root/"basic.json")
        self.assertEqual(json.loads(default.read_text("utf-8"))["metadata"],{})
        self.assertEqual(hashlib.sha256(self.pdf.read_bytes()).hexdigest(),self.sha)
        self.assertEqual(hashlib.sha256(self.txt.read_bytes()).hexdigest(),self.txt_sha)
        self.assertFalse(list(self.lib.workspace.glob(".pdf-layout-*")))

    def test_initial_optional_failure_and_changed_source_error(self):
        bad=self.root/"invalid.jar";bad.write_bytes(b"fake")
        got=self.lib.scan([self.pdf],pdf_layout_jar=bad)
        self.assertEqual((got["indexed"],got["layout_errors"],got["errors"]),(1,1,0))
        identity=self.lib.search("Apples")[0]["id"]
        baseline=self.lib.get_document(identity)
        self.assertEqual(baseline["metadata"]["pdf_layout"]["status"],"error")
        # Baseline text stays searchable on an unchanged optional retry failure.
        retry=self.lib.scan([self.pdf],pdf_layout_jar=bad)
        self.assertEqual(retry["layout_errors"],1)
        self.assertEqual(self.lib.search("Apples")[0]["id"],identity)
        self.pdf.write_bytes(b"bad pdf")
        changed=self.lib.scan([self.pdf],pdf_layout_jar=self.jar)
        self.assertEqual(changed["errors"],1)
        self.assertEqual(self.lib.search("Apples"),[])
        errored=self.lib.get_document(identity)
        self.assertEqual(errored["status"],"error")

    def test_bounded_timeout_and_cancellation_cleanup(self):
        started=[]
        real=subprocess.Popen
        def track(*args,**kwargs):
            proc=real(*args,**kwargs);started.append(proc);return proc
        with patch.object(p.subprocess,"Popen",side_effect=track), patch.object(p,"TIMEOUT",0):
            with self.assertRaises(p.LayoutError):
                p.extract_layout(self.pdf,self.jar,self.lib.workspace,2,self.sha,lambda:None)
        self.assertTrue(started and all(x.poll() is not None for x in started))
        started.clear()
        def cancel():
            if started:raise Cancelled()
        with patch.object(p.subprocess,"Popen",side_effect=track):
            with self.assertRaises(Cancelled):
                p.extract_layout(self.pdf,self.jar,self.lib.workspace,2,self.sha,cancel)
        self.assertTrue(started and all(x.poll() is not None for x in started))
        self.assertFalse(list(self.lib.workspace.glob(".pdf-layout-*")))

    def test_namespace_missing_and_windows_fail_closed(self):
        real = p.shutil.which
        with patch.object(p.shutil, "which", side_effect=lambda name: None if name=="unshare" else real(name)), patch.object(p.subprocess,"Popen") as launch:
            with self.assertRaisesRegex(p.LayoutError,"isolated"):
                p.extract_layout(self.pdf,self.jar,self.lib.workspace,2,self.sha,lambda:None)
            launch.assert_not_called()
        with patch.object(p.sys,"platform","win32"), patch.object(p.subprocess,"Popen") as launch:
            with self.assertRaisesRegex(p.LayoutError,"not qualified"):
                p.extract_layout(self.pdf,self.jar,self.lib.workspace,2,self.sha,lambda:None)
            launch.assert_not_called()

    def test_layout_compare_and_swap_refuses_superseded_record(self):
        self.lib.scan([self.pdf])
        identity=self.lib.search("Apples")[0]["id"]
        expected=self.lib.conn.execute("SELECT canonical_json FROM documents WHERE id=?", (identity,)).fetchone()[0]
        newer=p.provenance("error",reason="newer")
        with Library(self.lib.workspace) as other:
            self.assertEqual(other._save_layout_only(identity,expected,newer),(True,True))
        self.assertEqual(self.lib._save_layout_only(identity,expected,p.provenance("error",reason="older")),(False,True))
        self.assertEqual(self.lib.get_document(identity)["metadata"]["pdf_layout"]["reason"],"newer")
        self.assertEqual(self.lib.search("Apples")[0]["id"],identity)

    def _new_source(self):
        from reportlab.pdfgen.canvas import Canvas
        c=Canvas(str(self.pdf),pagesize=(612,792),invariant=1)
        c.drawString(72,600,"Bananas independent replacement")
        c.showPage();c.save()

    def test_changed_during_optional_preserves_newer_independent_rescan(self):
        for provider_throws in (True,False):
            # Give each interleave a fresh source/library identity.
            if not provider_throws:
                self.pdf = self.root/"second.pdf"
                self._new_source()
                initial_query="Bananas"
                replacement_query="Cherries"
            else:
                initial_query="Apples"
                replacement_query="Bananas"
            self.lib.scan([self.pdf])
            identity=next(x["id"] for x in self.lib.search(initial_query) if Path(x["path"])==self.pdf)
            observed={}
            def interleave(*args,**kwargs):
                if not provider_throws:
                    from reportlab.pdfgen.canvas import Canvas
                    c=Canvas(str(self.pdf),pagesize=(612,792),invariant=1)
                    c.drawString(72,600,"Cherries independent replacement")
                    c.showPage();c.save()
                else:
                    self._new_source()
                with Library(self.lib.workspace) as other:
                    self.assertEqual(other.scan([self.pdf])["indexed"],1)
                    # Model the winning independent worker's alternate update.
                    expected=other.conn.execute("SELECT canonical_json FROM documents WHERE id=?",(identity,)).fetchone()[0]
                    self.assertEqual(other._save_layout_only(identity,expected,p.provenance("error",reason="newer alternate")),(True,True))
                    observed["record"]=other.get_document(identity)
                    observed["mirror"]=other._record_path(identity).read_bytes()
                    observed["fts"]=list(map(tuple,other.conn.execute("SELECT rowid,* FROM sections_fts WHERE doc_id=?",(identity,))))
                if provider_throws:
                    raise p.LayoutError("original provider failed")
                return p.provenance("ok",page_count=1,blocks=[])
            with patch.object(p,"extract_layout",side_effect=interleave):
                got=self.lib.scan([self.pdf],pdf_layout_jar=self.jar)
            self.assertGreaterEqual(got["layout_errors"],1)
            self.assertEqual(self.lib.get_document(identity),observed["record"])
            self.assertEqual(self.lib._record_path(identity).read_bytes(),observed["mirror"])
            self.assertEqual(list(map(tuple,self.lib.conn.execute("SELECT rowid,* FROM sections_fts WHERE doc_id=?",(identity,)))),observed["fts"])
            self.assertTrue(any(x["id"]==identity for x in self.lib.search(replacement_query)))

    def test_changed_bytes_same_stat_without_rescan_are_suppressed(self):
        self.lib.scan([self.pdf])
        identity=self.lib.search("Apples")[0]["id"]
        st=self.pdf.stat(); before=self.pdf.read_bytes()
        def interleave(*args,**kwargs):
            modified=before[:-1]+bytes([before[-1]^1])
            self.pdf.write_bytes(modified)
            os.utime(self.pdf,ns=(st.st_atime_ns,st.st_mtime_ns))
            self.assertEqual(self.pdf.stat().st_size,st.st_size)
            self.assertEqual(self.pdf.stat().st_mtime_ns,st.st_mtime_ns)
            return p.provenance("ok",page_count=2,blocks=[])
        with patch.object(p,"extract_layout",side_effect=interleave):
            got=self.lib.scan([self.pdf],pdf_layout_jar=self.jar)
        self.assertGreaterEqual(got["layout_errors"],1)
        self.assertEqual(self.lib.search("Apples"),[])
        stale=self.lib.get_document(identity)
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["source"]["sha256"],self.sha)
        self.assertTrue(json.loads(self.lib._record_path(identity).read_bytes())["stale"])

    def test_cleanup_timeout_normalized_and_cancellation_preserved(self):
        from unittest.mock import Mock
        child=Mock(pid=123456789)
        child.poll.return_value=None
        # Synthetic fake PID only: patch group kill, never signal actual processes.
        for failure in (subprocess.TimeoutExpired("fake-child",5), OSError("fake-wait-error")):
            child.wait.side_effect=failure
            with patch.object(p.subprocess,"Popen",return_value=child),patch.object(p.os,"killpg"),patch.object(p,"TIMEOUT",0):
                with self.assertRaisesRegex(p.LayoutError,"termination could not be confirmed"):
                    p.extract_layout(self.pdf,self.jar,self.lib.workspace,2,self.sha,lambda:None)
        child.wait.side_effect=subprocess.TimeoutExpired("fake-child",5)
        started=False
        def run(*args,**kwargs):
            nonlocal started
            started=True
            return child
        def cancel():
            if started:
                raise Cancelled()
        with patch.object(p.subprocess,"Popen",side_effect=run),patch.object(p.os,"killpg"):
            with self.assertRaises(Cancelled) as ctx:
                p.extract_layout(self.pdf,self.jar,self.lib.workspace,2,self.sha,cancel)
        self.assertIn("termination could not be confirmed"," ".join(getattr(ctx.exception,"__notes__",[])))
        self.assertFalse(list(self.lib.workspace.glob(".pdf-layout-*")))

    def test_actual_cli(self):
        args=[sys.executable,"-m","indexary","--library",str(self.root/"cli-library"),"scan",str(self.pdf),str(self.txt),"--pdf-layout-jar",str(self.jar)]
        run=subprocess.run(args,capture_output=True,text=True,timeout=60)
        self.assertEqual(run.returncode,0,run.stderr+run.stdout)
        self.assertEqual(json.loads(run.stdout)["layout_updated"],1)
        repeat=subprocess.run(args,capture_output=True,text=True,timeout=60)
        self.assertEqual(repeat.returncode,0,repeat.stderr)
        self.assertEqual(json.loads(repeat.stdout)["skipped"],2)
