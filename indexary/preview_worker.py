"""PDFium render subprocess. No GUI, network, shell or active PDF features."""
from __future__ import annotations

from contextlib import closing
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import struct
import sys
import zlib

from .gui_logic import safe_open_target
from .visual_preview import MAX_EDGE, MAX_SOURCE, PNG_SIGNATURE, PreviewError


def _chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))


def _rgb_png(width: int, height: int, stride: int, pixels: bytes) -> bytes:
    row_bytes = width * 3
    filtered = bytearray((row_bytes + 1) * height)
    for row in range(height):
        start = row * (row_bytes + 1) + 1
        filtered[start:start + row_bytes] = pixels[row * stride:row * stride + row_bytes]
    return (PNG_SIGNATURE + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + _chunk(b"IDAT", zlib.compress(filtered, level=3)) + _chunk(b"IEND", b""))


def _identity(st: os.stat_result) -> tuple[int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _ordinary(st: os.stat_result) -> bool:
    return stat.S_ISREG(st.st_mode) and not (getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _snapshot(path: Path, digest: str) -> bytes:
    try:
        path = safe_open_target(path)
        if path.suffix.lower() != ".pdf":
            raise PreviewError("Rendered page preview is supported for PDF only.")
        expected = path.lstat()
        if not _ordinary(expected):
            raise PreviewError("Original is not a supported local regular file.")
        if expected.st_size > MAX_SOURCE:
            raise PreviewError("Original exceeds the 64 MiB page-preview limit.")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            # Best-effort local identity check, not a race-proof adversarial filesystem
            # sandbox. The renderer sees only bytes whose hash matches our index.
            current = safe_open_target(path).lstat()
            if not _ordinary(opened) or not _ordinary(current) or _identity(opened) != _identity(expected) or _identity(current) != _identity(expected):
                raise PreviewError("Original changed or was replaced before previewing. Rescan it first.")
            data = stream.read(MAX_SOURCE + 1)
            if _identity(os.fstat(stream.fileno())) != _identity(opened):
                raise PreviewError("Original changed while reading. Rescan before previewing.")
    except (OSError, ValueError) as exc:
        if isinstance(exc, PreviewError):
            raise
        raise PreviewError("Original is missing or not a supported local regular file.") from None
    if len(data) > MAX_SOURCE:
        raise PreviewError("Original exceeds the 64 MiB page-preview limit.")
    if hashlib.sha256(data).hexdigest() != digest:
        raise PreviewError("Original has changed since indexing. Rescan before previewing.")
    return data


def _mapping(pdfium, raw, source_page, bitmap, page, digest):
    """Same rendered byte snapshot, actual provider corners. Unknown mapping
    remains ordinary image preview, never guessed geometry."""
    from .pdf_geometry import PROVIDER_VERSION, PDFIUM_VERSION, COORDINATES, valid_box
    if (os.name != "nt" or str(pdfium.PYPDFIUM_INFO) != PROVIDER_VERSION
            or str(pdfium.PDFIUM_INFO) != PDFIUM_VERSION):
        return None
    try:
        bbox = list(source_page.get_bbox())
        rotation = source_page.get_rotation()
        if not valid_box(bbox) or rotation not in (0, 90, 180, 270):
            return None
        left,bottom,right,top = bbox
        corners = []
        for x,y in ((left,bottom),(right,bottom),(right,top),(left,top)):
            px, py = ctypes.c_int(), ctypes.c_int()
            if not raw.FPDF_PageToDevice(source_page,0,0,bitmap.width,bitmap.height,0,
                                         x,y,ctypes.byref(px),ctypes.byref(py)):
                return None
            corners.append([px.value,py.value])
        return {"page":page,"sha256":digest,"provider_version":PROVIDER_VERSION,
                "pdfium_version":PDFIUM_VERSION,"coordinates":COORDINATES,
                "bbox":bbox,"rotation":rotation,"size":[bitmap.width,bitmap.height],
                "corners":corners}
    except Exception:
        return None


def render(path: Path, digest: str, page: int, max_edge: int, *, include_mapping=False, strict_local=False):
    if not 1 <= page <= 100_000 or not 128 <= max_edge <= MAX_EDGE:
        raise PreviewError("Invalid page or image limit.")
    if (include_mapping or strict_local) and os.name == "nt":
        from .ocr import _local_stat
        try:
            _local_stat(path)
        except (OSError, ValueError):
            raise PreviewError("Original is not an admitted local PDF.") from None
    data = _snapshot(path, digest)
    try:
        import pypdfium2 as pdfium
        import pypdfium2.raw as raw
    except ImportError:
        raise PreviewError("Offline PDF page renderer is not included in this build. Extracted text is still available.") from None
    try:
        with pdfium.PdfDocument(data) as document:
            if page > len(document):
                raise PreviewError("PDF page is outside the document.")
            with closing(document[page - 1]) as source_page:
                width, height = source_page.get_size()
                if not all(math.isfinite(x) and x > 0 for x in (width, height)):
                    raise PreviewError("PDF page has invalid dimensions.")
                scale = min(4.0, (max_edge - 1) / max(width, height))
                if math.ceil(min(width, height) * scale) < 1:
                    raise PreviewError("PDF page has invalid proportions.")
                # Plain rendering only: no form environment, action execution, JS,
                # external URLs or interactive annotations. RGB white paper.
                with closing(source_page.render(scale=scale, fill_color=(255, 255, 255, 255),
                                        force_bitmap_format=raw.FPDFBitmap_BGR,
                                        rev_byteorder=True, draw_annots=False,
                                        limit_image_cache=True)) as bitmap:
                    if not 0 < bitmap.width <= max_edge or not 0 < bitmap.height <= max_edge:
                        raise PreviewError("PDF page exceeded bitmap bounds.")
                    png = _rgb_png(bitmap.width, bitmap.height, bitmap.stride, bytes(bitmap.buffer))
                    if include_mapping:
                        return png, _mapping(pdfium, raw, source_page, bitmap, page, digest)
                    return png
    except PreviewError:
        raise
    except Exception:
        raise PreviewError("PDF page could not be rendered. Password-protected, damaged or unsupported content may require a separate viewer.") from None


def main(args: list[str] | None = None) -> int:
    args = sys.argv[1:] if args is None else args
    if len(args) not in (4,5) or (len(args)==5 and args[4] not in ("--mapped","--local")):
        return 2
    include_mapping = len(args)==5 and args[4]=="--mapped"
    strict_local = len(args)==5 and args[4]=="--local"
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_CPU, (20, 20))
        resource.setrlimit(resource.RLIMIT_FSIZE, (20 * 1024 * 1024, 20 * 1024 * 1024))
    except (ImportError, OSError, ValueError):
        pass
    try:
        value = render(Path(args[0]), args[1], int(args[2]), int(args[3]), include_mapping=include_mapping,strict_local=strict_local)
        if include_mapping:
            png, mapping = value
            metadata = json.dumps(mapping, allow_nan=False, separators=(",", ":")).encode("ascii")
            if len(metadata)>1024:
                raise PreviewError("Page transform exceeded its output limit.")
            sys.stdout.buffer.write(b"OKMAP\n" + struct.pack(">I",len(metadata)) + metadata + png)
        else:
            sys.stdout.buffer.write(b"OK\n" + value)
        return 0
    except PreviewError as exc:
        sys.stdout.buffer.write(b"ERROR\n" + str(exc).encode("utf-8"))
        return 1
    except Exception:
        sys.stdout.buffer.write(b"ERROR\nThe PDF page renderer failed.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
