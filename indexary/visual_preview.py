"""Explicit, bounded offline PDF page rendering in an isolated worker.

Never opens an external viewer, runs PDF actions or modifies a source. A preview
is generated only from an in-memory snapshot whose SHA-256 equals the index.
The child process is time-bounded, not a security sandbox for native libraries.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time
from typing import Callable, Mapping, Any

from .gui_logic import safe_open_target

MAX_SOURCE = 64 * 1024 * 1024
MAX_EDGE = 2400
MAX_OUTPUT = 18 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class PreviewError(ValueError):
    pass


class PreviewCancelled(PreviewError):
    pass


def preview_page(doc: Mapping[str, Any] | None, locator: Any) -> int | None:
    """Only an exact PDF page, or page one when the record has no selected section."""
    if not doc or doc.get("stale") or doc.get("format") != "pdf":
        return None
    source = doc.get("source")
    if not isinstance(source, Mapping) or not source.get("path") or not re.fullmatch(r"[0-9a-f]{64}", str(source.get("sha256", ""))):
        return None
    count = doc.get("metadata", {}).get("page_count") if isinstance(doc.get("metadata"), Mapping) else None
    if locator is None:
        return 1 if type(count) is int and count > 0 else None
    page = locator.get("page") if isinstance(locator, Mapping) else None
    return page if type(page) is int and page > 0 and (type(count) is not int or page <= count) else None


def png_dimensions(value: bytes, max_edge: int = MAX_EDGE) -> tuple[int, int]:
    if len(value) < 33 or len(value) > MAX_OUTPUT or not value.startswith(PNG_SIGNATURE) or value[12:16] != b"IHDR":
        raise PreviewError("Invalid or oversized page image.")
    width, height = struct.unpack(">II", value[16:24])
    if not 0 < width <= max_edge or not 0 < height <= max_edge:
        raise PreviewError("Page image exceeds permitted dimensions.")
    return width, height


def _worker_command(path: Path, digest: str, page: int, max_edge: int) -> tuple[list[str], Path]:
    args = [str(path), digest, str(page), str(max_edge)]
    if getattr(sys, "frozen", False):
        app_dir = Path(sys.executable).absolute().parent
        worker = app_dir / "worker" / "IndexaryWorker.exe"
        # Same trusted application-owned sibling as extraction. Never use PATH.
        safe_open_target(worker, containing_folder=True)
        return [str(worker), "--preview", *args], app_dir
    return [sys.executable, "-m", "indexary.preview_worker", *args], Path(__file__).resolve().parent.parent


def render_pdf_page(path: Path, expected_sha256: str, page: int, *, workspace: Path,
                    cancel: Callable[[], bool] | None = None, max_edge: int = 1300,
                    timeout: float = 20.0, include_mapping: bool = False, strict_local: bool = False):
    """Return capped RGB PNG or (PNG, native mapping), no disk cache.
    Context preview and its explicit plain-image retry both use strict local
    admission, not the legacy preview path alone.
    """
    if type(page) is not int or not 1 <= page <= 100_000:
        raise PreviewError("Invalid PDF page number.")
    if type(max_edge) is not int or not 128 <= max_edge <= MAX_EDGE or not 0 < timeout <= 60:
        raise PreviewError("Invalid preview resource limit.")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise PreviewError("The source has no verified index hash. Rescan it first.")
    if cancel and cancel():
        raise PreviewCancelled("Preview cancelled.")
    try:
        if (include_mapping or strict_local) and os.name == "nt":
            from .ocr import _local_stat
            path,workspace=Path(path),Path(workspace)
            _local_stat(path)
            _local_stat(workspace,directory=True)
            if getattr(sys,"frozen",False):
                cwd=Path(sys.executable).absolute().parent
                _local_stat(cwd,directory=True)
                _local_stat(cwd/"worker"/"IndexaryWorker.exe")
            else:
                module=Path(__file__).absolute()
                _local_stat(module)
                _local_stat(module.parent.parent,directory=True)
                _local_stat(Path(sys.executable).absolute())
        path = safe_open_target(path)
    except (OSError, ValueError):
        raise PreviewError("Original is missing or not a supported local regular file.") from None
    if path.suffix.lower() != ".pdf":
        raise PreviewError("Rendered page preview is supported for PDF only.")
    command, cwd = _worker_command(path, expected_sha256, page, max_edge)
    if include_mapping:
        command.append("--mapped")
    elif strict_local:
        command.append("--local")
    with tempfile.TemporaryFile(mode="w+b", dir=workspace) as output:
        try:
            proc = subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=output,
                                    stderr=subprocess.DEVNULL, shell=False,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            raise PreviewError("Could not start the offline page renderer.") from None
        try:
            deadline = time.monotonic() + timeout
            while proc.poll() is None:
                if cancel and cancel():
                    raise PreviewCancelled("Preview cancelled.")
                if time.monotonic() >= deadline:
                    raise PreviewError("Page rendering timed out. The extracted text is still available.")
                if os.fstat(output.fileno()).st_size > MAX_OUTPUT:
                    raise PreviewError("Page image exceeded the output limit.")
                time.sleep(0.05)
            if cancel and cancel():
                raise PreviewCancelled("Preview cancelled.")
            output.seek(0)
            raw = output.read(MAX_OUTPUT + 1)
            if len(raw) > MAX_OUTPUT:
                raise PreviewError("Page image exceeded the output limit.")
            if proc.returncode == 0 and include_mapping and raw.startswith(b"OKMAP\n"):
                if len(raw)<10:
                    raise PreviewError("Invalid mapped page image.")
                length=struct.unpack(">I",raw[6:10])[0]
                if not 0<length<=1024 or len(raw)<10+length:
                    raise PreviewError("Invalid mapped page image metadata.")
                try:
                    mapping=json.loads(raw[10:10+length].decode("ascii"))
                except (ValueError,UnicodeError):
                    raise PreviewError("Invalid mapped page image metadata.") from None
                value=raw[10+length:]
                png_dimensions(value,max_edge)
                return value,mapping
            if proc.returncode == 0 and not include_mapping and raw.startswith(b"OK\n"):
                value = raw[3:]
                png_dimensions(value, max_edge)
                return value
            if raw.startswith(b"ERROR\n") and len(raw) < 512:
                raise PreviewError(raw[6:].decode("utf-8", "replace"))
            raise PreviewError("The page renderer stopped unexpectedly. The extracted text is still available.")
        finally:
            # Reap our direct child only. An interrupted process must not mask the
            # original cancellation/timeout with a raw subprocess exception.
            pending = sys.exc_info()[1]
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                message = "Direct page-renderer termination could not be confirmed."
                if isinstance(pending, PreviewCancelled):
                    raise PreviewCancelled(f"Preview cancelled. {message}") from None
                if isinstance(pending, PreviewError):
                    raise PreviewError(f"{pending} {message}") from None
                raise PreviewError(message) from None


def search_summary(count: int, complete: bool, limit: int = 200) -> tuple[str, str]:
    """Do not label an unfinished candidate scan as an exhaustive negative."""
    if not complete:
        return (f"Search - {count:,} partial matches", "Search incomplete: more candidates remain unexamined. Try refining the query." if count else "Search incomplete: no matches found in examined candidates. Try refining the query.")
    if not count:
        return "Search - 0 matches", "No matching text. Try a different search or check extraction status."
    return (f"Search - {'first ' if count >= limit else ''}{count:,} matches", f"{count:,} {'shown (limit '+str(limit)+')' if count >= limit else 'matches'}")
