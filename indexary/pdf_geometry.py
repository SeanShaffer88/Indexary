"""Bounded explicit PDFium native text-region metadata, not layout inference."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Callable

MAX_MAP_PAGES = 16
MAX_NATIVE_CHARS = 20_000
MAX_REGIONS = 512
MAX_REGION_TEXT = 50_000
MAX_MAP_BYTES = 2 * 1024 * 1024
MAX_TIMEOUT = 20.0
PROVIDER = "pdfium-native-text-rectangles-v1"
PROVIDER_VERSION = "5.16.1"
PDFIUM_VERSION = "161.0.8216.0@sourcebuild-toolchained"
COORDINATES = "pdf-canvas-left-bottom-right-top"
MAP_KEY = "pdf_page_geometry"


class GeometryError(ValueError):
    pass


class GeometryCancelled(GeometryError):
    pass


def valid_box(box) -> bool:
    return (isinstance(box, list) and len(box) == 4
            and all(type(n) in (int, float) and abs(n) <= 10_000_000 and math.isfinite(n) for n in box)
            and box[0] < box[2] and box[1] < box[3])


def validate_geometry(value: dict, page: int, digest: str) -> dict:
    """Strict worker-result schema, counts and source provenance."""
    keys = {"provider", "provider_version", "pdfium_version", "coordinates", "page",
            "source_sha256", "page_bbox", "rotation", "native_chars", "regions_reported",
            "status", "reason", "regions"}
    if (not isinstance(value, dict) or set(value) != keys
            or value["provider"] != PROVIDER or value["provider_version"] != PROVIDER_VERSION
            or value["pdfium_version"] != PDFIUM_VERSION or value["coordinates"] != COORDINATES
            or type(value["page"]) is not int or value["page"] != page or value["source_sha256"] != digest
            or not valid_box(value["page_bbox"]) or type(value["rotation"]) is not int
            or value["rotation"] not in (0, 90, 180, 270)
            or type(value["native_chars"]) is not int or not 0 <= value["native_chars"] <= 2**31-1):
        raise GeometryError("Invalid page geometry provenance.")
    regions = value["regions"]
    reported = value["regions_reported"]
    if (not isinstance(regions, list) or len(regions) > MAX_REGIONS
            or (reported is not None and (type(reported) is not int or not len(regions) <= reported <= 2**31-1))):
        raise GeometryError("Invalid page geometry region accounting.")
    chars = 0
    for i, region in enumerate(regions):
        if (not isinstance(region, dict) or set(region) != {"index", "bbox", "text"}
                or type(region["index"]) is not int or region["index"] != i
                or not valid_box(region["bbox"]) or not isinstance(region["text"], str)
                or "\x00" in region["text"]):
            raise GeometryError("Invalid PDFium text rectangle.")
        try:
            chars += len(region["text"].encode("utf-16-le")) // 2
        except UnicodeError:
            raise GeometryError("Invalid page geometry Unicode.") from None
        if chars > MAX_REGION_TEXT:
            raise GeometryError("Page geometry text limit exceeded.")
    status, reason, native = value["status"], value["reason"], value["native_chars"]
    correct = (
        (status == "ok" and reason is None and 0 < native <= MAX_NATIVE_CHARS
         and reported == len(regions) and bool(regions))
        or (status == "no_text" and reason == "no_native_text" and native == 0
            and reported == 0 and not regions)
        or (status == "partial" and reason == "character_limit" and native > MAX_NATIVE_CHARS
            and reported is None and not regions)
        or (status == "partial" and reason == "no_regions" and 0 < native <= MAX_NATIVE_CHARS
            and reported == 0 and not regions)
        or (status == "partial" and reason == "region_limit" and 0 < native <= MAX_NATIVE_CHARS
            and type(reported) is int and reported > MAX_REGIONS and len(regions) == MAX_REGIONS)
        or (status == "partial" and reason == "text_limit" and 0 < native <= MAX_NATIVE_CHARS
            and type(reported) is int and len(regions) < reported)
    )
    if not correct:
        raise GeometryError("Invalid page geometry completion state.")
    try:
        size = len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (UnicodeError, ValueError, TypeError):
        raise GeometryError("Invalid page geometry encoding.") from None
    if size > MAX_MAP_BYTES:
        raise GeometryError("Page geometry exceeds output size limit.")
    return value


def geometry_page_available(record: dict | None, page: int | None) -> bool:
    if (not isinstance(record, dict) or record.get("format") != "pdf" or record.get("stale")
            or record.get("status") not in ("ok", "partial", "needs_ocr") or type(page) is not int):
        return False
    meta, source = record.get("metadata"), record.get("source")
    if not isinstance(meta, dict) or not isinstance(source, dict):
        return False
    count, digest = meta.get("page_count"), source.get("sha256")
    return (type(count) is int and 1 <= page <= min(count, 1000)
            and isinstance(digest, str) and bool(re.fullmatch(r"[0-9a-f]{64}", digest)))


def map_pdf_page(path: Path, digest: str, page: int, *, workspace: Path,
                 timeout: float = MAX_TIMEOUT, cancel: Callable[[], bool] | None = None) -> dict:
    """Explicit direct-child provider; no disk raster/cache or network."""
    if type(page) is not int or not 1 <= page <= 1000 or not 0 < timeout <= MAX_TIMEOUT:
        raise GeometryError("Invalid selected PDF page or timeout.")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise GeometryError("The original has no verified source hash.")
    if cancel and cancel():
        raise GeometryCancelled("Page geometry cancelled.")
    if os.name != "nt":
        raise GeometryError("Local PDF geometry is qualified on Windows only.")
    from .ocr import _local_stat
    try:
        path, workspace = Path(path), Path(workspace)
        if path.suffix.casefold() != ".pdf":
            raise GeometryError("Original is not a PDF.")
        _local_stat(path)
        _local_stat(workspace, directory=True)
        if getattr(sys, "frozen", False):
            cwd = Path(sys.executable).absolute().parent
            worker = cwd / "worker" / "IndexaryWorker.exe"
            _local_stat(worker)
            command = [str(worker), "--geometry", str(path), digest, str(page)]
        else:
            # Lexical paths only: resolving the development checkout could
            # traverse an unverified alias before local admission.
            module = Path(__file__).absolute()
            _local_stat(module)
            cwd = module.parent.parent
            _local_stat(cwd, directory=True)
            interpreter = Path(sys.executable).absolute()
            _local_stat(interpreter)
            command = [str(interpreter), "-m", "indexary.geometry_worker", str(path), digest, str(page)]
    except (OSError, ValueError) as exc:
        if isinstance(exc, GeometryError):
            raise
        raise GeometryError("PDF geometry requires an ordinary local file and workspace.") from None
    with tempfile.TemporaryFile(mode="w+b", dir=workspace) as output:
        try:
            proc = subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=output,
                                    stderr=subprocess.DEVNULL, shell=False,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            raise GeometryError("Could not start the local page geometry worker.") from None
        try:
            deadline = time.monotonic() + timeout
            while proc.poll() is None:
                if cancel and cancel():
                    raise GeometryCancelled("Page geometry cancelled.")
                if time.monotonic() >= deadline:
                    raise GeometryError("Page geometry timed out.")
                if os.fstat(output.fileno()).st_size > MAX_MAP_BYTES:
                    raise GeometryError("Page geometry exceeded output limit.")
                time.sleep(.05)
            if cancel and cancel():
                raise GeometryCancelled("Page geometry cancelled.")
            output.seek(0)
            raw = output.read(MAX_MAP_BYTES + 1)
            if len(raw) > MAX_MAP_BYTES:
                raise GeometryError("Page geometry exceeded output limit.")
            if proc.returncode == 0 and raw.startswith(b"OK\n"):
                try:
                    value = json.loads(raw[3:].decode("utf-8"))
                except (UnicodeError, ValueError, RecursionError):
                    raise GeometryError("Page geometry worker returned invalid JSON.") from None
                return validate_geometry(value, page, digest)
            if raw.startswith(b"ERROR\n") and len(raw) < 512:
                raise GeometryError(raw[6:].decode("utf-8", "replace"))
            raise GeometryError("Page geometry worker stopped unexpectedly.")
        finally:
            pending = sys.exc_info()[1]
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                text = "Direct page geometry worker termination could not be confirmed."
                if isinstance(pending, GeometryCancelled):
                    raise GeometryCancelled("Page geometry cancelled. " + text) from None
                if isinstance(pending, GeometryError):
                    raise GeometryError(f"{pending} {text}") from None
                raise GeometryError(text) from None
