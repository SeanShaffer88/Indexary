"""Read-only document ingestion, private JSON records and a transactional FTS index."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from .extractors import MAX_INPUT_BYTES, SUPPORTED_EXTENSIONS
from . import pdf_layout

SCHEMA_VERSION = 1
MAX_FILE_BYTES = MAX_INPUT_BYTES
APPLICATION_ID = 0x494E4458  # ASCII INDX
MAX_RECORD_BYTES = 32 * 1024 * 1024
EXTRACT_TIMEOUT_SECONDS = 45
MAX_SCAN_FILES = 100_000
# FTS candidates are passages, not documents. Bound both fetched rows and
# repeated rank queries after stale-document removal, even at a small limit.
MAX_SEARCH_CANDIDATE_ROWS = 5000
MAX_SEARCH_QUERY_PASSES = 32
MAX_SEARCH_BATCH_ROWS = 2500  # reserve half the total budget for recovery
STAT_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
STATUSES = {"ok", "partial", "needs_ocr", "unsupported", "error"}


class Cancelled(Exception):
    """The current operation was cancelled before its transaction."""


def default_workspace() -> Path:
    """Return the app-owned private library location, without scanning it."""
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData/Local")) / "Indexary" / "Library"
    return Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local/share")) / "indexary" / "library"


def _absolute(value: os.PathLike | str) -> Path:
    path = Path(os.path.abspath(os.path.expanduser(os.fspath(value))))
    if os.name == "nt":
        # Re-admit source paths, including previously indexed drive letters,
        # without probing path components. DRIVE_FIXED alone is insufficient:
        # DOS aliases and redirectors can report that category too.
        from .ocr import _ordinary_local_path, _drive_is_local
        if not _ordinary_local_path(path) or not _drive_is_local(path.anchor):
            raise ValueError("Only ordinary local disk-volume paths are supported; network drives and DOS aliases are refused")
    return path


def _key(path: Path) -> str:
    return os.path.normcase(str(path))


def _inside(path: Path, parent: Path) -> bool:
    try:
        return os.path.commonpath([_key(path), _key(parent)]) == _key(parent)
    except ValueError:  # Different Windows drives.
        return False


def _reparse(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & STAT_REPARSE)


def _safe_stat(path: Path) -> os.stat_result:
    """Reject symbolic links and Windows junctions, including ancestors."""
    for component in reversed(path.parents):
        if _reparse(component.lstat()):
            raise ValueError("Symbolic link or reparse-point ancestor refused")
    st = path.lstat()
    if _reparse(st):
        raise ValueError("Symbolic link or reparse point refused")
    return st


def _signature(st: os.stat_result) -> tuple[int, int, int, int]:
    return (st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino)


def _safe_workspace(path: Path) -> None:
    for component in [*reversed(path.parents), path]:
        if component.exists() or component.is_symlink():
            st = component.lstat()
            if _reparse(st) or not stat.S_ISDIR(st.st_mode):
                raise ValueError("Library location cannot traverse links or non-directories")
        else:
            component.mkdir(mode=0o700)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def ocr_revision(record: dict) -> str:
    """Opaque exact canonical revision token for an explicitly reviewed OCR action."""
    return hashlib.sha256(_json(record).encode("utf-8")).hexdigest()


def _cancelled(cancel: Callable[[], bool] | None) -> None:
    if cancel is not None and cancel():
        raise Cancelled


def _digest(path: Path, expected: os.stat_result, cancel: Callable[[], bool] | None) -> str:
    if expected.st_size > MAX_FILE_BYTES:
        raise ValueError(f"File exceeds {MAX_FILE_BYTES // (1024 * 1024)} MiB indexing limit")
    h = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as f:
        if _signature(os.fstat(f.fileno())) != _signature(expected):
            raise ValueError("Source changed before hashing")
        total = 0
        while chunk := f.read(1024 * 1024):
            _cancelled(cancel)
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise ValueError("Source grew beyond indexing limit")
            h.update(chunk)
        if _signature(os.fstat(f.fileno())) != _signature(expected):
            raise ValueError("Source changed during hashing")
    return h.hexdigest()


def _worker_command(path: Path) -> tuple[list[str], str]:
    """Use only the packaged sibling worker or our known Python module."""
    if getattr(sys, "frozen", False):
        app_dir = Path(sys.executable).absolute().parent
        worker = app_dir / "worker" / "IndexaryWorker.exe"
        try:
            st = _safe_stat(worker)
        except (OSError, ValueError) as e:
            raise ValueError("Packaged Indexary worker is missing or unsafe") from e
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Packaged Indexary worker is not an ordinary file")
        return [str(worker), str(path)], str(app_dir)
    return [sys.executable, "-m", "indexary.extract_worker", str(path)], str(Path(__file__).resolve().parent.parent)


def _extract(path: Path, workspace: Path, cancel: Callable[[], bool] | None) -> dict:
    """Separate the parser from the UI/index process. Never execute the document."""
    _cancelled(cancel)
    command, cwd = _worker_command(path)
    with tempfile.TemporaryFile(mode="w+b", dir=workspace) as output:
        proc = subprocess.Popen(
            command,
            cwd=cwd,
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
            shell=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            deadline = time.monotonic() + EXTRACT_TIMEOUT_SECONDS
            while proc.poll() is None:
                _cancelled(cancel)
                if time.monotonic() >= deadline:
                    raise TimeoutError("Document extraction timed out")
                if os.fstat(output.fileno()).st_size > MAX_RECORD_BYTES:
                    raise ValueError("Extractor output exceeded limit")
                time.sleep(0.05)
            if proc.returncode != 0:
                raise ValueError("Document extractor failed or exceeded resource limits")
            output.seek(0)
            raw = output.read(MAX_RECORD_BYTES + 1)
            if len(raw) > MAX_RECORD_BYTES:
                raise ValueError("Extractor output exceeded limit")
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError("Invalid extractor response")
            return result
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def _match_query(query: str) -> str:
    """Quote every literal term/phrase. Never expose SQLite's raw FTS grammar."""
    if len(query) > 1024:
        raise ValueError("Search query exceeds 1,024 characters")
    pieces = []
    # Treat balanced double quotes as phrases; unmatched quotes are literal punctuation.
    for match in re.finditer(r'"([^"]+)"|(\S+)', query):
        part = (match.group(1) or match.group(2)).strip()
        if any(c.isalnum() for c in part):
            pieces.append('"' + part.replace('"', '""') + '"')
    if len(pieces) > 64:
        raise ValueError("Search query exceeds 64 terms")
    return " AND ".join(pieces)


def _clean_result(raw: dict, suffix: str) -> dict:
    status = raw.get("status")
    if status not in STATUSES:
        raise ValueError("Invalid document extraction status")
    sections = raw.get("sections")
    if not isinstance(sections, list) or len(sections) > 100_000:
        raise ValueError("Invalid document sections")
    cleaned = []
    for section in sections:
        if not isinstance(section, dict) or not isinstance(section.get("text"), str) or not isinstance(section.get("locator"), dict):
            raise ValueError("Invalid section record")
        cleaned.append({"kind": str(section.get("kind", "text")), "label": str(section.get("label", "")),
                        "locator": section["locator"], "text": section["text"]})
    warnings = raw.get("warnings", [])
    metadata = raw.get("metadata", {})
    if not isinstance(metadata, dict) or not isinstance(warnings, list):
        raise ValueError("Invalid document metadata")
    return {"format": suffix, "status": status, "metadata": metadata,
            "sections": cleaned, "warnings": [str(w)[:1000] for w in warnings[:1000]]}


class Library:
    """Each thread should open its own Library instance for one app-owned workspace."""

    def __init__(self, workspace: Path, *, reconcile: bool = True):
        self.workspace = _absolute(workspace)
        _safe_workspace(self.workspace)
        self.records = self.workspace / "records"
        _safe_workspace(self.records)
        self.database = self.workspace / "indexary.sqlite3"
        for p in [self.database, Path(str(self.database) + "-wal"), Path(str(self.database) + "-shm")]:
            if p.exists() or p.is_symlink():
                st = _safe_stat(p)
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError("Index database path is not an ordinary file")
        self.conn = sqlite3.connect(self.database, timeout=10)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA busy_timeout=10000")
            version = self.conn.execute("PRAGMA user_version").fetchone()[0]
            app_id = self.conn.execute("PRAGMA application_id").fetchone()[0]
            schema = self.conn.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchone()
            if app_id != APPLICATION_ID and (app_id or version or schema):
                raise ValueError("Workspace already contains an unrelated SQLite database")
            if version not in (0, SCHEMA_VERSION):
                raise ValueError(f"Unsupported library schema {version}")
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA secure_delete=ON")
            self.conn.execute(f"PRAGMA application_id={APPLICATION_ID}")
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS documents(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path_key TEXT NOT NULL UNIQUE,
                    path TEXT NOT NULL,
                    name TEXT NOT NULL,
                    format TEXT NOT NULL,
                    status TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    section_count INTEGER NOT NULL,
                    canonical_json TEXT NOT NULL,
                    stale_reason TEXT NOT NULL DEFAULT '',
                    sidecar_dirty INTEGER NOT NULL DEFAULT 1,
                    mirror_size INTEGER NOT NULL DEFAULT -1,
                    mirror_mtime_ns INTEGER NOT NULL DEFAULT -1
                );
                CREATE INDEX IF NOT EXISTS documents_hash ON documents(sha256);
                CREATE VIRTUAL TABLE IF NOT EXISTS sections_fts USING fts5(
                    doc_id UNINDEXED, label, text, name, locator UNINDEXED,
                    tokenize='unicode61'
                );
            """)
            # Backward-compatible recovery for earlier same-schema development snapshots.
            names = {r[1] for r in self.conn.execute("PRAGMA table_info(documents)")}
            for column in ("mirror_size", "mirror_mtime_ns"):
                if column not in names:
                    self.conn.execute(f"ALTER TABLE documents ADD COLUMN {column} INTEGER NOT NULL DEFAULT -1")
            self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self.conn.commit()
            if reconcile:
                self._reconcile()
        except Exception:
            self.conn.close()
            raise
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        if not self.closed:
            self.conn.close()
            self.closed = True

    def _record_path(self, doc_id: int) -> Path:
        return self.records / f"document-{int(doc_id)}.json"

    def _write_record(self, doc_id: int, canonical: str) -> None:
        """The DB is authoritative; record replacement is atomic in its own directory."""
        _safe_stat(self.records)
        dest = self._record_path(doc_id)
        if dest.exists() or dest.is_symlink():
            st = _safe_stat(dest)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("Managed record path is not an ordinary file")
        fd, temporary = tempfile.mkstemp(prefix=".indexary-", suffix=".tmp", dir=self.records)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(canonical)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, dest)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _reconcile(self) -> None:
        """Rebuild missing/different owned mirrors; never remove unrecognized files."""
        last_id = 0
        while True:
            rows = self.conn.execute("SELECT id, sidecar_dirty, mirror_size, mirror_mtime_ns FROM documents WHERE id>? ORDER BY id LIMIT 256", (last_id,)).fetchall()
            if not rows:
                break
            last_id = rows[-1]["id"]
            for row in rows:
                p = self._record_path(row["id"])
                if not row["sidecar_dirty"]:
                    try:
                        st = _safe_stat(p)
                        if stat.S_ISREG(st.st_mode) and (st.st_size, st.st_mtime_ns) == (row["mirror_size"], row["mirror_mtime_ns"]):
                            continue
                    except (OSError, ValueError):
                        pass
                current = self.conn.execute("SELECT canonical_json FROM documents WHERE id=?", (row["id"],)).fetchone()
                if current:
                    self._mirror(row["id"], current[0], check=True)

    def _mirror(self, doc_id: int, canonical: str, check: bool = False) -> bool:
        # Serialize mirror writes against other Library connections. A stale
        # caller must not overwrite the mirror of a newer index transaction.
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            current = self.conn.execute("SELECT canonical_json FROM documents WHERE id=?", (doc_id,)).fetchone()
            if not current or current[0] != canonical:
                self.conn.rollback()
                return True
            p = self._record_path(doc_id)
            same = False
            if check and p.exists():
                st = _safe_stat(p)
                same = (stat.S_ISREG(st.st_mode) and st.st_size <= MAX_RECORD_BYTES + 1
                        and p.read_text("utf-8").rstrip("\n") == canonical)
            if not same:
                self._write_record(doc_id, canonical)
            st = _safe_stat(p)
            self.conn.execute("UPDATE documents SET sidecar_dirty=0,mirror_size=?,mirror_mtime_ns=? WHERE id=?",
                              (st.st_size, st.st_mtime_ns, doc_id))
            self.conn.commit()
            return True
        except (OSError, ValueError):
            self.conn.rollback()
            with self.conn:
                self.conn.execute("UPDATE documents SET sidecar_dirty=1 WHERE id=? AND canonical_json=?", (doc_id, canonical))
            return False
        except Exception:
            self.conn.rollback()
            raise

    def _save(self, path: Path, st: os.stat_result, sha: str, result: dict) -> tuple[int, bool]:
        # Transaction spans old FTS delete, canonical upsert and new FTS replacement.
        with self.conn:
            self.conn.execute("""
                  INSERT INTO documents(path_key,path,name,format,status,sha256,size_bytes,mtime_ns,section_count,canonical_json)
                  VALUES(?,?,?,?,?,?,?,?,?,'{}')
                  ON CONFLICT(path_key) DO UPDATE SET path=excluded.path,name=excluded.name,format=excluded.format,
                    status=excluded.status,sha256=excluded.sha256,size_bytes=excluded.size_bytes,mtime_ns=excluded.mtime_ns,
                    section_count=excluded.section_count,stale_reason='',sidecar_dirty=1
                """, (_key(path), str(path), path.name, result["format"], result["status"], sha, st.st_size, st.st_mtime_ns,
                      len(result["sections"])))
            doc_id = self.conn.execute("SELECT id FROM documents WHERE path_key=?", (_key(path),)).fetchone()[0]
            record = {"schema_version": SCHEMA_VERSION, "id": doc_id,
                      "source": {"path": str(path), "name": path.name, "sha256": sha,
                                 "size_bytes": st.st_size, "mtime_ns": st.st_mtime_ns},
                      **result, "stale": False, "stale_reason": ""}
            canonical = _json(record)
            if len(canonical.encode("utf-8")) > MAX_RECORD_BYTES:
                raise ValueError("Canonical record exceeded size limit")
            self.conn.execute("UPDATE documents SET canonical_json=? WHERE id=?", (canonical, doc_id))
            self.conn.execute("DELETE FROM sections_fts WHERE doc_id=?", (doc_id,))
            if result["status"] not in {"error", "unsupported"}:
                # Include filename in section searches; one title-only row for no content.
                sections = result["sections"] or [{"label": path.name, "locator": {}, "text": ""}]
                self.conn.executemany("INSERT INTO sections_fts(doc_id,label,text,name,locator) VALUES(?,?,?,?,?)",
                                      ((doc_id, s["label"], s["text"], path.name, _json(s["locator"])) for s in sections))
        return doc_id, self._mirror(doc_id, canonical)

    def _save_layout_only(self, doc_id: int, expected: str, alternate: dict) -> tuple[bool, bool]:
        """CAS against the exact baseline record; never rewrite search rows."""
        record = json.loads(expected)
        record["metadata"]["pdf_layout"] = alternate
        canonical = _json(record)
        if len(canonical.encode("utf-8")) > MAX_RECORD_BYTES:
            return False, True
        with self.conn:
            updated = self.conn.execute(
                "UPDATE documents SET canonical_json=?,sidecar_dirty=1 WHERE id=? AND canonical_json=? AND stale_reason=''",
                (canonical, doc_id, expected))
        if not updated.rowcount:
            # Another connection changed the record; never overwrite it.
            return False, True
        return True, self._mirror(doc_id, canonical)

    def _mark_layout_baseline_stale(self, baseline: sqlite3.Row) -> None:
        """Mark only the exact old content revision, not a newer independent scan."""
        reason = "Source changed during optional layout extraction; rescan required"
        # Serialize read/modify/write, and guard by the original baseline identity.
        # A metadata-only refresh of the same old bytes may be stale too, but a
        # newer changed-byte rescan must survive.
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT canonical_json FROM documents WHERE id=? AND sha256=? AND size_bytes=? AND mtime_ns=? AND stale_reason=''",
                (baseline["id"], baseline["sha256"], baseline["size_bytes"], baseline["mtime_ns"])).fetchone()
            if row is None:
                self.conn.rollback()
                return
            record = json.loads(row[0])
            record["stale"] = True
            record["stale_reason"] = reason
            canonical = _json(record)
            self.conn.execute("UPDATE documents SET stale_reason=?,canonical_json=?,sidecar_dirty=1 WHERE id=?",
                              (reason, canonical, baseline["id"]))
            self.conn.execute("DELETE FROM sections_fts WHERE doc_id=?", (baseline["id"],))
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise
        self._mirror(baseline["id"], canonical)

    def _mark_stale(self, row: sqlite3.Row, reason: str) -> None:
        if row["stale_reason"] == reason:
            return
        # Queries deliberately do not load canonical text for every result.
        # Re-read only a stale candidate, and guard against a concurrent rescan.
        original = self.conn.execute("SELECT canonical_json FROM documents WHERE id=? AND sha256=? AND size_bytes=? AND mtime_ns=?",
                                     (row["id"], row["sha256"], row["size_bytes"], row["mtime_ns"])).fetchone()
        if not original:
            return
        record = json.loads(original[0])
        record["stale"] = True
        record["stale_reason"] = reason
        canonical = _json(record)
        with self.conn:
            updated = self.conn.execute("UPDATE documents SET stale_reason=?,canonical_json=?,sidecar_dirty=1 WHERE id=? AND canonical_json=?",
                              (reason, canonical, row["id"], original[0]))
            if updated.rowcount:
                self.conn.execute("DELETE FROM sections_fts WHERE doc_id=?", (row["id"],))
        if updated.rowcount:
            self._mirror(row["id"], canonical)

    def _check_stale(self, row: sqlite3.Row) -> bool:
        if row["stale_reason"]:
            return True
        try:
            # A previously indexed drive letter can be remapped after scan.
            # Reject UNC/mapped paths again before any stat of the stored path.
            st = _safe_stat(_absolute(row["path"]))
            if not stat.S_ISREG(st.st_mode) or (st.st_size, st.st_mtime_ns) != (row["size_bytes"], row["mtime_ns"]):
                raise ValueError("Source changed; rescan required")
        except FileNotFoundError:
            self._mark_stale(row, "Source missing; rescan required")
            return True
        except (OSError, ValueError):
            self._mark_stale(row, "Source changed or inaccessible; rescan required")
            return True
        return False

    def _walk(self, path: Path, rejected: Callable[[Path, str], None],
              cancel: Callable[[], bool] | None) -> Iterable[Path]:
        _cancelled(cancel)
        if _inside(path, self.workspace):
            return
        try:
            st = _safe_stat(path)
        except (OSError, ValueError) as e:
            rejected(path, str(e))
            return
        if stat.S_ISREG(st.st_mode):
            if path.suffix.lower() in SUPPORTED_EXTENSIONS:
                yield path
            else:
                rejected(path, "Unsupported document extension")
            return
        if not stat.S_ISDIR(st.st_mode):
            rejected(path, "Not an ordinary file or directory")
            return
        # Iterative traversal avoids recursion limits; never follow links.
        stack = [path]
        while stack:
            _cancelled(cancel)
            folder = stack.pop()
            try:
                # Check again when a queued folder is popped. This limits, but
                # cannot eliminate, concurrent filesystem replacement races.
                if not stat.S_ISDIR(_safe_stat(folder).st_mode):
                    rejected(folder, "Directory changed during scan")
                    continue
                with os.scandir(folder) as entries:
                    for entry in entries:
                        _cancelled(cancel)
                        p = Path(entry.path)
                        if _inside(p, self.workspace):
                            continue
                        try:
                            es = entry.stat(follow_symlinks=False)
                            if _reparse(es):
                                continue
                            if stat.S_ISDIR(es.st_mode):
                                stack.append(p)
                            elif stat.S_ISREG(es.st_mode) and p.suffix.lower() in SUPPORTED_EXTENSIONS:
                                yield p
                        except OSError as e:
                            rejected(p, str(e))
            except (OSError, ValueError) as e:
                rejected(folder, str(e))

    def scan(self, paths: Iterable[Path], progress: Callable[[dict], None] | None = None,
             cancel: Callable[[], bool] | None = None, *,
             pdf_layout_jar: Path | None = None, refresh_pdf_layout: bool = False) -> dict:
        if refresh_pdf_layout and pdf_layout_jar is None:
            raise ValueError("Layout refresh requires an explicit verified PDF layout JAR")
        if pdf_layout_jar is not None:
            pdf_layout_jar = _absolute(pdf_layout_jar)
        result = {"indexed": 0, "skipped": 0, "errors": 0, "missing": 0, "cancelled": False,
                  "scanned": 0, "total": None, "mirror_errors": 0, "layout_updated": 0,
                  "layout_errors": 0, "details": []}
        seen: set[str] = set()
        def emit(event: str, path: Path | None = None) -> None:
            if progress is not None:
                progress({k: v for k, v in result.items() if k != "details"} | {"event": event, "path": str(path) if path else ""})
        def reject(path: Path, reason: str) -> None:
            result["errors"] += 1
            if len(result["details"]) < 100:
                result["details"].append({"path": str(path), "error": reason[:500]})
            old = self.conn.execute("SELECT id,path,sha256,size_bytes,mtime_ns,stale_reason,status FROM documents WHERE path_key=?", (_key(path),)).fetchone()
            if old:
                self._check_stale(old)
            emit("error", path)
        emit("start")
        try:
            for candidate in paths:
                try:
                    root = _absolute(candidate)
                except (ValueError, OSError) as e:
                    reject(Path(candidate), str(e))
                    continue
                for path in self._walk(root, reject, cancel):
                    _cancelled(cancel)
                    key = _key(path)
                    if key in seen:
                        continue
                    if len(seen) >= MAX_SCAN_FILES:
                        reject(path, "Scan file limit reached; divide the selected folders into smaller batches")
                        result["cancelled"] = True
                        break
                    seen.add(key)
                    result["scanned"] += 1
                    st = None
                    sha = ""
                    layout_baseline = None
                    try:
                        st = _safe_stat(path)
                        if not stat.S_ISREG(st.st_mode):
                            raise ValueError("Not an ordinary file")
                        sha = _digest(path, st, cancel)
                        old = self.conn.execute("SELECT id,path,sha256,size_bytes,mtime_ns,stale_reason,status FROM documents WHERE path_key=?", (key,)).fetchone()
                        unchanged = bool(old and not old["stale_reason"] and old["sha256"] == sha and
                            old["size_bytes"] == st.st_size and old["mtime_ns"] == st.st_mtime_ns and old["status"] not in {"error", "unsupported"})
                        layout_requested = pdf_layout_jar is not None and path.suffix.lower() == ".pdf"
                        previous_layout = None
                        expected_canonical = None
                        if unchanged and layout_requested:
                            row = self.conn.execute(
                                "SELECT canonical_json FROM documents WHERE id=? AND sha256=? AND size_bytes=? AND mtime_ns=? AND stale_reason=''",
                                (old["id"], sha, st.st_size, st.st_mtime_ns)).fetchone()
                            if row is None:
                                result["layout_errors"] += 1
                                result["skipped"] += 1
                                emit("skipped", path)
                                continue
                            expected_canonical = row[0]
                            layout_baseline = old
                            parsed = _clean_result(json.loads(expected_canonical), "pdf")
                            previous_layout = parsed["metadata"].get("pdf_layout")
                        if unchanged and (not layout_requested or (pdf_layout.current(previous_layout) and not refresh_pdf_layout)):
                            result["skipped"] += 1
                            emit("skipped", path)
                            continue
                        if not unchanged:
                            parsed = _clean_result(_extract(path, self.workspace, cancel), path.suffix.lower().lstrip("."))
                        alternate = None
                        successful_layout = False
                        if layout_requested and parsed["status"] not in {"error", "unsupported"}:
                            try:
                                alternate = pdf_layout.extract_layout(path, pdf_layout_jar, self.workspace,
                                    parsed["metadata"].get("page_count"), sha, lambda: _cancelled(cancel))
                                if not pdf_layout.current(alternate):
                                    raise pdf_layout.LayoutError("Invalid layout provider provenance")
                                # Exclude the prior alternate when estimating the new record.
                                without_layout = {**parsed, "metadata": {k: v for k, v in parsed["metadata"].items() if k != "pdf_layout"}}
                                if len(_json(without_layout).encode("utf-8")) + len(_json(alternate).encode("utf-8")) > MAX_RECORD_BYTES - 4096:
                                    raise pdf_layout.LayoutError("Layout metadata exceeds canonical record allowance")
                                successful_layout = True
                            except Cancelled:
                                raise
                            except (OSError, ValueError, TimeoutError, subprocess.SubprocessError, RecursionError, OverflowError) as e:
                                failure = pdf_layout.provenance("error", reason=(
                                    str(e)[:300] if isinstance(e, pdf_layout.LayoutError) else "Layout runtime unavailable or response invalid"))
                                alternate = ({**previous_layout, "last_attempt": failure} if pdf_layout.current(previous_layout) else failure)
                                result["layout_errors"] += 1
                                if len(result["details"]) < 100:
                                    result["details"].append({"path": str(path), "layout_error": failure["reason"]})
                        _cancelled(cancel)
                        if _signature(_safe_stat(path)) != _signature(st) or _digest(path, st, cancel) != sha:
                            raise ValueError("Source changed during extraction")
                        if expected_canonical is not None and alternate is not None:
                            saved, mirrored = self._save_layout_only(old["id"], expected_canonical, alternate)
                            if not saved:
                                # Record too large or superseded concurrently. Preserve the
                                # existing basic document/search rather than converting it to error.
                                result["layout_errors"] += 1
                                result["skipped"] += 1
                                emit("skipped", path)
                                continue
                            doc_id = old["id"]
                        else:
                            if alternate is not None:
                                parsed["metadata"]["pdf_layout"] = alternate
                                if len(_json(parsed).encode("utf-8")) > MAX_RECORD_BYTES - 4096:
                                    parsed["metadata"].pop("pdf_layout")
                                    result["layout_errors"] += 1
                                    successful_layout = False
                            doc_id, mirrored = self._save(path, st, sha, parsed)
                        if successful_layout:
                            result["layout_updated"] += 1
                        result["mirror_errors"] += int(not mirrored)
                        if parsed["status"] in {"error", "unsupported"}:
                            result["errors"] += 1
                            if len(result["details"]) < 100:
                                result["details"].append({"path": str(path), "error": ("; ".join(parsed["warnings"]) or parsed["status"])[:500]})
                        else:
                            result["indexed"] += 1
                        emit("error" if parsed["status"] in {"error", "unsupported"} else "indexed", path)
                    except Cancelled:
                        raise
                    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError, json.JSONDecodeError) as e:
                        if layout_baseline is not None:
                            # An unchanged-file optional job must never replace the
                            # basic index with an error or invalidate an independent
                            # newer revision. Only stale the exact original bytes
                            # if source revalidation actually fails.
                            try:
                                stable_layout = (_signature(_safe_stat(path)) == _signature(st)
                                                 and _digest(path, st, cancel) == sha)
                            except (OSError, ValueError):
                                stable_layout = False
                            if not stable_layout:
                                self._mark_layout_baseline_stale(layout_baseline)
                            result["layout_errors"] += 1
                            if len(result["details"]) < 100:
                                result["details"].append({"path": str(path), "layout_error":
                                    "Source changed during optional layout; rescan required" if not stable_layout
                                    else "Optional layout could not be saved; basic index preserved"})
                            emit("layout_error", path)
                            continue
                        # Never retain searchable stale text when a changed document fails.
                        old = self.conn.execute("SELECT id,path,sha256,size_bytes,mtime_ns,stale_reason,status FROM documents WHERE path_key=?", (key,)).fetchone()
                        stable = False
                        try:
                            stable = bool(st and sha and _signature(_safe_stat(path)) == _signature(st))
                        except (OSError, ValueError):
                            pass
                        if stable:
                            try:
                                _, mirrored = self._save(path, st, sha, {"format": path.suffix.lower().lstrip("."),
                                    "status": "error", "metadata": {}, "sections": [], "warnings": [str(e).replace(str(path), path.name)[:500]]})
                                result["mirror_errors"] += int(not mirrored)
                            except (OSError, ValueError):
                                if old:
                                    self._mark_stale(old, "Extraction failed; rescan required")
                        elif old:
                            self._mark_stale(old, "Extraction failed or source changed; rescan required")
                        reject(path, str(e))
                if result["cancelled"]:
                    break
            # Missing/changed state is read-only and applies to known records, not new scanning.
            if not result["cancelled"]:
                for row in self.conn.execute("SELECT id,path,sha256,size_bytes,mtime_ns,stale_reason FROM documents WHERE stale_reason=''").fetchall():
                    _cancelled(cancel)
                    if self._check_stale(row) and not Path(row["path"]).exists():
                        result["missing"] += 1
        except Cancelled:
            result["cancelled"] = True
        result["total"] = result["scanned"]
        emit("cancelled" if result["cancelled"] else "complete")
        return result

    def search(self, query: str, fmt: str | None = None, limit: int = 100) -> list[dict]:
        """Compatibility API; callers needing completeness use search_with_status."""
        return self.search_with_status(query, fmt, limit)["results"]

    def search_with_status(self, query: str, fmt: str | None = None, limit: int = 100) -> dict:
        """Return fresh hits and whether the requested limit was satisfied.

        complete is False only when the bounded stale-recovery work ends without
        establishing the top requested number of hits or exhausting the query.
        It does not assert an exhaustive library scan or protect against files
        changing after their observed metadata was checked.
        candidate_rows_fetched counts actual retrieved passage rows, including
        repeated rows after a requery; stale_documents_detected counts distinct
        document IDs observed stale, not confirmed deletion (a rescan may win).
        """
        expression = _match_query(query.strip())
        response = {"results": [], "complete": True, "candidate_rows_fetched": 0,
                    "stale_documents_detected": 0}
        if not expression:
            return response
        limit = max(1, min(1000, int(limit)))
        fmt = fmt.lower().lstrip(".") if fmt else None
        params = [expression]
        clause = ""
        if fmt:
            clause = " AND d.format=?"
            params.append(fmt)
        statement = """
            SELECT d.id,d.name,d.path,d.format,d.status,d.sha256,d.size_bytes,d.mtime_ns,d.stale_reason, f.label AS result_label, substr(f.text,1,65536) AS result_text, length(f.text)>65536 AS text_truncated,
                   f.locator AS result_locator,
                   substr(snippet(sections_fts, 2, '', '', ' . ', 30),1,2048) AS result_snippet,
                   bm25(sections_fts, 0, 1.5, 1.0, 2.0, 0) AS rank
            FROM sections_fts f JOIN documents d ON d.id=f.doc_id
            WHERE sections_fts MATCH ? AND d.stale_reason=''
        """ + clause + " ORDER BY rank,d.id,f.rowid LIMIT ?"
        # Cache freshness per indexed revision, not just per document number.
        # A concurrent rescan may reuse the same id for changed content.
        checked: dict[tuple, bool] = {}
        stale_ids = set()
        response["complete"] = False
        for _ in range(MAX_SEARCH_QUERY_PASSES):
            allowance = min(limit * 5, MAX_SEARCH_BATCH_ROWS,
                            MAX_SEARCH_CANDIDATE_ROWS - response["candidate_rows_fetched"])
            if allowance <= 0:
                break
            rows = self.conn.execute(statement, [*params, allowance]).fetchall()
            response["candidate_rows_fetched"] += len(rows)
            results = []
            stale_in_batch = False
            for row in rows:
                doc_id = row["id"]
                revision = (doc_id, row["path"], row["sha256"], row["size_bytes"],
                            row["mtime_ns"], row["stale_reason"])
                if revision not in checked:
                    checked[revision] = self._check_stale(row)
                if checked[revision]:
                    stale_ids.add(doc_id)
                    stale_in_batch = True
                    continue
                results.append({"id": doc_id, "name": row["name"], "path": row["path"], "format": row["format"],
                                "label": row["result_label"], "snippet": row["result_snippet"],
                                "locator": json.loads(row["result_locator"]), "text": row["result_text"],
                                "score": row["rank"], "status": row["status"],
                                "text_truncated": bool(row["text_truncated"])})
                if len(results) >= limit:
                    break
            response["results"] = results
            response["stale_documents_detected"] = len(stale_ids)
            if not stale_in_batch:
                # Reaching the limit is sufficient. A short, stale-free batch
                # establishes exhaustiveness; a full budget-limited batch does not.
                response["complete"] = len(results) >= limit or len(rows) < allowance
                break
            # _check_stale purges all passages for a stale document, possibly
            # changing BM25 ranks for survivors. Requery from the beginning, not
            # OFFSET through the mutated result set. If allowance/passes run
            # out, retain only the checked live matches and signal incomplete.
        return response

    def list_documents(self) -> list[dict]:
        # Check known source metadata in bounded batches, then perform a grouped
        # duplicate query. Canonical JSON is loaded only for a stale record.
        last_id = 0
        while True:
            rows = self.conn.execute("SELECT id,path,sha256,size_bytes,mtime_ns,stale_reason FROM documents WHERE id>? ORDER BY id LIMIT 256", (last_id,)).fetchall()
            if not rows:
                break
            last_id = rows[-1]["id"]
            for row in rows:
                self._check_stale(row)
        results = []
        for row in self.conn.execute("""
            WITH counts AS (SELECT sha256, count(*) AS n FROM documents
                WHERE sha256<>'' AND stale_reason='' GROUP BY sha256)
            SELECT d.id,d.name,d.path,d.format,d.status,d.size_bytes,d.mtime_ns,d.sha256,
                   d.section_count,d.stale_reason,d.sidecar_dirty,coalesce(counts.n,0) AS duplicates
            FROM documents d LEFT JOIN counts USING(sha256)
            ORDER BY d.name COLLATE NOCASE,d.id
        """):
            stale = bool(row["stale_reason"])
            out = {k: row[k] for k in ("id", "name", "path", "format", "status", "size_bytes", "mtime_ns", "sha256", "section_count")}
            out.update({"stale": stale, "stale_reason": row["stale_reason"],
                        "duplicate_count": max(0, row["duplicates"] - int(not stale)),
                        "sidecar_pending": bool(row["sidecar_dirty"])})
            results.append(out)
        return results

    def get_document(self, doc_id: int) -> dict:
        row = self.conn.execute("SELECT id,path,sha256,size_bytes,mtime_ns,stale_reason FROM documents WHERE id=?", (int(doc_id),)).fetchone()
        if not row:
            raise KeyError(f"Document {doc_id} not found")
        self._check_stale(row)
        canonical = self.conn.execute("SELECT canonical_json FROM documents WHERE id=?", (int(doc_id),)).fetchone()[0]
        record = json.loads(canonical)
        if record.get("stale"):
            # Geometry is only meaningful for the exact indexed source bytes.
            # Preserve the owned historical receipt on disk, but do not present
            # its rectangles as a current page map.
            record.get("metadata", {}).pop("pdf_page_geometry", None)
        return record

    @staticmethod
    def _validate_ocr_addition(before: dict, after: dict, source_sha: str, supplemental_page: int | None = None) -> None:
        """Reject accidental replacement, duplicate pages, or unbounded provenance."""
        from .ocr_pdf import (MAX_PASS_PAGES, SUPPLEMENTAL_KIND, SUPPLEMENTAL_SCOPE,
                              SUPPLEMENTAL_SOURCE, supplemental_label, supplemental_pages)
        old_sections, new_sections = before["sections"], after["sections"]
        if new_sections[:len(old_sections)] != old_sections:
            raise ValueError("OCR attempted to replace indexed text")
        if after["warnings"][:len(before["warnings"])] != before["warnings"]:
            raise ValueError("OCR attempted to replace indexed warnings")
        old_meta, new_meta = before["metadata"], after["metadata"]
        page_key = "ocr_supplemental_pages" if supplemental_page is not None else "ocr_pages"
        complete_key = "ocr_supplemental_completed_pages" if supplemental_page is not None else "ocr_completed_pages"
        reserved = {page_key, complete_key}
        if ({k:v for k,v in old_meta.items() if k not in reserved}
                != {k:v for k,v in new_meta.items() if k not in reserved}):
            raise ValueError("OCR attempted to replace indexed metadata")
        allowed_status = {before["status"]} if supplemental_page is not None else {before["status"], "partial"}
        if after["status"] not in allowed_status:
            raise ValueError("OCR attempted an unsupported extraction status change")
        missing = set(old_meta.get("pages_without_text", []))
        if supplemental_page is not None:
            missing = set(supplemental_pages(before))
        prior = old_meta.get(complete_key, [])
        complete = new_meta.get(complete_key, [])
        provenance = old_meta.get(page_key, [])
        all_provenance = new_meta.get(page_key, [])
        if not all(isinstance(value, list) for value in (prior, complete, provenance, all_provenance)):
            raise ValueError("Invalid OCR completion metadata")
        if (complete[:len(prior)] != prior or all_provenance[:len(provenance)] != provenance
                or len(all_provenance) != len(complete) or len(provenance) != len(prior)):
            raise ValueError("OCR attempted to replace prior page provenance")
        pages = complete[len(prior):]
        if (len(pages) > MAX_PASS_PAGES or any(type(p) is not int for p in complete)
                or len(set(complete)) != len(complete)):
            raise ValueError("Invalid OCR page coverage")
        if supplemental_page is not None:
            if pages not in ([], [supplemental_page]) or not set(pages) <= missing:
                raise ValueError("OCR attempted a page outside the selected supplemental scope")
        elif not set(complete) <= missing:
            raise ValueError("Invalid OCR page coverage")
        occupied = {section["locator"].get("page") for section in old_sections
                    if section["text"].strip()}
        if supplemental_page is None and set(pages) & occupied:
            raise ValueError("OCR attempted to replace a native text page")
        expected_text_pages = []
        required = {"page", "status", "provider", "version", "language", "executable_sha256",
                    "model_sha256", "source_sha256", "renderer", "renderer_version", "truncated"}
        if supplemental_page is not None:
            required.add("scope")
        for page, receipt in zip(pages, all_provenance[len(provenance):]):
            if (not isinstance(receipt, dict) or set(receipt) != required or receipt["page"] != page
                    or receipt["status"] not in {"ok", "no_text"} or receipt["source_sha256"] != source_sha
                    or type(receipt["truncated"]) is not bool
                    or (supplemental_page is not None and receipt.get("scope") != SUPPLEMENTAL_SCOPE)
                    or (receipt["status"] == "no_text" and receipt["truncated"])):
                raise ValueError("Invalid OCR page provenance")
            for name in ("executable_sha256", "model_sha256", "source_sha256"):
                if not isinstance(receipt[name], str) or not re.fullmatch(r"[0-9a-fA-F]{64}", receipt[name]):
                    raise ValueError("Invalid OCR provider digest")
            for name in ("provider", "version", "language", "renderer"):
                if not isinstance(receipt[name], str) or not 0 < len(receipt[name]) <= 256:
                    raise ValueError("Invalid OCR provider provenance")
            renderer_version = receipt["renderer_version"]
            if renderer_version is not None and (not isinstance(renderer_version, str) or not 0 < len(renderer_version) <= 64):
                raise ValueError("Invalid OCR renderer version")
            if receipt["status"] == "ok":
                expected_text_pages.append(page)
        appended = new_sections[len(old_sections):]
        if [item["locator"].get("page") for item in appended] != expected_text_pages:
            raise ValueError("OCR sections do not match completed page provenance")
        for section in appended:
            kind, source = ((SUPPLEMENTAL_KIND, SUPPLEMENTAL_SOURCE)
                            if supplemental_page is not None else ("ocr_page", "ocr"))
            if (section["kind"] != kind or section["locator"] != {"page": section["locator"].get("page"), "source": source}
                    or (supplemental_page is not None and section["label"] != supplemental_label(supplemental_page))
                    or not section["text"].strip() or len(section["text"].encode("utf-8")) > 256*1024):
                raise ValueError("Invalid OCR text section")

    def enrich_pdf_ocr(self, doc_id: int, provider, *, cancel: Callable[[], bool] | None = None,
                       expected_revision: str | None = None, supplemental_page: int | None = None) -> dict:
        """Explicit, bounded OCR addition for one unchanged indexed PDF.

        OCR never replaces existing native text or other provider metadata.
        No database transaction is held during rendering or recognition.
        """
        from .ocr_pdf import enrich_pdf_ocr
        _cancelled(cancel)
        if supplemental_page is not None and (type(supplemental_page) is not int or supplemental_page <= 0
                                             or not expected_revision):
            raise ValueError("Supplemental OCR requires one explicit page and its approved document revision")
        row = self.conn.execute(
            "SELECT id,path,name,format,status,sha256,size_bytes,mtime_ns,stale_reason,canonical_json "
            "FROM documents WHERE id=?", (int(doc_id),)).fetchone()
        if row is None:
            raise KeyError(f"Document {doc_id} not found")
        if expected_revision is not None and expected_revision != hashlib.sha256(row["canonical_json"].encode("utf-8")).hexdigest():
            raise ValueError("Document index changed since OCR approval; review the current record and retry")
        if row["format"] != "pdf" or row["status"] not in {"ok", "partial", "needs_ocr"}:
            raise ValueError("OCR requires a successfully indexed PDF")
        if row["stale_reason"]:
            raise ValueError("Source changed or missing; rescan before OCR")
        path = Path(row["path"])
        original = json.loads(row["canonical_json"])

        def source_identity(expected=None):
            try:
                admitted = _absolute(path)
                # Windows OCR requires stricter local drive/component admission
                # than general indexing; apply it before hashing, not merely
                # when the renderer later opens the source. POSIX provider
                # remains unsupported (the renderer independently refuses it).
                if os.name == "nt":
                    from .ocr import _local_stat
                    st = _local_stat(admitted)
                else:
                    st = _safe_stat(admitted)
                if (not stat.S_ISREG(st.st_mode)
                    or (st.st_size, st.st_mtime_ns) != (row["size_bytes"], row["mtime_ns"])
                    or (expected is not None and _signature(st) != _signature(expected))
                    or _digest(path, st, cancel) != row["sha256"]):
                    raise ValueError("Source bytes changed")
                return st
            except (OSError, ValueError) as exc:
                # Preserve the indexed revision's content, but suppress its
                # stale search passages; conditional update protects a rescan.
                self._mark_stale(row, "Source changed or inaccessible during OCR; rescan required")
                raise ValueError("Source changed or inaccessible; rescan before OCR") from exc

        identity = source_identity()
        baseline = {key: original[key] for key in ("format", "status", "metadata", "sections", "warnings")}
        missing = baseline["metadata"].get("pages_without_text", [])
        completed = baseline["metadata"].get("ocr_completed_pages", [])
        if not isinstance(missing, list) or not isinstance(completed, list):
            raise ValueError("Invalid indexed OCR page coverage")
        if any(type(page) is not int or page <= 0 for page in missing + completed):
            raise ValueError("Invalid indexed OCR page numbers")
        if not set(completed) <= set(missing):
            raise ValueError("Invalid indexed OCR completion state")
        if supplemental_page is None and not set(missing) - set(completed):
            return original
        try:
            enriched = enrich_pdf_ocr(json.loads(_json(baseline)), path, row["sha256"], provider,
                                      workspace=self.workspace, cancel=cancel,
                                      **({"supplemental_page": supplemental_page} if supplemental_page is not None else {}))
        except (OSError, ValueError, TimeoutError):
            _cancelled(cancel)
            # No provider output was committed. A changed source, if observed,
            # still needs stale suppression even if OCR itself failed first.
            source_identity(identity)
            raise
        _cancelled(cancel)
        source_identity(identity)
        if not isinstance(enriched, dict):
            raise ValueError("Invalid OCR result")
        enriched = _clean_result(enriched, "pdf")
        self._validate_ocr_addition(baseline, enriched, row["sha256"], supplemental_page)
        if enriched == baseline:
            return original
        result = {**original, **enriched}
        canonical = _json(result)
        if len(canonical.encode("utf-8")) > MAX_RECORD_BYTES:
            raise ValueError("OCR would exceed canonical record size limit")
        _cancelled(cancel)
        with self.conn:
            updated = self.conn.execute(
                "UPDATE documents SET status=?,section_count=?,canonical_json=?,sidecar_dirty=1 "
                "WHERE id=? AND canonical_json=? AND stale_reason=''",
                (enriched["status"], len(enriched["sections"]), canonical, row["id"], row["canonical_json"]))
            if not updated.rowcount:
                raise ValueError("Document index changed during OCR; retry against the current record")
            # Cancellation here rolls back the complete transaction, including
            # any preceding update. Once committed, the pass is published.
            _cancelled(cancel)
            self.conn.execute("DELETE FROM sections_fts WHERE doc_id=?", (row["id"],))
            sections = enriched["sections"] or [{"label": row["name"], "locator": {}, "text": ""}]
            self.conn.executemany("INSERT INTO sections_fts(doc_id,label,text,name,locator) VALUES(?,?,?,?,?)",
                                  ((row["id"], s["label"], s["text"], row["name"], _json(s["locator"])) for s in sections))
            _cancelled(cancel)
        self._mirror(row["id"], canonical)
        return result

    def map_pdf_geometry(self, doc_id: int, page: int, *, expected_revision: str,
                         cancel: Callable[[], bool] | None = None) -> dict:
        """Explicit selected-page metadata CAS. No native text or FTS writes."""
        from .pdf_geometry import (MAP_KEY, MAX_MAP_BYTES, MAX_MAP_PAGES, geometry_page_available,
                                   map_pdf_page, validate_geometry)
        _cancelled(cancel)
        if os.name != "nt":
            raise ValueError("Local PDF geometry is qualified on Windows only.")
        if type(page) is not int or not expected_revision:
            raise ValueError("Page geometry requires an explicit page and approved document revision")
        row = self.conn.execute(
            "SELECT id,path,name,format,status,sha256,size_bytes,mtime_ns,stale_reason,canonical_json "
            "FROM documents WHERE id=?", (int(doc_id),)).fetchone()
        if row is None:
            raise KeyError(f"Document {doc_id} not found")
        expected = row["canonical_json"]
        if expected_revision != hashlib.sha256(expected.encode("utf-8")).hexdigest():
            raise ValueError("Document index changed since page-map approval; review and retry")
        record = json.loads(expected)
        if not geometry_page_available(record, page) or row["stale_reason"]:
            raise ValueError("Page map needs an indexed, current PDF page")
        path = Path(row["path"])

        def identity(prior=None):
            try:
                from .ocr import _local_stat
                st = _local_stat(_absolute(path))
                if ((st.st_size, st.st_mtime_ns) != (row["size_bytes"], row["mtime_ns"])
                        or (prior is not None and _signature(st) != _signature(prior))
                        or _digest(path, st, cancel) != row["sha256"]):
                    raise ValueError("Source bytes changed")
                return st
            except (OSError, ValueError) as exc:
                self._mark_stale(row, "Source changed or inaccessible during page mapping; rescan required")
                raise ValueError("Source changed or inaccessible; rescan before page mapping") from exc

        original_identity = identity()
        maps = record["metadata"].get(MAP_KEY, [])
        if not isinstance(maps, list) or len(maps) > MAX_MAP_PAGES:
            raise ValueError("Invalid stored page geometry metadata")
        stored = {}
        for value in maps:
            n = value.get("page") if isinstance(value, dict) else None
            if not geometry_page_available(record, n) or n in stored:
                raise ValueError("Invalid stored page geometry page")
            stored[n] = validate_geometry(value, n, row["sha256"])
        if len(_json(maps).encode("utf-8")) > MAX_MAP_BYTES:
            raise ValueError("Stored page geometry exceeds document map budget")
        if page in stored:
            # Revalidate source bytes even for a repeated cached map; ensure a
            # newer concurrent canonical record was not replaced or displayed.
            current = self.conn.execute("SELECT canonical_json,stale_reason FROM documents WHERE id=?", (row["id"],)).fetchone()
            if current is None or current[0] != expected or current[1]:
                raise ValueError("Document index changed during page mapping; retry")
            return record
        if len(maps) >= MAX_MAP_PAGES:
            raise ValueError(f"Document page geometry limit reached ({MAX_MAP_PAGES} maps)")
        try:
            result = map_pdf_page(path, row["sha256"], page, workspace=self.workspace, cancel=cancel)
        except (OSError, ValueError, TimeoutError):
            _cancelled(cancel)
            identity(original_identity)
            raise
        _cancelled(cancel)
        identity(original_identity)
        result = validate_geometry(result, page, row["sha256"])
        updated_maps = [*maps, result]
        if len(_json(updated_maps).encode("utf-8")) > MAX_MAP_BYTES:
            raise ValueError("Page geometry exceeds document map budget; previous maps retained")
        record["metadata"][MAP_KEY] = updated_maps
        canonical = _json(record)
        if len(canonical.encode("utf-8")) > MAX_RECORD_BYTES:
            raise ValueError("Page geometry exceeds canonical record size limit")
        _cancelled(cancel)
        with self.conn:
            updated = self.conn.execute(
                "UPDATE documents SET canonical_json=?,sidecar_dirty=1 "
                "WHERE id=? AND canonical_json=? AND stale_reason=''",
                (canonical, row["id"], expected))
            if not updated.rowcount:
                raise ValueError("Document index changed during page mapping; retry")
            _cancelled(cancel)
        self._mirror(row["id"], canonical)
        return record

    def export_json(self, doc_id: int, dest: Path, include_path: bool = False, *,
                    include_layout: bool = False, include_geometry: bool = False) -> Path:
        record = self.get_document(doc_id)
        if record["stale"]:
            raise ValueError("Source changed or missing; rescan before exporting current content")
        if include_path or include_geometry:
            maps = record.get("metadata", {}).get("pdf_page_geometry", [])
            if maps:
                # User explicitly requests optional geometry. Verify the same
                # original bytes even if timestamps/size were restored.
                page = maps[0].get("page") if isinstance(maps, list) and isinstance(maps[0], dict) else None
                record = self.map_pdf_geometry(doc_id, page, expected_revision=ocr_revision(record))
        dest = _absolute(dest)
        if dest.is_dir():
            dest = dest / (record["source"]["name"] + ".json")
        if _inside(dest, self.workspace):
            raise ValueError("Export outside the managed library to avoid modifying its records")
        parent = dest.parent
        if not stat.S_ISDIR(_safe_stat(parent).st_mode):
            raise ValueError("Export parent is not a directory")
        if not include_path:
            record["source"].pop("path", None)
            layout = record["metadata"].get("pdf_layout") if include_layout else None
            geometry = record["metadata"].get("pdf_page_geometry") if include_geometry else None
            record["metadata"] = {"pdf_layout": layout} if isinstance(layout, dict) else {}
            if isinstance(geometry, list):
                record["metadata"]["pdf_page_geometry"] = geometry
            record["metadata_omitted"] = True
        encoded = json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        # Exclusive creation protects originals and all existing files, regardless of suffix.
        with dest.open("x", encoding="utf-8", newline="\n") as f:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
        return dest

    def remove_document(self, doc_id: int) -> None:
        row = self.conn.execute("SELECT canonical_json FROM documents WHERE id=?", (int(doc_id),)).fetchone()
        if not row:
            raise KeyError(f"Document {doc_id} not found")
        with self.conn:
            self.conn.execute("DELETE FROM sections_fts WHERE doc_id=?", (int(doc_id),))
            self.conn.execute("DELETE FROM documents WHERE id=?", (int(doc_id),))
        # Only remove the exact owned mirror. A tampered file remains untouched.
        record_path = self._record_path(doc_id)
        try:
            if (stat.S_ISREG(_safe_stat(record_path).st_mode) and record_path.stat().st_size <= MAX_RECORD_BYTES + 1
                and record_path.read_text("utf-8").rstrip("\n") == row["canonical_json"]):
                record_path.unlink()
        except (OSError, ValueError):
            pass
