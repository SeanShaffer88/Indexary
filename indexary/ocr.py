"""Optional local OCR for one already-rendered PNG page.

No discovery, network, installation, PDF parsing, durable image copies, or
automatic indexing. The caller explicitly configures a trusted executable and
model directory, then owns document/page budgets and native-text precedence.
The process is time and I/O bounded, not a security sandbox or memory quota.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import struct
import subprocess
import threading
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

MAX_PNG_BYTES = 16 * 1024 * 1024
MAX_EDGE = 4096
MAX_PIXELS = 12_000_000
MAX_CHUNKS = 8192
MAX_TEXT_BYTES = 256 * 1024
MAX_ERROR_BYTES = 32 * 1024
MAX_TIMEOUT = 20.0
MAX_TOOL_BYTES = 128 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True)
class OCRResult:
    # ok, no_text, unavailable, invalid_image, timeout, limit, cancelled, failed.
    status: str
    text: str = ""
    warning: str = ""


@dataclass(frozen=True)
class OCRCapability:
    available: bool
    version: str = ""
    executable_sha256: str = ""
    model_sha256: str = ""
    language: str = ""
    warning: str = ""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(64 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _validated_png(data: bytes) -> bytes:
    """Validate bounded PNG framing, retaining only pixel-critical chunks.

    Drop ancillary metadata (including compressed text/profile data) before
    calling the decoder. Preserve transparency. This is not full image
    decompression validation; the native decoder still handles IDAT.
    """
    if not isinstance(data, bytes) or len(data) > MAX_PNG_BYTES:
        raise ValueError("PNG exceeds byte limit or is not a byte string.")
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("OCR requires rendered PNG bytes.")
    pos = len(PNG_SIGNATURE)
    chunks = 0
    seen_header = seen_pixels = seen_end = False
    clean = bytearray(PNG_SIGNATURE)
    view = memoryview(data)
    while pos + 12 <= len(data):
        chunks += 1
        if chunks > MAX_CHUNKS:
            raise ValueError("PNG exceeds chunk limit.")
        length, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 12 + length
        if end > len(data):
            raise ValueError("PNG chunk is incomplete.")
        payload = view[pos + 8:end - 4]
        expected_crc = struct.unpack_from(">I", data, end - 4)[0]
        if zlib.crc32(payload, zlib.crc32(kind)) != expected_crc:
            raise ValueError("PNG chunk has invalid checksum.")
        if chunks == 1 and kind != b"IHDR":
            raise ValueError("PNG has no leading header.")
        if kind == b"IHDR":
            if seen_header or length != 13:
                raise ValueError("PNG header is invalid.")
            width, height, depth, color, compression, filt, interlace = struct.unpack(
                ">IIBBBBB", payload
            )
            if not (0 < width <= MAX_EDGE and 0 < height <= MAX_EDGE and width * height <= MAX_PIXELS):
                raise ValueError("PNG exceeds dimension or pixel limit.")
            valid_depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
            if depth not in valid_depths.get(color, ()) or compression or filt or interlace not in (0, 1):
                raise ValueError("PNG pixel format is invalid.")
            seen_header = True
        elif kind == b"IDAT":
            seen_pixels = True
        elif kind == b"IEND":
            if length or not seen_pixels or end != len(data):
                raise ValueError("PNG end is invalid.")
            seen_end = True
        elif kind in (b"acTL", b"fcTL", b"fdAT"):
            raise ValueError("Animated PNG is not supported.")
        elif kind not in (b"PLTE", b"tRNS") and (kind[0] & 32) == 0:
            raise ValueError("Unknown critical PNG chunk.")
        if kind in (b"IHDR", b"PLTE", b"IDAT", b"tRNS", b"IEND"):
            clean.extend(view[pos:end])
        pos = end
        if seen_end:
            break
    if not (seen_header and seen_pixels and seen_end):
        raise ValueError("PNG is incomplete.")
    return bytes(clean)


def _environment(executable: Path) -> dict[str, str]:
    # Avoid inherited TESSDATA_PREFIX, OpenMP settings, and PATH lookup.
    # Native DLLs are resolved from the explicitly trusted installation.
    env: dict[str, str] = {"OMP_THREAD_LIMIT": "1", "OMP_NUM_THREADS": "1"}
    if os.name == "nt":
        root = os.environ.get("SystemRoot", r"C:\Windows")
        env["SystemRoot"] = root
        env["WINDIR"] = root
        env["PATH"] = os.pathsep.join((str(executable.parent), str(Path(root) / "System32")))
        for name in ("TEMP", "TMP"):
            if value := os.environ.get(name):
                env[name] = value
    return env


def _run_bounded(args: list[str], *, data: bytes, timeout: float,
                 cancel: Callable[[], bool] | None = None,
                 output_limit: int = MAX_TEXT_BYTES,
                 error_limit: int = MAX_ERROR_BYTES,
                 ) -> tuple[str, bytes]:
    """Bound direct child input/output using drained pipes, with no temp image.

    A trusted Tesseract does not spawn descendants. This is not process-tree
    isolation for arbitrary executables. Stderr is intentionally never exposed
    in user warnings, where parser diagnostics might contain document data.
    """
    if not math.isfinite(timeout) or not 0 < timeout <= MAX_TIMEOUT:
        return "timeout", b""
    if cancel is not None and cancel():
        return "cancelled", b""
    try:
        process = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            shell=False, cwd=str(Path(args[0]).parent), env=_environment(Path(args[0])),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return "unavailable", b""
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    stdout = bytearray()
    stderr = bytearray()
    exceeded = threading.Event()
    io_failed = threading.Event()

    def send() -> None:
        try:
            with process.stdin as stream:
                stream.write(data)
        except BrokenPipeError:
            pass
        except OSError:
            io_failed.set()

    def drain(stream, target: bytearray, limit: int) -> None:
        try:
            with stream:
                while chunk := stream.read1(4096):
                    remaining = limit - len(target)
                    if len(chunk) > remaining:
                        target.extend(chunk[:remaining])
                        exceeded.set()
                        return
                    target.extend(chunk)
        except OSError:
            io_failed.set()

    threads = (
        threading.Thread(target=send, daemon=True),
        threading.Thread(target=drain, args=(process.stdout, stdout, output_limit), daemon=True),
        threading.Thread(target=drain, args=(process.stderr, stderr, error_limit), daemon=True),
    )
    deadline = time.monotonic() + timeout
    status = "ok"
    try:
        for thread in threads:
            thread.start()
        while process.poll() is None or any(thread.is_alive() for thread in threads):
            if exceeded.is_set():
                status = "limit"
                break
            if io_failed.is_set():
                status = "failed"
                break
            if cancel is not None and cancel():
                status = "cancelled"
                break
            if time.monotonic() >= deadline:
                status = "timeout"
                break
            time.sleep(0.02)
        if exceeded.is_set():
            status = "limit"
        elif io_failed.is_set() and status == "ok":
            status = "failed"
        elif status == "ok" and process.returncode != 0:
            status = "failed"
    finally:
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            status = "failed"
        for thread in threads:
            if thread.ident is not None:
                thread.join(timeout=0.3)
    if any(thread.is_alive() for thread in threads):
        status = "failed"
    return status, bytes(stdout) if status == "ok" else b""


class TesseractOCR:
    """Explicitly selected external engine; never resolves a command on PATH."""

    def __init__(self, executable: Path, tessdata: Path, language: str = "eng") -> None:
        self.executable = Path(executable)
        self.tessdata = Path(tessdata)
        if not self.executable.is_absolute() or not self.tessdata.is_absolute():
            raise ValueError("OCR needs explicitly configured absolute paths.")
        if not re.fullmatch(r"[A-Za-z0-9_]{1,32}", language) or language == "osd":
            raise ValueError("OCR needs one valid installed recognition language.")
        self.language = language
        self.model = self.tessdata / (language + ".traineddata")

    def _present(self) -> bool:
        try:
            return (self.executable.is_file() and self.tessdata.is_dir() and self.model.is_file()
                    and 0 < self.executable.stat().st_size <= MAX_TOOL_BYTES
                    and 0 < self.model.stat().st_size <= MAX_TOOL_BYTES)
        except OSError:
            return False

    def capability(self) -> OCRCapability:
        """Identify the configured local engine/model, not other installations."""
        if not self._present():
            return OCRCapability(False, language=self.language,
                                 warning="Configured OCR engine or language model is unavailable.")
        status, output = _run_bounded([str(self.executable), "--version"], data=b"", timeout=5.0)
        version = output.decode("utf-8", "replace").splitlines()
        if status != "ok" or not version or not re.match(r"^tesseract\s+v?5\.", version[0], re.I):
            return OCRCapability(False, language=self.language, warning="Configured OCR engine did not report Tesseract 5.")
        try:
            return OCRCapability(True, version[0][:128], _sha256(self.executable),
                                 _sha256(self.model), self.language)
        except OSError:
            return OCRCapability(False, language=self.language, warning="OCR engine/model provenance unavailable.")

    def recognize_png(self, png: bytes, *, timeout: float = MAX_TIMEOUT,
                      cancel: Callable[[], bool] | None = None) -> OCRResult:
        if not self._present():
            return OCRResult("unavailable", warning="Configured OCR engine or language model is unavailable.")
        try:
            sanitized = _validated_png(png)
        except ValueError as error:
            return OCRResult("invalid_image", warning=str(error))
        # The Tesseract 5 CLI reads exactly this one PNG from stdin and writes
        # UTF-8 plain text to stdout; no filesystem path from the document.
        status, output = _run_bounded(
            [str(self.executable), "stdin", "stdout", "--tessdata-dir", str(self.tessdata),
             "-l", self.language, "--psm", "3", "--dpi", "200"],
            data=sanitized, timeout=timeout, cancel=cancel
        )
        if status != "ok":
            messages = {
                "timeout": "OCR did not finish within the page time limit.",
                "limit": "OCR exceeded its output or diagnostic limit.",
                "cancelled": "OCR was cancelled.",
                "unavailable": "Configured OCR process could not start.",
                "failed": "OCR failed to recognize this page.",
            }
            return OCRResult(status, warning=messages[status])
        try:
            text = output.decode("utf-8", "strict").replace("\x00", "").strip()
        except UnicodeDecodeError:
            return OCRResult("failed", warning="OCR returned invalid UTF-8.")
        if not text:
            return OCRResult("no_text", warning="OCR recognized no text on this page.")
        return OCRResult("ok", text=text)
