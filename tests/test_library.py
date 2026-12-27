import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from indexary.library import Library, _match_query, _worker_command, _extract, Cancelled

class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.docs = self.root / "documents"
        self.docs.mkdir()
        self.workspace = self.root / "library"
        self.lib = Library(self.workspace)
        self.addCleanup(self.lib.close)

    def write(self, name, text):
        p = self.docs / name
        p.write_text(text, encoding="utf-8")
        return p

    def test_originals_and_exact_json(self):
        p = self.write("invoice.txt", "Invoice for blue widgets\nTotal: 47")
        old = p.read_bytes()
        r = self.lib.scan([p])
        self.assertEqual(r["indexed"], 1)
        self.assertEqual(r["errors"], 0)
        doc = self.lib.list_documents()[0]
        record = self.lib.get_document(doc["id"])
        self.assertEqual(record["schema_version"], 1)
        self.assertEqual(record["source"]["sha256"], hashlib.sha256(old).hexdigest())
        self.assertEqual(record["source"]["name"], p.name)
        self.assertEqual(record["source"]["path"], str(p))
        sidecar = self.workspace / "records" / f"document-{doc['id']}.json"
        self.assertEqual(json.loads(sidecar.read_text("utf-8")), record)
        found = self.lib.search('"blue widgets"')
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["id"], doc["id"])
        self.assertIn("blue widgets", found[0]["text"])
        self.assertEqual(found[0]["locator"]["line_start"], 1)
        self.assertEqual(p.read_bytes(), old)
        dest = self.lib.export_json(doc["id"], self.root / "public.json")
        exported = json.loads(dest.read_text("utf-8"))
        self.assertNotIn("path", exported["source"])
        self.assertEqual(exported["metadata"], {})
        self.assertEqual(exported["sections"], record["sections"])
        with self.assertRaises(FileExistsError):
            self.lib.export_json(doc["id"], dest)
        full = self.lib.export_json(doc["id"], self.root / "private.json", include_path=True)
        self.assertEqual(json.loads(full.read_text("utf-8")), record)

    def test_incremental_same_size_same_mtime_and_stale(self):
        p = self.write("memo.md", "Alpha berry")
        self.lib.scan([p])
        doc_id = self.lib.list_documents()[0]["id"]
        self.assertEqual(self.lib.scan([p])["skipped"], 1)
        oldst = p.stat()
        p.write_text("Omega berry", encoding="utf-8")
        os.utime(p, ns=(oldst.st_atime_ns, oldst.st_mtime_ns))
        self.assertEqual(self.lib.scan([p])["indexed"], 1)
        self.assertFalse(self.lib.search("alpha"))
        self.assertEqual(self.lib.search("omega")[0]["id"], doc_id)
        p.write_text("Different length", encoding="utf-8")
        self.assertFalse(self.lib.search("omega"))  # stale result cannot be served
        self.assertTrue(self.lib.get_document(doc_id)["stale"])
        with self.assertRaises(ValueError):
            self.lib.export_json(doc_id, self.root / "stale.json")
        self.assertEqual(self.lib.scan([p])["indexed"], 1)
        self.assertTrue(self.lib.search("different"))
        p.unlink()
        self.assertTrue(self.lib.list_documents()[0]["stale"])
        self.assertFalse(self.lib.search("different"))

    def ranked_csv_fixture(self, count):
        stale = self.write("short.csv", "mintneedle\n" * count)
        live = self.write("long.csv", "header\n" + "mintneedle " + "unrelated " * 60 + "\n")
        original = (stale.read_bytes(), live.read_bytes())
        self.assertEqual(self.lib.scan([stale, live])["indexed"], 2)
        # Verify the rank premise against real FTS5, not insertion order.
        rows = self.lib.conn.execute("""
            SELECT d.name, bm25(sections_fts,0,1.5,1.0,2.0,0) AS rank
            FROM sections_fts f JOIN documents d ON d.id=f.doc_id
            WHERE sections_fts MATCH ? ORDER BY rank,d.id
        """, ('"mintneedle"',)).fetchall()
        self.assertEqual(len(rows), count + 1)
        self.assertEqual([row["name"] for row in rows], [stale.name] * count + [live.name])
        self.assertLess(rows[count-1]["rank"], rows[count]["rank"])
        return stale, live, original

    def assert_fresh_ranked_csv(self, moved, count, limit):
        stale, live, original = self.ranked_csv_fixture(count)
        if moved:
            source = stale.rename(stale.with_suffix(".moved"))
            expected = original[0]
        else:
            stale.write_text("changed,not previously indexed\n", encoding="utf-8")
            source = stale
            expected = source.read_bytes()
        report = self.lib.search_with_status("mintneedle", fmt="csv", limit=limit)
        self.assertTrue(report["complete"])
        self.assertEqual(report["stale_documents_detected"], 1)
        first = report["results"]
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["name"], live.name)
        self.assertEqual(first[0]["locator"], {"row":2,"line_start":2,"line_end":2})
        self.assertEqual(first, self.lib.search("mintneedle", fmt="csv", limit=limit))
        self.assertEqual(source.read_bytes(), expected)
        self.assertEqual(live.read_bytes(), original[1])
        self.assertTrue(next(row for row in self.lib.list_documents() if row["name"] == stale.name)["stale"])

    def test_first_search_moved_ranked_source(self):
        self.assert_fresh_ranked_csv(True, 6, 1)

    def test_first_search_changed_ranked_source(self):
        self.assert_fresh_ranked_csv(False, 6, 1)

    def test_gui_limit_first_search_moved_ranked_source(self):
        self.assert_fresh_ranked_csv(True, 1001, 200)

    def test_all_stale_ranked_sources(self):
        stale, live, originals = self.ranked_csv_fixture(6)
        first_moved = stale.rename(stale.with_suffix(".moved"))
        second_moved = live.rename(live.with_suffix(".moved"))
        self.assertFalse(self.lib.search("mintneedle", limit=1))
        self.assertFalse(self.lib.search("mintneedle", limit=1))
        self.assertEqual(first_moved.read_bytes(), originals[0])
        self.assertEqual(second_moved.read_bytes(), originals[1])

    def test_stale_search_recovery_budget_is_explicit(self):
        stale, live, originals = self.ranked_csv_fixture(6)
        moved = stale.rename(stale.with_suffix(".moved"))
        with patch("indexary.library.MAX_SEARCH_CANDIDATE_ROWS", 5):
            result = self.lib.search_with_status("mintneedle", limit=1)
        self.assertEqual(result, {"results": [], "complete": False,
                                  "candidate_rows_fetched": 5, "stale_documents_detected": 1})
        repeat = self.lib.search_with_status("mintneedle", limit=1)
        self.assertTrue(repeat["complete"])
        self.assertEqual(repeat["results"][0]["name"], live.name)
        self.assertEqual(moved.read_bytes(), originals[0])
        self.assertEqual(live.read_bytes(), originals[1])

    def test_stale_search_recovery_pass_limit_is_explicit(self):
        stale, live, _ = self.ranked_csv_fixture(6)
        stale.rename(stale.with_suffix(".moved"))
        with patch("indexary.library.MAX_SEARCH_QUERY_PASSES", 1):
            result = self.lib.search_with_status("mintneedle", limit=1)
        self.assertFalse(result["complete"])
        self.assertEqual(result["results"], [])
        self.assertEqual(result["stale_documents_detected"], 1)
        self.assertTrue(self.lib.search_with_status("mintneedle", limit=1)["complete"])

    def test_partial_results_keep_only_verified_passages(self):
        stale, live, _ = self.ranked_csv_fixture(2)
        stale.rename(stale.with_suffix(".moved"))
        with patch("indexary.library.MAX_SEARCH_CANDIDATE_ROWS", 3):
            result = self.lib.search_with_status("mintneedle", limit=5)
        self.assertFalse(result["complete"])
        self.assertEqual(result["candidate_rows_fetched"], 3)
        self.assertEqual([row["name"] for row in result["results"]], [live.name])
        self.assertEqual(result["results"][0]["locator"]["row"], 2)

    def test_empty_query_status_and_all_stale_exhaustion(self):
        stale, live, _ = self.ranked_csv_fixture(6)
        stale.rename(stale.with_suffix(".moved"))
        live.rename(live.with_suffix(".moved"))
        result = self.lib.search_with_status("mintneedle", limit=1)
        self.assertTrue(result["complete"])
        self.assertEqual(result["results"], [])
        self.assertEqual(result["stale_documents_detected"], 2)
        self.assertEqual(result["candidate_rows_fetched"], 6)
        self.assertTrue(self.lib.search_with_status("")["complete"])

    def test_stale_mark_cas_preserves_concurrently_reindexed_document(self):
        source = self.write("replace.csv", "mintneedle oldtext\n" * 6)
        self.assertEqual(self.lib.scan([source])["indexed"], 1)
        before = self.lib.list_documents()[0]
        replacement = "heading\nnew row\nmintneedle fresh replacement text\n"
        source.write_text(replacement, encoding="utf-8")
        original_mark = self.lib._mark_stale
        replayed = []

        def interleave(row, reason):
            # A real separate SQLite connection reindexes after the query
            # read the old revision, before its conditional stale update.
            self.assertEqual(row["sha256"], before["sha256"])
            with Library(self.workspace, reconcile=False) as writer:
                self.assertEqual(writer.scan([source])["indexed"], 1)
                now = writer.list_documents()[0]
                self.assertEqual(now["id"], before["id"])
                self.assertNotEqual(now["sha256"], before["sha256"])
                replayed.append(now["sha256"])
            original_mark(row, reason)

        with patch.object(self.lib, "_mark_stale", side_effect=interleave):
            report = self.lib.search_with_status("mintneedle", limit=1)
        self.assertEqual(len(replayed), 1)
        self.assertTrue(report["complete"])
        self.assertEqual(report["stale_documents_detected"], 1)
        self.assertEqual(len(report["results"]), 1)
        hit = report["results"][0]
        self.assertEqual(hit["id"], before["id"])
        self.assertEqual(hit["locator"], {"row":3,"line_start":3,"line_end":3})
        self.assertIn("fresh replacement text", hit["text"])
        self.assertNotIn("oldtext", hit["text"])
        self.assertFalse(self.lib.search("oldtext"))
        self.assertEqual(self.lib.list_documents()[0]["sha256"], replayed[0])
        self.assertFalse(self.lib.list_documents()[0]["stale"])
        self.assertEqual(source.read_text("utf-8"), replacement)
        record = self.lib.get_document(before["id"])
        self.assertFalse(record["stale"])
        self.assertEqual(record["source"]["sha256"], replayed[0])
        self.assertEqual(json.loads((self.workspace / "records" / f"document-{before['id']}.json").read_text("utf-8")), record)

    def test_refill_reranks_equal_score_passages_stably(self):
        stale = self.write("stale.csv", "mintneedle\n" * 8)
        live = self.write("live.csv", ("mintneedle " + "unrelated " * 30 + "\n") * 3)
        self.assertEqual(self.lib.scan([stale, live])["indexed"], 2)
        old_score = self.lib.conn.execute("""
            SELECT bm25(sections_fts,0,1.5,1.0,2.0,0) AS rank
            FROM sections_fts f JOIN documents d ON d.id=f.doc_id
            WHERE sections_fts MATCH ? AND d.name=? ORDER BY rank,d.id,f.rowid LIMIT 1
        """, ('"mintneedle"', live.name)).fetchone()["rank"]
        stale.rename(stale.with_suffix(".moved"))
        report = self.lib.search_with_status("mintneedle", limit=3)
        self.assertTrue(report["complete"])
        self.assertEqual(report["stale_documents_detected"], 1)
        hits = report["results"]
        self.assertEqual([hit["locator"]["row"] for hit in hits], [1,2,3])
        self.assertEqual(len({hit["score"] for hit in hits}), 1)
        self.assertNotEqual(hits[0]["score"], old_score)
        self.assertEqual(hits, self.lib.search("mintneedle", limit=3))

    def test_max_limit_reserves_fresh_rank_refetch_budget(self):
        stale, live, originals = self.ranked_csv_fixture(5001)
        moved = stale.rename(stale.with_suffix(".moved"))
        report = self.lib.search_with_status("mintneedle", limit=1000)
        self.assertTrue(report["complete"])
        self.assertLessEqual(report["candidate_rows_fetched"], 5000)
        self.assertEqual([hit["name"] for hit in report["results"]], [live.name])
        self.assertEqual(report["results"][0]["locator"]["row"], 2)
        self.assertEqual(report["results"], self.lib.search("mintneedle", limit=1000))
        self.assertEqual(moved.read_bytes(), originals[0])

    def test_duplicate_and_format_filter(self):
        p = self.write("one.txt", "same indexed phrase")
        q = self.write("two.md", "same indexed phrase")
        self.assertEqual(self.lib.scan([self.docs])["indexed"], 2)
        self.assertEqual(self.lib.scan([p, q, self.docs])["skipped"], 2)
        self.assertEqual([d["duplicate_count"] for d in self.lib.list_documents()], [1, 1])
        self.assertEqual(len(self.lib.search("indexed phrase", fmt=".md")), 1)
        self.assertEqual(len(self.lib.search("same", limit=1)), 1)
        self.assertEqual(len(self.lib.search("same", fmt="PDF")), 0)

    def test_literal_search_and_bounded_query(self):
        p = self.write("symbols.txt", "hello world quotes test or label")
        self.lib.scan([p])
        self.assertEqual(len(self.lib.search('"hello world"')), 1)
        self.assertEqual(len(self.lib.search("hello world")), 1)
        self.assertEqual(self.lib.search("hello OR missing"), [])
        self.assertEqual(self.lib.search("hello*"), self.lib.search("hello"))
        self.assertEqual(self.lib.search("))))"), [])
        self.assertEqual(self.lib.search('hello "'), self.lib.search("hello"))
        # No unquoted syntax reaches MATCH.
        self.assertTrue(_match_query("x OR y").startswith('"x" AND "OR"'))
        with self.assertRaises(ValueError):
            self.lib.search("a" * 1025)
        with self.assertRaises(ValueError):
            self.lib.search(" ".join(["a"] * 65))

    def test_cancel_and_remove_index_entry_only(self):
        p = self.write("a.txt", "keep me")
        self.assertTrue(self.lib.scan([p], cancel=lambda: True)["cancelled"])
        events = []
        self.lib.scan([p], progress=events.append)
        self.assertEqual(events[0]["event"], "start")
        self.assertEqual(events[-1]["event"], "complete")
        doc_id = self.lib.list_documents()[0]["id"]
        self.lib.remove_document(doc_id)
        self.assertEqual(p.read_text(), "keep me")
        self.assertFalse(self.lib.search("keep"))
        self.assertFalse(self.lib.list_documents())
        self.assertFalse((self.workspace / "records" / f"document-{doc_id}.json").exists())
        with self.assertRaises(KeyError):
            self.lib.get_document(doc_id)

    def test_sidecar_repair_after_interruption_and_tamper(self):
        p = self.write("recover.txt", "resilient index")
        with patch.object(self.lib, "_write_record", side_effect=OSError("fixture disk error")):
            r = self.lib.scan([p])
        self.assertEqual(r["mirror_errors"], 1)
        self.assertTrue(self.lib.search("resilient"))
        row = self.lib.list_documents()[0]
        self.assertTrue(row["sidecar_pending"])
        doc_id = row["id"]
        record_path = self.workspace / "records" / f"document-{doc_id}.json"
        self.assertFalse(record_path.exists())
        self.lib.close()
        with Library(self.workspace) as reopened:
            self.assertTrue(record_path.exists())
            self.assertEqual(json.loads(record_path.read_text("utf-8")), reopened.get_document(doc_id))
            self.assertFalse(reopened.list_documents()[0]["sidecar_pending"])
        record_path.write_text("bad mirror")
        with Library(self.workspace) as reopened:
            self.assertEqual(json.loads(record_path.read_text("utf-8")), reopened.get_document(doc_id))

    def test_corrupt_document_not_searchable(self):
        p = self.docs / "broken.pdf"
        p.write_bytes(b"Not a PDF")
        self.assertEqual(self.lib.scan([p])["errors"], 1)
        record = self.lib.get_document(self.lib.list_documents()[0]["id"])
        self.assertEqual(record["status"], "error")
        self.assertEqual(self.lib.search("broken"), [])
        self.assertEqual(p.read_bytes(), b"Not a PDF")

    def test_link_and_owned_workspace_skips(self):
        q = self.write("real.txt", "visible content")
        (self.workspace / "trap.txt").write_text("not searched")
        try:
            (self.docs / "alias.txt").symlink_to(q)
            (self.docs / "loop").symlink_to(self.docs, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink unavailable")
        self.assertEqual(self.lib.scan([self.root])["indexed"], 1)
        self.assertEqual(len(self.lib.list_documents()), 1)
        self.assertFalse(self.lib.search("not searched"))
        self.assertEqual(self.lib.scan([self.docs / "alias.txt"])["errors"], 1)

    def test_reject_foreign_database(self):
        external = self.root / "otherlib"
        external.mkdir()
        db = external / "indexary.sqlite3"
        conn = sqlite3.connect(db)
        try:
            conn.execute("CREATE TABLE unrelated(something)")
            conn.commit()
        finally:
            conn.close()
        before = db.read_bytes()
        with self.assertRaisesRegex(ValueError, "unrelated"):
            Library(external)
        self.assertEqual(db.read_bytes(), before)
        renamed = external / "foreign.sqlite3"
        db.rename(renamed)
        self.assertEqual(renamed.read_bytes(), before)

    def test_actual_worker_timeout_and_cancellation(self):
        p = self.write("limit.txt", "fixture")
        with patch("indexary.library.EXTRACT_TIMEOUT_SECONDS", 0):
            with self.assertRaises(TimeoutError):
                _extract(p, self.workspace, None)
        calls = [0]
        def cancel():
            calls[0] += 1
            return calls[0] > 1
        with self.assertRaises(Cancelled):
            _extract(p, self.workspace, cancel)
        self.assertEqual(p.read_text(), "fixture")

    def test_worker_command_source_and_frozen(self):
        p = self.write("fixture.txt", "contents")
        command, cwd = _worker_command(p)
        self.assertEqual(command, [sys.executable, "-m", "indexary.extract_worker", str(p)])
        self.assertTrue((Path(cwd) / "indexary" / "extract_worker.py").is_file())
        app = self.root / "portable"
        app.mkdir()
        (app / "worker").mkdir()
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(app / "Indexary.exe")):
            with self.assertRaisesRegex(ValueError, "missing or unsafe"):
                _worker_command(p)
            worker = app / "worker" / "IndexaryWorker.exe"
            worker.write_bytes(b"synthetic fixture; not executed")
            command, cwd = _worker_command(p)
            self.assertEqual(command, [str(worker), str(p)])
            self.assertEqual(cwd, str(app))
            worker.unlink()
            try:
                worker.symlink_to(p)
            except (OSError, NotImplementedError):
                return
            with self.assertRaisesRegex(ValueError, "missing or unsafe"):
                _worker_command(p)

    def test_cli_real_entrypoint(self):
        p = self.write("unicode.txt", "café query")
        base = [sys.executable, "-m", "indexary", "--library", str(self.workspace)]
        r = subprocess.run([*base, "scan", str(p)], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["indexed"], 1)
        r = subprocess.run([*base, "search", "café"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(json.loads(r.stdout)), 1)

if __name__ == "__main__":
    unittest.main()
