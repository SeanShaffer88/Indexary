"""Headless checks for presentation, local-source guard, and latest-only reads."""
import queue
from pathlib import Path
import tempfile
import threading
import unittest

from indexary.gui import LatestLane
from indexary.gui_logic import (PALETTES, choose_preview, format_locator, format_name,
                               highlight_spans, one_line, readable_text, safe_open_target,
                               scan_summary, section_title, status_name)


def luminance(hex_color):
    vals = [int(hex_color[n:n+2], 16)/255 for n in (1,3,5)]
    linear = [v/12.92 if v<=0.04045 else ((v+0.055)/1.055)**2.4 for v in vals]
    return sum(v*c for v,c in zip(linear, (0.2126,0.7152,0.0722)))


def contrast(a,b):
    lo,hi=sorted((luminance(a),luminance(b)))
    return (hi+0.05)/(lo+0.05)


class GuiLogicTests(unittest.TestCase):
    def test_exact_locator_readability(self):
        self.assertEqual(format_locator({"page": 4}), "Page 4")
        self.assertEqual(format_locator({"slide": 9}), "Slide 9")
        self.assertEqual(format_locator({"sheet": "Inventory", "row": 23}), "Sheet Inventory · Row 23")
        self.assertEqual(format_locator({"table": 1, "row": 5}), "Table 1 · Row 5")
        self.assertEqual(format_locator({"start_line": 5, "end_line": 7}), "Lines 5–7")
        self.assertEqual(format_locator({"line_start": 1, "line_end": 1}), "Line 1")
        self.assertEqual(format_locator({"entry": "a.txt"}), "Entry a.txt")
        self.assertEqual(format_locator({}), "")
        self.assertEqual(format_locator(None), "")
        self.assertEqual(section_title({"label":"Page 3", "locator":{"page":3}}),"Page 3")

    def test_status_names_do_not_overclaim_extraction(self):
        self.assertEqual(status_name("needs_ocr"), "OCR needed")
        self.assertEqual(status_name("partial"), "Partial")
        self.assertEqual(status_name("ok", True), "Changed on disk")
        self.assertEqual(status_name("error"), "Error")
        self.assertEqual(format_name(".docx"), "Word")
        self.assertIn("Scan stopped", scan_summary({"cancelled":True,"indexed":2}))

    def test_plain_text_and_preview_limits(self):
        self.assertEqual(one_line("a\x00\n\tb"), "a b")
        self.assertIn("…",one_line("a"*100,20))
        self.assertEqual(readable_text("a\x00b"), "a�b")
        self.assertIn("full text", readable_text("test"*60,20))
        self.assertEqual(one_line("<script>"),"<script>")  # shown as inert text

    def test_match_offsets_literal_and_bounded(self):
        self.assertEqual(highlight_spans("One word, WORD. Other", "word"),[(4,8),(10,14)])
        self.assertEqual(highlight_spans("anything", "**.*"), [])
        self.assertEqual(highlight_spans("a a a a", "a", 2), [(0,1),(2,3)])
        self.assertEqual(highlight_spans("Straße 東京", "東京"),[(7,9)])

    def test_preview_selection_retains_exact_section_beyond_limit(self):
        sections=[{"kind":"page","label":f"Page {i}","locator":{"page":i},"text":f"body {i}"} for i in range(1,6)]
        chosen, selected,total=choose_preview(sections, sections[-1], limit=3)
        self.assertEqual(total,5)
        self.assertEqual(len(chosen),3)
        self.assertEqual(chosen[selected], sections[-1])
        self.assertEqual(chosen[0],sections[0])
        chosen, selected, total = choose_preview(sections, {"label":"Page 4", "locator":{"page":4}, "text":"body"},limit=3)
        self.assertEqual(chosen[selected]["text"], "body")
        self.assertEqual(chosen[selected]["locator"],{"page":4})
        self.assertEqual(choose_preview([],None),([],None,0))

    def test_open_guard(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d).resolve()
            p=root/"document.pdf"
            p.write_bytes(b"%PDF-test")
            self.assertEqual(safe_open_target(p), p)
            self.assertEqual(safe_open_target(p, containing_folder=True),root)
            for filename in ("demo.xlsx","danger.exe","link.lnk","x.html","archive.zip","formula.csv"):
                f=root/filename
                f.write_text("fixture")
                with self.assertRaises(ValueError):
                    safe_open_target(f)
                self.assertEqual(safe_open_target(f,containing_folder=True),root)
            with self.assertRaises((ValueError,OSError)):
                safe_open_target(root/"missing.pdf")
            with self.assertRaises(ValueError):
                safe_open_target(root)
            with self.assertRaises(ValueError):
                safe_open_target("relative.pdf")
            with self.assertRaises(ValueError):
                safe_open_target("//server/share/file.pdf")
            with self.assertRaises(ValueError):
                safe_open_target("a\x00b.pdf")
            symlink=root/"linked.pdf"
            try:
                symlink.symlink_to(p)
            except (OSError,NotImplementedError):
                return
            with self.assertRaises(ValueError):
                safe_open_target(symlink)
            folder=root/"sub"
            folder.mkdir()
            (folder/"t.pdf").write_bytes(b"fixture")
            ldir=root/"linked-directory"
            ldir.symlink_to(folder,target_is_directory=True)
            with self.assertRaises(ValueError):
                safe_open_target(ldir/"t.pdf")

    def test_palettes_have_readable_critical_colors(self):
        for name,p in PALETTES.items():
            for fg,bg in (("text","panel"),("text","bg"),("text","field"),("muted","panel"),
                          ("accent","bg"),("selected_text","selected"),("hit_text","hit")):
                self.assertGreaterEqual(contrast(p[fg],p[bg]),4.5,(name,fg,bg))
        self.assertEqual(PALETTES["AMOLED"]["bg"],"#000000")
        self.assertEqual(PALETTES["AMOLED"]["field"],"#000000")

    def test_latest_lane_removes_obsolete_pending_work(self):
        out=queue.Queue()
        lane=LatestLane(out,"synthetic latest-only test")
        began=threading.Event()
        release=threading.Event()
        def first():
            began.set()
            if not release.wait(2):
                raise RuntimeError("timed out")
            return "first"
        try:
            lane.submit("query",1,first)
            self.assertTrue(began.wait(2))
            lane.submit("query",2,lambda:"obsolete")
            lane.submit("query",3,lambda:"latest")
            release.set()
            self.assertEqual(out.get(timeout=2),("query",1,"first",None))
            self.assertEqual(out.get(timeout=2),("query",3,"latest",None))
            self.assertTrue(out.empty())
        finally:
            release.set()
            lane.close()

    def test_latest_lane_delivers_errors_without_main_thread(self):
        out=queue.Queue()
        lane=LatestLane(out,"synthetic error test")
        try:
            def bad():
                raise ValueError("fixture")
            lane.submit("detail",2,bad)
            self.assertEqual(out.get(timeout=2),("detail",2,None,"fixture"))
        finally:
            lane.close()


if __name__ == "__main__":
    unittest.main()
