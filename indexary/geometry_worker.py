"""PDFium text-region worker; raw page canvas geometry, no layout inference."""
from __future__ import annotations

from contextlib import closing
import ctypes
import json
import os
from pathlib import Path
import sys

from .pdf_geometry import (COORDINATES, GeometryError, MAX_MAP_BYTES, MAX_NATIVE_CHARS,
                           MAX_REGIONS, MAX_REGION_TEXT, PDFIUM_VERSION, PROVIDER,
                           PROVIDER_VERSION, valid_box, validate_geometry)
from .preview_worker import _snapshot, PreviewError


def _bounded_text(raw, textpage, box, remaining):
    # Native size query BEFORE allocation; PDFium helper ordinarily allocates
    # whatever size the provider reports. Cap UTF-16 units as well as chars.
    left, bottom, right, top = box
    args = (textpage, left, top, right, bottom)
    n = raw.FPDFText_GetBoundedText(*args, None, 0)
    if n < 0:
        raise GeometryError("PDFium could not read one text rectangle.")
    if n > remaining:
        return None
    if n == 0:
        return ""
    buffer = (ctypes.c_ushort * n)()
    actual = raw.FPDFText_GetBoundedText(*args, buffer, n)
    if not 0 <= actual <= n:
        raise GeometryError("PDFium returned an invalid text length.")
    return bytes(buffer)[:actual*2].decode("utf-16-le", "replace").rstrip("\x00").replace("\x00", "\ufffd")


def geometry(path: Path, digest: str, page: int) -> dict:
    if os.name != "nt":
        raise GeometryError("Local PDF geometry is qualified on Windows only.")
    if type(page) is not int or not 1 <= page <= 1000:
        raise GeometryError("Invalid selected PDF page.")
    from .ocr import _local_stat
    try:
        _local_stat(path)
        data = _snapshot(path, digest)
    except (OSError, ValueError, PreviewError):
        raise GeometryError("Original is missing, changed, or not an admitted local PDF.") from None
    try:
        import pypdfium2 as pdfium
        import pypdfium2.raw as raw
    except ImportError:
        raise GeometryError("Local PDFium geometry provider is not included.") from None
    if str(pdfium.PYPDFIUM_INFO) != PROVIDER_VERSION or str(pdfium.PDFIUM_INFO) != PDFIUM_VERSION:
        raise GeometryError("Local PDFium provider version is not qualified.")
    try:
        with pdfium.PdfDocument(data) as document:
            if page > len(document):
                raise GeometryError("Selected PDF page is outside the document.")
            with closing(document[page-1]) as source_page:
                bbox = list(source_page.get_bbox())
                rotation = source_page.get_rotation()
                if not valid_box(bbox) or rotation not in (0, 90, 180, 270):
                    raise GeometryError("PDF page has invalid coordinates.")
                with closing(source_page.get_textpage()) as textpage:
                    count = textpage.count_chars()
                    if count < 0:
                        raise GeometryError("PDFium could not count native characters.")
                    result = {"provider": PROVIDER, "provider_version": PROVIDER_VERSION,
                              "pdfium_version": PDFIUM_VERSION, "coordinates": COORDINATES,
                              "page": page, "source_sha256": digest, "page_bbox": bbox,
                              "rotation": rotation, "native_chars": count, "regions_reported": None,
                              "status": "partial", "reason": "character_limit", "regions": []}
                    if count > MAX_NATIVE_CHARS:
                        return validate_geometry(result, page, digest)
                    if count == 0:
                        result.update(status="no_text", reason="no_native_text", regions_reported=0)
                        return validate_geometry(result, page, digest)
                    reported = textpage.count_rects()
                    if reported < 0:
                        raise GeometryError("PDFium could not count text rectangles.")
                    result["regions_reported"] = reported
                    if reported == 0:
                        result["reason"] = "no_regions"
                        return validate_geometry(result, page, digest)
                    remaining = MAX_REGION_TEXT
                    for index in range(min(reported, MAX_REGIONS)):
                        box = list(textpage.get_rect(index))
                        if not valid_box(box):
                            raise GeometryError("PDFium returned an invalid text rectangle.")
                        text = _bounded_text(raw, textpage, box, remaining)
                        if text is None:
                            result["reason"] = "text_limit"
                            break
                        remaining -= len(text.encode("utf-16-le")) // 2
                        result["regions"].append({"index": index, "bbox": box, "text": text})
                    else:
                        if reported > MAX_REGIONS:
                            result["reason"] = "region_limit"
                        else:
                            result.update(status="ok", reason=None)
                    return validate_geometry(result, page, digest)
    except GeometryError:
        raise
    except Exception:
        raise GeometryError("PDF geometry unavailable for this damaged, encrypted or unsupported page.") from None


def main(args=None) -> int:
    args = sys.argv[1:] if args is None else args
    if len(args) != 3:
        return 2
    try:
        value = geometry(Path(args[0]), args[1], int(args[2]))
        data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(data) + 3 > MAX_MAP_BYTES:
            raise GeometryError("Page geometry exceeded output limit.")
        sys.stdout.buffer.write(b"OK\n" + data)
        return 0
    except GeometryError as exc:
        sys.stdout.buffer.write(b"ERROR\n" + str(exc).encode("utf-8"))
        return 1
    except Exception:
        sys.stdout.buffer.write(b"ERROR\nThe PDF page geometry worker failed.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
