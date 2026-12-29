"""Experimental, deliberately unconnected LiteParse Windows adapter.

Explicit trusted local invocation only; no automatic indexing, OCR, persistence,
UI/CLI route, discovery, or downloads. This is not network/process isolation.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from .ocr import _file_identity, _local_stat

VERSION = "2.26.0"
SOURCE_COMMIT = "6269ef2cd43ce25e0fa48509509febf7a85f731e"
EXE_SHA256 = "16aaed8bfedd5bd37a0c51d60cb878e944b188ab0c6c25e0246da70b7e5dd7ae"
DLL_SHA256 = "734d43c7bd52ec858c1896445267d87f5e2e44bddf12f71a3c457883a6aebbcd"
EXE_SIZE, DLL_SIZE = 21_177_344, 7_568_384
MAX_PDF = 64 * 1024 * 1024
MAX_OUTPUT = 8 * 1024 * 1024
MAX_PAGES = 100
MAX_ENTRIES = 10_000
MAX_CHARS = 1_000_000
TIMEOUT = 30.0
COORDINATES = "rotated-crop-viewport-top-left-points"
CELL_TOLERANCE_PT = 0.5
NOTICE = ("Experimental native text and simple detected tables, not OCR. Reading order and "
          "cell semantics may be incorrect. No network sandbox is established. "
          "Coordinates are not Indexary native canvas rectangles.")


class LiteParseError(ValueError):
    pass


def _dimensions(expected_viewports: tuple[tuple[float, float], ...]) -> list[tuple[float, float]]:
    if not isinstance(expected_viewports, (tuple, list)) or not 1 <= len(expected_viewports) <= MAX_PAGES:
        raise LiteParseError("Independent full-page viewport inventory is required")
    result = []
    for size in expected_viewports:
        if not isinstance(size, (tuple, list)) or len(size) != 2 or any(
            type(x) not in (int, float) or not 0 < x <= 100_000 for x in size
        ):
            raise LiteParseError("Invalid expected viewport size")
        result.append(tuple(float(x) for x in size))
    return result


def _parse(raw: bytes, viewports: tuple[tuple[float, float], ...], source_sha: str) -> dict:
    sizes = _dimensions(viewports)
    if len(raw) > MAX_OUTPUT:
        raise LiteParseError("LiteParse output exceeded limit")
    def pairs(items):
        obj = {}
        for key, value in items:
            if key in obj:
                raise LiteParseError("Duplicate JSON field")
            obj[key] = value
        return obj
    def bad_constant(_):
        raise LiteParseError("Non-finite JSON number")
    try:
        obj = json.loads(raw, object_pairs_hook=pairs, parse_constant=bad_constant)
    except (ValueError, RecursionError) as exc:
        raise LiteParseError("Invalid LiteParse response") from exc
    if (not isinstance(obj, dict) or type(obj.get("total_pages")) is not int or
            obj["total_pages"] != len(sizes) or not isinstance(obj.get("pages"), list) or
            len(obj["pages"]) != len(sizes) or obj.get("errors") or obj.get("page_errors")):
        raise LiteParseError("Incomplete or inconsistent LiteParse page inventory")
    entries = chars = 0
    pages = []
    def text(value):
        nonlocal chars
        if not isinstance(value, str) or "\0" in value or any(0xD800 <= ord(c) <= 0xDFFF for c in value):
            raise LiteParseError("Invalid LiteParse text")
        chars += len(value)
        if chars > MAX_CHARS:
            raise LiteParseError("LiteParse text exceeded limit")
        return value
    def count():
        nonlocal entries
        entries += 1
        if entries > MAX_ENTRIES:
            raise LiteParseError("LiteParse entry limit exceeded")
    def number(x):
        if type(x) not in (int, float) or not -100_000 <= x <= 100_000:
            raise LiteParseError("Invalid LiteParse number")
        return float(x)
    for n, (p, size) in enumerate(zip(obj["pages"], sizes), 1):
        if (not isinstance(p, dict) or type(p.get("page")) is not int or p["page"] != n or
                not isinstance(p.get("text_items"), list) or not isinstance(p.get("blocks"), list) or p.get("error") or p.get("errors")):
            raise LiteParseError("Invalid or out-of-order LiteParse page")
        w, h = number(p.get("width")), number(p.get("height"))
        if max(abs(w-size[0]), abs(h-size[1])) > .01:
            raise LiteParseError("LiteParse viewport disagrees with independent geometry")
        def box(o):
            if not isinstance(o, dict):
                raise LiteParseError("Invalid bounding box")
            x, y, bw, bh = (number(o.get(k)) for k in ("x", "y", "width", "height"))
            if min(x,y) < 0 or min(bw,bh) <= 0 or x+bw > w+.01 or y+bh > h+.01:
                raise LiteParseError("Bounding box lies outside viewport")
            return [x,y,x+bw,y+bh]
        items = []
        for item in p["text_items"]:
            count()
            if not isinstance(item, dict) or item.get("font_name") == "OCR":
                raise LiteParseError("Unexpected OCR or invalid text item")
            items.append({"text": text(item.get("text")), "bbox": box(item)})
        page_text = text(p.get("text"))
        if bool(page_text.strip()) != bool(items):
            raise LiteParseError("Page text and regions disagree")
        tables = []
        def indices(value):
            if (not isinstance(value, list) or len(value) > len(items) or
                    any(type(i) is not int or not 0 <= i < len(items) for i in value) or
                    len(set(value)) != len(value)):
                raise LiteParseError("Invalid table text references")
            return value
        for block in p["blocks"]:
            count()
            if not isinstance(block, dict) or not isinstance(block.get("kind"), str):
                raise LiteParseError("Invalid layout block")
            if block["kind"] != "table":
                continue  # No approximation of layout semantics outside simple tables.
            bounds = box(block.get("bbox"))
            refs = set(indices(block.get("text_item_indices")))
            rows = block.get("rows")
            if not isinstance(rows, list) or not rows or len(rows) > MAX_ENTRIES:
                raise LiteParseError("Invalid table rows")
            columns = len(rows[0]) if isinstance(rows[0], list) else 0
            if not columns or columns*len(rows) > MAX_ENTRIES:
                raise LiteParseError("Table exceeds cell limit")
            cells = []
            seen = set()
            prior_row = None
            for row in rows:
                if not isinstance(row, list) or len(row) != columns:
                    raise LiteParseError("Only rectangular simple tables are supported")
                line = []
                prior_cell = None
                for cell in row:
                    count()
                    if not isinstance(cell, dict):
                        raise LiteParseError("Invalid table cell")
                    cb = box(cell.get("bbox")); cr = indices(cell.get("text_item_indices"))
                    if seen.intersection(cr) or any(i not in refs for i in cr) or any(
                        cb[i] < bounds[i]-.01 for i in (0,1)) or any(cb[i] > bounds[i]+.01 for i in (2,3)):
                        raise LiteParseError("Ambiguous table cell references or bounds")
                    # Simple axis-aligned cells: require row-major disjoint
                    # bands (allow 0.5pt boundary rounding only). A glyph box
                    # may extend beyond a cell, but its center must lie within
                    # that cell, and the boxes must have positive overlap.
                    if prior_cell is not None:
                        tolerance = min(CELL_TOLERANCE_PT, .1*min(cb[2]-cb[0],prior_cell[2]-prior_cell[0]))
                        if cb[0] < prior_cell[2]-tolerance:
                            raise LiteParseError("Overlapping or unordered table cells")
                    prior_cell = cb
                    for i in cr:
                        ib = items[i]["bbox"]
                        center = [(ib[0]+ib[2])/2, (ib[1]+ib[3])/2]
                        if (any(center[k] < cb[k]-CELL_TOLERANCE_PT or center[k] > cb[k+2]+CELL_TOLERANCE_PT for k in (0,1)) or
                                any(min(ib[k+2],cb[k+2])-max(ib[k],cb[k]) <= 0 for k in (0,1))):
                            raise LiteParseError("Table item does not intersect its cell")
                    cell_text = text(cell.get("text"))
                    if " ".join(cell_text.split()) != " ".join(" ".join(items[i]["text"] for i in cr).split()):
                        raise LiteParseError("Table cell text does not match its referenced items")
                    seen.update(cr)
                    line.append({"text": cell_text, "bbox": cb, "item_indices": cr})
                row_top = min(c["bbox"][1] for c in line)
                row_bottom = max(c["bbox"][3] for c in line)
                if prior_row is not None:
                    tolerance = min(CELL_TOLERANCE_PT,.1*min(row_bottom-row_top,prior_row[1]-prior_row[0]))
                    if row_top < prior_row[1]-tolerance:
                        raise LiteParseError("Overlapping or unordered table rows")
                prior_row = (row_top,row_bottom)
                cells.append(line)
            if seen != refs:
                raise LiteParseError("Incomplete table references")
            tables.append({"bbox": bounds, "rows": cells})
        pages.append({"page": n, "width": w, "height": h, "status": "ok" if items else "no_native_text",
                      "text": page_text, "items": items, "tables": tables})
    return {"provider": "liteparse", "version": VERSION, "source_commit": SOURCE_COMMIT,
            "executable_sha256": EXE_SHA256, "pdfium_sha256": DLL_SHA256,
            "source_sha256": source_sha, "status": "ok" if any(p["items"] for p in pages) else "no_native_text",
            "coordinates": COORDINATES, "page_count": len(pages), "pages": pages,
            "experimental": True, "notice": NOTICE}


def _stage(source: Path, target: Path | None, expected: str, limit: int,
           cancel: Callable[[],None], size: int | None = None) -> tuple:
    try:
        before = _local_stat(source)
        if before.st_size > limit or before.st_nlink != 1 or (size is not None and before.st_size != size):
            raise LiteParseError("Invalid bounded ordinary file")
        identity = _file_identity(before)
        digest = hashlib.sha256(); total = 0
        with source.open("rb") as inp:
            held = _file_identity(os.fstat(inp.fileno()))
            if held[:4] != identity[:4]:
                raise LiteParseError("File changed before read")
            out = target.open("xb") if target is not None else None
            try:
                while True:
                    cancel()
                    chunk = inp.read(min(65536,limit-total+1))
                    if not chunk: break
                    total += len(chunk)
                    if total > limit or total > before.st_size:
                        raise LiteParseError("File grew during read")
                    digest.update(chunk)
                    if out is not None: out.write(chunk)
            finally:
                if out is not None: out.close()
            if total != before.st_size or _file_identity(os.fstat(inp.fileno())) != held:
                raise LiteParseError("File changed during read")
        if _file_identity(_local_stat(source)) != identity or digest.hexdigest() != expected:
            raise LiteParseError("File changed or SHA-256 mismatched")
        return identity
    except OSError as exc:
        raise LiteParseError("Local file admission failed") from exc


def _capture(cmd: list[str], work: Path, env: dict[str,str], cancel: Callable[[],None]) -> bytes:
    proc = subprocess.Popen(cmd,cwd=work,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL,shell=False,creationflags=subprocess.CREATE_NO_WINDOW)
    raw = bytearray(); failed = threading.Event()
    def drain():
        try:
            while True:
                chunk = proc.stdout.read1(min(65536,MAX_OUTPUT-len(raw)+1))
                if not chunk: break
                if len(raw)+len(chunk)>MAX_OUTPUT:
                    failed.set(); break
                raw.extend(chunk)
        except OSError:
            failed.set()
    reader = threading.Thread(target=drain,daemon=True); reader.start()
    try:
        end=time.monotonic()+TIMEOUT
        while proc.poll() is None or reader.is_alive():
            cancel()
            if failed.is_set() or time.monotonic()>=end:
                raise LiteParseError("LiteParse output limit or deadline exceeded")
            time.sleep(.025)
        if failed.is_set() or proc.returncode:
            raise LiteParseError("LiteParse worker failed")
        return bytes(raw)
    finally:
        if proc.poll() is None: proc.kill()
        proc.wait(timeout=5)
        reader.join(timeout=2)
        if not reader.is_alive(): proc.stdout.close()


def extract(source: Path, exe: Path, workspace: Path, source_sha: str,
            expected_viewports: tuple[tuple[float,float],...], cancel: Callable[[],None]) -> dict:
    """Explicit internal qualification route, never invoked by the product."""
    if os.name != "nt": raise LiteParseError("Windows portable provider only")
    sizes = _dimensions(expected_viewports)
    if not isinstance(source_sha,str) or not re.fullmatch(r"[a-f0-9]{64}",source_sha):
        raise LiteParseError("Expected source digest is required")
    if source.suffix.lower() != ".pdf" or exe.name.lower() != "lit.exe":
        raise LiteParseError("Expected an explicit PDF and pinned lit.exe")
    try: _local_stat(workspace,directory=True)
    except OSError as exc: raise LiteParseError("Workspace not admitted") from exc
    cancel(); dll=exe.with_name("pdfium.dll")
    with tempfile.TemporaryDirectory(prefix=".liteparse-",dir=workspace) as name:
        work=Path(name); model=work/"empty-models"; model.mkdir(); data=work/"empty-tessdata"; data.mkdir()
        staged=work/"input.pdf"; own_exe=work/"lit.exe"; own_dll=work/"pdfium.dll"
        src_identity=_stage(source,staged,source_sha,MAX_PDF,cancel)
        exe_identity=_stage(exe,own_exe,EXE_SHA256,EXE_SIZE,cancel,EXE_SIZE)
        dll_identity=_stage(dll,own_dll,DLL_SHA256,DLL_SIZE,cancel,DLL_SIZE)
        staged_pins = [(p,d,l,_stage(p,None,d,l,cancel)) for p,d,l in
                       ((staged,source_sha,MAX_PDF),(own_exe,EXE_SHA256,EXE_SIZE),(own_dll,DLL_SHA256,DLL_SIZE))]
        win=os.environ.get("SystemRoot","")
        if not win: raise LiteParseError("SystemRoot unavailable")
        env={"SystemRoot":win,"WINDIR":win,"PATH":str(Path(win)/"System32"),"TEMP":name,"TMP":name,
             "HOME":name,"USERPROFILE":name,"LOCALAPPDATA":name,"APPDATA":name,
             "LITEPARSE_MODEL_DIR":str(model),"TESSDATA_PREFIX":str(data)}
        cmd=[str(own_exe),"parse","--no-ocr","--ocr-backend","tesseract","--tessdata-path",str(data),
             "--no-links","--format","json","--max-pages",str(len(sizes)),"--num-workers","1",
             "--extract-blocks",str(staged)]
        raw=_capture(cmd,work,env,cancel)
        if any(model.iterdir()) or any(data.iterdir()): raise LiteParseError("Unexpected model state created")
        for p,d,l,idn in ((source,source_sha,MAX_PDF,src_identity),(exe,EXE_SHA256,EXE_SIZE,exe_identity),
                          (dll,DLL_SHA256,DLL_SIZE,dll_identity)):
            if _stage(p,None,d,l,cancel)!=idn: raise LiteParseError("Original file identity changed")
        for p,d,l,idn in staged_pins:
            if _stage(p,None,d,l,cancel)!=idn: raise LiteParseError("Staged file identity changed")
        return _parse(raw,tuple(sizes),source_sha)
