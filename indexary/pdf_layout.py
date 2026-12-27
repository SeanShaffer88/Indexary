"""Explicit experimental local table/geometry provider; never replaces baseline text."""
from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

PROVIDER = "opendataloader-pdf"
VERSION = "2.7.0"
JAR_SHA256 = "69c9a63964fee62f4894c09d8016126dadcfbf09d6e09799c8f14a31f630b08e"
JAR_SIZE = 24_408_829
MAX_LAYOUT_BYTES = 8 * 1024 * 1024
MAX_LAYOUT_PAGES = 200
MAX_ELEMENTS = 10_000
MAX_TEXT = 1_000_000
TIMEOUT = 40
DISCLAIMER = "Experimental detected geometry and tables; reading order, headings and cell semantics may be wrong. Not OCR."


class LayoutError(ValueError):
    pass


def provenance(status: str, **fields) -> dict:
    return {"provider": PROVIDER, "version": VERSION, "jar_sha256": JAR_SHA256,
            "status": status, "experimental": True, "notice": DISCLAIMER, **fields}


def current(layout: object) -> bool:
    return isinstance(layout, dict) and layout.get("status") == "ok" and (
        layout.get("provider"), layout.get("version"), layout.get("jar_sha256")
    ) == (PROVIDER, VERSION, JAR_SHA256)


def _parse(raw: bytes, page_count: int) -> dict:
    """Project bounded semantic fields only, never trust external paths/URIs."""
    if len(raw) > MAX_LAYOUT_BYTES:
        raise LayoutError("Layout output exceeded limit")
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise LayoutError("Invalid layout response") from exc
    if not isinstance(doc, dict) or type(doc.get("number of pages")) is not int or doc.get("number of pages") != page_count or not isinstance(doc.get("kids"), list):
        raise LayoutError("Layout page count or schema disagrees with baseline")
    nodes = chars = 0

    def count(node: object, depth: int) -> dict:
        nonlocal nodes
        nodes += 1
        if nodes > MAX_ELEMENTS or depth > 40 or not isinstance(node, dict):
            raise LayoutError("Layout structure exceeded limits")
        return node

    def text(node: dict, depth: int) -> str:
        nonlocal chars
        node = count(node, depth)
        value = node.get("content", "")
        if not isinstance(value, str):
            raise LayoutError("Invalid layout text")
        chars += len(value)
        if chars > MAX_TEXT:
            raise LayoutError("Layout text exceeded limit")
        pieces = [value] if value else []
        for field in ("kids", "list items"):
            if field in node:
                if not isinstance(node[field], list):
                    raise LayoutError("Invalid layout children")
                pieces.extend(text(child, depth + 1) for child in node[field])
        return "\n".join(p for p in pieces if p)

    def pos(node: dict) -> tuple[int, list[float]]:
        page, box = node.get("page number"), node.get("bounding box")
        if type(page) is not int or not 1 <= page <= page_count:
            raise LayoutError("Invalid layout page reference")
        if not isinstance(box, list) or len(box) != 4 or any(type(x) not in (int, float) or abs(x) > 1e7 or not math.isfinite(x) for x in box):
            raise LayoutError("Invalid layout bounding box")
        if box[2] < box[0] or box[3] < box[1]:
            raise LayoutError("Invalid layout bounds")
        return page, box

    def number(obj: dict, key: str, maximum: int) -> int:
        n = obj.get(key)
        if type(n) is not int or not 1 <= n <= maximum:
            raise LayoutError("Invalid layout table dimensions")
        return n

    blocks = []
    for node in doc["kids"]:
        node = count(node, 0)
        page, box = pos(node)
        kind = node.get("type")
        if not isinstance(kind, str) or len(kind) > 60:
            raise LayoutError("Invalid layout element type")
        block = {"kind": kind, "page": page, "bbox": box}
        if kind == "table":
            rows = number(node, "number of rows", MAX_ELEMENTS)
            cols = number(node, "number of columns", MAX_ELEMENTS)
            if rows * cols > MAX_ELEMENTS:
                raise LayoutError("Layout table exceeded cell limit")
            items = node.get("rows")
            if not isinstance(items, list) or len(items) != rows:
                raise LayoutError("Invalid layout table rows")
            cells, occupied = [], set()
            for expected_row, row in enumerate(items, 1):
                row = count(row, 1)
                if number(row, "row number", rows) != expected_row or not isinstance(row.get("cells"), list):
                    raise LayoutError("Invalid layout table row")
                for cell in row["cells"]:
                    cell = count(cell, 2)
                    cp, cb = pos(cell)
                    rn, cn = number(cell, "row number", rows), number(cell, "column number", cols)
                    rs, cs = number(cell, "row span", rows), number(cell, "column span", cols)
                    if cp != page or rn != expected_row or rn + rs - 1 > rows or cn + cs - 1 > cols:
                        raise LayoutError("Invalid layout cell span")
                    footprint = {(r, c) for r in range(rn, rn+rs) for c in range(cn, cn+cs)}
                    if occupied & footprint:
                        raise LayoutError("Overlapping layout cells")
                    occupied.update(footprint)
                    cells.append({"row": rn, "column": cn, "row_span": rs, "column_span": cs,
                                  "bbox": cb, "text": text(cell, 3)})
            block.update(rows=rows, columns=cols, cells=cells)
        else:
            block["text"] = text(node, 1)
        blocks.append(block)
    return provenance("ok", page_count=page_count, blocks=blocks, bbox_units="PDF provider coordinates (points), not pixel coordinates")


def _file_signature(st: os.stat_result) -> tuple:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _stage_regular(source: Path, dest: Path, expected_sha: str, limit: int,
                   check_cancel: Callable[[], None], *, exact_size: int | None = None) -> None:
    """Linux FD-relative admission, bounded copy and hash of staged bytes.

    No symlink ancestor or final link is followed. Once opened, the descriptor
    refers to the original inode: deny growth, replacement and changed stat.
    The exact pinned JAR digest is mandatory before launch. This still is not
    a general-purpose hostile filesystem sandbox.
    """
    absolute = source.absolute()
    if not absolute.is_absolute() or ".." in absolute.parts or len(absolute.parts) < 2:
        raise LayoutError("Invalid local layout path")
    dflags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fflags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    parent = os.open(absolute.anchor, dflags)
    try:
        for component in absolute.parts[1:-1]:
            child = os.open(component, dflags, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(absolute.name, fflags, dir_fd=parent)
        with os.fdopen(fd, "rb") as reader:
            before = os.fstat(reader.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
                raise LayoutError("Layout input is not an ordinary bounded file")
            if exact_size is not None and before.st_size != exact_size:
                raise LayoutError("Layout runtime has incorrect pinned size")
            digest = hashlib.sha256()
            total = 0
            with dest.open("xb") as writer:
                while True:
                    check_cancel()
                    # A single probe byte detects growth without exceeding the
                    # write budget. Never perform unbounded source/staged reads.
                    chunk = reader.read(min(1024 * 1024, limit - total + 1))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit or total > before.st_size:
                        raise LayoutError("Layout file grew during staging")
                    digest.update(chunk)
                    writer.write(chunk)
                if total != before.st_size or _file_signature(os.fstat(reader.fileno())) != _file_signature(before):
                    raise LayoutError("Layout file changed during staging")
                current = os.stat(absolute.name, dir_fd=parent, follow_symlinks=False)
                visible = absolute.lstat()
                if any(_file_signature(x) != _file_signature(before) for x in (current, visible)):
                    raise LayoutError("Layout path changed during staging")
                if digest.hexdigest() != expected_sha:
                    raise LayoutError("Layout file does not match its expected SHA-256")
    finally:
        os.close(parent)


def _terminate_group(proc) -> None:
    """Best-effort kill/reap of the pinned worker's process group, bounded."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError as exc:
        # Try the leader even if group termination could not be confirmed.
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
        raise LayoutError("Layout worker group termination could not be confirmed") from exc
    try:
        proc.wait(timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        raise LayoutError("Layout worker termination could not be confirmed") from exc


def extract_layout(source: Path, jar: Path, workspace: Path, page_count: int,
                   source_sha: str, check_cancel: Callable[[], None]) -> dict:
    """One local JVM child, explicit no hybrid/images, output and deadline capped."""
    if type(page_count) is not int or not 1 <= page_count <= MAX_LAYOUT_PAGES:
        raise LayoutError("Layout page count exceeds the experimental 200-page limit or is unavailable")
    if not sys.platform.startswith("linux"):
        raise LayoutError("Experimental network-isolated layout worker is not qualified on this platform")
    java = shutil.which("java")
    unshare, prlimit = shutil.which("unshare"), shutil.which("prlimit")
    if not java:
        raise LayoutError("Java 11+ was not found on PATH")
    if not unshare or not prlimit:
        raise LayoutError("Network-isolated layout worker is unavailable")
    if not all(os.path.isabs(x) for x in (java, unshare, prlimit)):
        raise LayoutError("Layout requires absolute paths to trusted local tools")
    check_cancel()
    # Work entirely in private staging. Never let the provider write beside source.
    with tempfile.TemporaryDirectory(prefix=".pdf-layout-", dir=workspace) as tmp:
        work = Path(tmp)
        inp = work / "input.pdf"
        own_jar = work / "provider.jar"
        _stage_regular(jar, own_jar, JAR_SHA256, JAR_SIZE, check_cancel, exact_size=JAR_SIZE)
        _stage_regular(source, inp, source_sha, 64*1024*1024, check_cancel)
        out = work / "out"
        out.mkdir()
        env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "LANG", "LC_ALL"}}
        env.update(HOME=tmp, USERPROFILE=tmp, TMPDIR=tmp, TEMP=tmp, TMP=tmp)
        flags = ["-Xmx384m", "-XX:ActiveProcessorCount=2", "-XX:-UsePerfData", "-XX:MaxDirectMemorySize=64m",
                 "-XX:MaxMetaspaceSize=128m", "-XX:CompressedClassSpaceSize=64m", "-XX:ReservedCodeCacheSize=64m", "-Xss512k",
                 "-Djava.awt.headless=true",
                 "-Djava.io.tmpdir="+tmp, "-Duser.home="+tmp, "-jar", str(own_jar), str(inp),
                 "--output-dir", str(out), "--format", "json", "--quiet", "--hybrid", "off",
                 "--threads", "1", "--image-output", "off", "--reading-order", "xycut",
                 "--include-header-footer", "--table-method", "default"]
        # Linux only: network-namespace creation is a hard prerequisite. A
        # failed unshare exits before Java starts; no ambient-network fallback.
        cmd = [unshare, "-Urn", prlimit, "--fsize="+str(MAX_LAYOUT_BYTES),
               "--cpu=35", "--as=2147483648", "--core=0", "--nofile=128", "--", java, *flags]
        output = out / "input.json"
        try:
            proc = subprocess.Popen(cmd, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
        except OSError as exc:
            raise LayoutError("Unable to start isolated layout worker") from exc
        try:
            end = time.monotonic() + TIMEOUT
            while proc.poll() is None:
                check_cancel()
                if time.monotonic() >= end:
                    raise LayoutError("Layout worker timed out")
                if output.exists() and output.stat().st_size > MAX_LAYOUT_BYTES:
                    raise LayoutError("Layout worker output exceeded limit")
                time.sleep(0.05)
            if proc.returncode:
                raise LayoutError("Layout worker failed or exceeded resource limits")
            if not output.is_file() or output.is_symlink() or output.stat().st_size > MAX_LAYOUT_BYTES:
                raise LayoutError("Layout response missing or exceeded limit")
            with output.open("rb") as f:
                data = f.read(MAX_LAYOUT_BYTES+1)
            if len(data) > MAX_LAYOUT_BYTES:
                raise LayoutError("Layout output exceeded limit")
            return _parse(data, page_count)
        finally:
            if proc.poll() is None:
                original = sys.exc_info()[1]
                try:
                    _terminate_group(proc)
                except LayoutError as cleanup:
                    # Never replace a caller cancellation with cleanup trouble.
                    if original is None or isinstance(original, LayoutError):
                        raise cleanup from original
                    original.add_note(str(cleanup))
