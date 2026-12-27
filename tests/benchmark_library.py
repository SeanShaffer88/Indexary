"""Reproducible synthetic index benchmark (not document-parser throughput).

Run from source root: python -m tests.benchmark_library (or PYTHONPATH=. python tests/benchmark_library.py).
Creates only a temporary synthetic corpus; no personal data or system scan.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import tempfile
import time
from pathlib import Path

from indexary.library import Library

def benchmark(count: int, sections_per_doc: int) -> dict:
    assert 1 <= count <= 10000 and 1 <= sections_per_doc <= 100
    with tempfile.TemporaryDirectory(prefix="indexary-benchmark-") as td:
        root = Path(td)
        docs = root / "corpus"
        docs.mkdir()
        started = time.perf_counter()
        with Library(root / "index") as lib:
            for i in range(count):
                path = docs / f"synthetic-{i:05}.txt"
                text = f"Synthetic record {i} common keyword"
                path.write_text(text, encoding="utf-8")
                sha = hashlib.sha256(path.read_bytes()).hexdigest()
                result = {"format": "txt", "status": "ok", "metadata": {}, "warnings": [],
                          "sections": [{"kind": "paragraph", "label": f"Section {j+1}",
                                        "locator": {"line_start": j+1, "line_end": j+1},
                                        "text": text + f" page {j+1} " + "red maple precision " * 30}
                                       for j in range(sections_per_doc)]}
                _, mirrored = lib._save(path, path.stat(), sha, result)
                assert mirrored
            seed_seconds = time.perf_counter() - started
            start = time.perf_counter()
            rows = lib.list_documents()
            list_seconds = time.perf_counter() - start
            assert len(rows) == count and not any(row["stale"] for row in rows)
            start = time.perf_counter()
            found = lib.search('"red maple"', limit=100)
            warm_seconds = time.perf_counter() - start
            assert len(found) == min(100, count*sections_per_doc)
        start = time.perf_counter()
        with Library(root / "index") as reopened:
            reopen_seconds = time.perf_counter() - start
            start = time.perf_counter()
            cold = reopened.search('"red maple"', limit=100)
            cold_seconds = time.perf_counter() - start
            assert len(cold) == len(found)
        return {"docs": count, "sections": count*sections_per_doc,
                "synthetic_seed_seconds": round(seed_seconds, 4),
                "list_seconds": round(list_seconds, 4),
                "first_search_seconds": round(warm_seconds, 4),
                "reopen_seconds": round(reopen_seconds, 4),
                "search_after_reopen_seconds": round(cold_seconds, 4),
                "hits_limit": len(found), "scope": "DB/sidecar seeding, metadata check, literal FTS search, reopen; extraction not benchmarked; temporary local synthetic corpus"}

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--documents", type=int, default=1200)
    p.add_argument("--sections", type=int, default=8)
    args = p.parse_args()
    print(json.dumps(benchmark(args.documents,args.sections), indent=2))
