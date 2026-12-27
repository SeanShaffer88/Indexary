"""Optional local OCR for one already-rendered PNG page.

No discovery, network, installation, PDF parsing, durable image copies, or
automatic indexing. The caller explicitly configures a trusted executable and
model directory, then owns document/page budgets and native-text precedence.
The process is time and I/O bounded, not a security sandbox or memory quota.
"""
from __future__ import annotations

import hashlib
import ctypes
import math
import os
import re
import struct
import stat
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


def _ordinary_local_path(path: Path) -> bool:
    """Lexical Windows path admission without probing a potentially remote path."""
    # Windows-first qualification. Refuse unsupported platform filesystem
    # semantics instead of claiming a remote POSIX mount is offline.
    if os.name != "nt":
        return False
    if not re.fullmatch(r"[A-Za-z]:", path.drive) or path.root != "\\":
        return False
    for part in path.parts[1:]:
        if (part in (".", "..") or part.endswith((".", " ")) or
                re.search(r'[:<>|"\x00-\x1f?*]', part) or
                re.match(r"(?i)^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9\u00b9\u00b2\u00b3]|LPT[1-9\u00b9\u00b2\u00b3])(?:\.|$)", part)):
            return False
    return True


def _drive_is_local(root: str) -> bool:
    # GetDriveTypeW asks Windows for the drive category; do not stat a mapped
    # remote/unknown drive or UNC path. Only fixed/removable local volumes.
    try:
        kernel = ctypes.windll.kernel32
        if kernel.GetDriveTypeW(root) not in (2, 3):
            return False
        # Reject SUBST/DOS aliases and redirectors even if their drive type
        # claims fixed. Admit ordinary disk-volume drive letters only.
        target = ctypes.create_unicode_buffer(4096)
        if not kernel.QueryDosDeviceW(root[:2], target, len(target)):
            return False
        return bool(re.fullmatch(r"\\Device\\HarddiskVolume[0-9]+", target.value, re.I))
    except (AttributeError, OSError):
        return False


def _local_component_stat(path: Path) -> os.stat_result:
    # GetFileAttributesW returns a reparse point's attribute bit before
    # lstat; Windows may resolve non-name-surrogate reparse types in lstat.
    attributes = ctypes.windll.kernel32.GetFileAttributesW(str(path))
    if attributes in (-1, 0xFFFFFFFF) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError("OCR configuration contains an unavailable or reparse component.")
    return os.lstat(path)


def _local_stat(path: Path, *, directory: bool = False) -> os.stat_result:
    if not _ordinary_local_path(path) or not _drive_is_local(path.anchor):
        raise OSError("OCR configuration is not an admitted local drive path.")
    # Inspect each component without following its reparse point. This includes
    # directory junctions, symlinks, mount points, and placeholder endpoints.
    current = Path(path.anchor)
    metadata = _local_component_stat(current)
    for part in path.parts[1:]:
        if (not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode) or
                getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError("OCR configuration contains a nonlocal/reparse component.")
        current = current / part
        metadata = _local_component_stat(current)
    if (stat.S_ISLNK(metadata.st_mode) or
            getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError("OCR configuration contains a reparse endpoint.")
    if directory:
        if not stat.S_ISDIR(metadata.st_mode):
            raise OSError("OCR model directory is not a directory.")
    elif not stat.S_ISREG(metadata.st_mode) or not 0 < metadata.st_size <= MAX_TOOL_BYTES:
        raise OSError("OCR file is not a bounded regular file.")
    return metadata


def _file_identity(metadata: os.stat_result) -> tuple[int, ...]:
    return (metadata.st_dev, metadata.st_ino, metadata.st_size,
            metadata.st_mtime_ns, metadata.st_ctime_ns)


@dataclass(frozen=True)
class _Fingerprint:
    identity: tuple[int, ...]
    sha256: str


def _fingerprint(path: Path) -> _Fingerprint:
    metadata = _local_stat(path)
    expected = _file_identity(metadata)
    digest = hashlib.sha256()
    count = 0
    with path.open("rb") as source:
        handle_identity = _file_identity(os.fstat(source.fileno()))
        # Windows lstat and fstat can expose different ctime meanings (change
        # versus creation). Compare device/inode/size/mtime across APIs and
        # each API's full identity against itself before/after.
        if handle_identity[:4] != expected[:4]:
            raise OSError("OCR file changed before reading.")
        while chunk := source.read(min(64 * 1024, MAX_TOOL_BYTES - count + 1)):
            count += len(chunk)
            if count > MAX_TOOL_BYTES:
                raise OSError("OCR file grew beyond its byte limit.")
            digest.update(chunk)
        if count != metadata.st_size or _file_identity(os.fstat(source.fileno())) != handle_identity:
            raise OSError("OCR file changed while reading.")
    if _file_identity(_local_stat(path)) != expected:
        raise OSError("OCR file changed after reading.")
    return _Fingerprint(expected, digest.hexdigest())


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
    seen_palette = seen_transparency = idat_finished = False
    palette_entries = 0
    color = depth = -1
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
        if seen_pixels and kind != b"IDAT":
            idat_finished = True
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
        elif kind == b"PLTE":
            if (seen_palette or seen_pixels or seen_transparency or color in (0, 4)
                    or not 3 <= length <= 768 or length % 3):
                raise ValueError("PNG palette is invalid.")
            palette_entries = length // 3
            if color == 3 and palette_entries > (1 << depth):
                raise ValueError("PNG palette exceeds indexed color depth.")
            seen_palette = True
        elif kind == b"tRNS":
            valid = ((color == 0 and length == 2) or (color == 2 and length == 6)
                     or (color == 3 and seen_palette and 1 <= length <= palette_entries))
            if seen_transparency or seen_pixels or not valid:
                raise ValueError("PNG transparency is invalid.")
            seen_transparency = True
        elif kind == b"IDAT":
            if idat_finished or (color == 3 and not seen_palette):
                raise ValueError("PNG pixel chunks or palette order is invalid.")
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
        if os.name == "nt" and (not _ordinary_local_path(self.executable)
                                or not _ordinary_local_path(self.tessdata)
                                or self.executable.suffix.casefold() != ".exe"):
            raise ValueError("OCR needs ordinary local drive paths and a .exe engine.")
        if not re.fullmatch(r"[A-Za-z0-9_]{1,32}", language) or language.casefold() == "osd":
            raise ValueError("OCR needs one valid installed recognition language.")
        self.language = language
        self.model = self.tessdata / (language + ".traineddata")
        self._session: tuple[_Fingerprint, _Fingerprint] | None = None
        self._version = ""
        self._invalid = False

    def _snapshot(self) -> tuple[_Fingerprint, _Fingerprint]:
        _local_stat(self.tessdata, directory=True)
        return _fingerprint(self.executable), _fingerprint(self.model)

    def _unchanged(self) -> bool:
        try:
            return self._session is not None and self._snapshot() == self._session
        except OSError:
            return False

    def _unavailable(self, message: str) -> OCRCapability:
        return OCRCapability(False, language=self.language, warning=message)

    def capability(self) -> OCRCapability:
        """Pin one session's actual local engine/model bytes and identities.

        A new provider instance must explicitly establish a new session after
        either file changes. Rechecking provenance does not bless changed bytes.
        """
        if self._invalid:
            return self._unavailable("OCR engine/model session changed; configure a new session.")
        if self._session is not None:
            if not self._unchanged():
                self._invalid = True
                return self._unavailable("OCR engine/model session changed; configure a new session.")
        else:
            try:
                candidate = self._snapshot()
            except OSError:
                return self._unavailable("Configured local OCR engine or model is unavailable or not admitted.")
            status, output = _run_bounded([str(self.executable), "--version"], data=b"", timeout=5.0)
            version = output.decode("utf-8", "replace").splitlines()
            if status != "ok" or not version or not re.match(r"^tesseract\s+v?5\.", version[0], re.I):
                return self._unavailable("Configured OCR engine did not report Tesseract 5.")
            self._session = candidate
            self._version = version[0][:128]
            if not self._unchanged():
                self._invalid = True
                return self._unavailable("OCR engine/model changed during capability verification.")
        assert self._session is not None
        return OCRCapability(True, self._version, self._session[0].sha256,
                             self._session[1].sha256, self.language)

    def recognize_png(self, png: bytes, *, timeout: float = MAX_TIMEOUT,
                      cancel: Callable[[], bool] | None = None) -> OCRResult:
        if cancel is not None and cancel():
            return OCRResult("cancelled", warning="OCR was cancelled.")
        if self._invalid:
            return OCRResult("unavailable", warning="OCR engine/model session changed; configure a new session.")
        try:
            sanitized = _validated_png(png)
        except ValueError as error:
            return OCRResult("invalid_image", warning=str(error))
        capability = self.capability()
        if not capability.available:
            return OCRResult("unavailable", warning=capability.warning)
        # The Tesseract 5 CLI reads exactly this one PNG from stdin and writes
        # UTF-8 plain text to stdout; no filesystem path from the document.
        status, output = _run_bounded(
            [str(self.executable), "stdin", "stdout", "--tessdata-dir", str(self.tessdata),
             "-l", self.language, "--psm", "3", "--dpi", "200"],
            data=sanitized, timeout=timeout, cancel=cancel
        )
        if not self._unchanged():
            self._invalid = True
            return OCRResult("unavailable", warning="OCR engine/model changed during recognition; result discarded.")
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
