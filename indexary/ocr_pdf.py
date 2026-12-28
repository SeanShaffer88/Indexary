"""Pure, explicit one-pass enrichment of an existing PDF extraction.

No indexing, source writes, persistent raster, automatic OCR, or replacement
of existing PDF text. Every rendered page must verify the supplied source SHA.
The caller must revalidate this same source and CAS its previous extraction
immediately before publication. A failed or cancelled pass returns no new data.
"""
from __future__ import annotations

import copy
import re
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Callable

from .extractors import MAX_PDF_PAGES, MAX_SECTION_CHARS, MAX_SECTIONS, MAX_TOTAL_CHARS, MAX_WARNINGS
from .ocr import OCRCapability, TesseractOCR, _local_stat

MAX_PASS_PAGES = 8
MAX_PASS_SECONDS = 90.0
MAX_RENDER_SECONDS = 20.0
MAX_RECOGNIZE_SECONDS = 20.0
RENDER_EDGE = 2400
OCR_PROVIDER = "tesseract-local"
RENDERER = "indexary-pdfium-preview-v1"
OCR_WARNING_PREFIX = "Local OCR:"
SUPPLEMENTAL_SCOPE = "whole-page-supplemental"
SUPPLEMENTAL_KIND = "ocr_supplemental_page"
SUPPLEMENTAL_SOURCE = "ocr_supplemental"


def supplemental_label(page: int) -> str:
    return f"PDF page {page} (supplemental OCR)"


def supplemental_pages(extracted: dict) -> tuple[int, ...]:
    """Successful native-text pages not previously explicitly OCR'd.

    Eligibility is not image detection: the user chooses a page after review.
    Reject inconsistent native/provenance records, never infer unknown pages.
    """
    if (not isinstance(extracted, dict) or extracted.get("format") != "pdf"
            or extracted.get("stale") or extracted.get("status") not in ("ok", "partial", "needs_ocr")):
        return ()
    meta, sections = extracted.get("metadata"), extracted.get("sections")
    if not isinstance(meta, dict) or not isinstance(sections, list):
        return ()
    count = meta.get("page_count")
    if type(count) is not int or count < 1:
        return ()
    empty, failed = meta.get("pages_without_text", []), meta.get("failed_pages", [])
    for values in (empty, failed):
        if (not isinstance(values, list) or any(type(n) is not int or not 1 <= n <= min(count, MAX_PDF_PAGES) for n in values)
                or len(set(values)) != len(values)):
            return ()
    native, seen = set(), set()
    for section in sections:
        if not isinstance(section, dict) or not isinstance(section.get("text"), str):
            return ()
        if section.get("kind") != "page":
            continue
        page = _page_number(section)
        if page is None or page > min(count, MAX_PDF_PAGES) or page in seen:
            return ()
        seen.add(page)
        if section["text"].strip():
            native.add(page)
    native -= set(empty) | set(failed)
    records = meta.get("ocr_supplemental_pages", [])
    completed = meta.get("ocr_supplemental_completed_pages", [])
    if (not isinstance(records, list) or not isinstance(completed, list)
            or len(records) != len(completed) or len(records) > MAX_PDF_PAGES
            or any(type(n) is not int or n not in native for n in completed)
            or len(set(completed)) != len(completed)
            or any(not isinstance(r, dict) or type(r.get("page")) is not int
                   or r.get("scope") != SUPPLEMENTAL_SCOPE for r in records)
            or [r["page"] for r in records] != completed):
        return ()
    return tuple(sorted(native - set(completed)))

NATIVE_EMPTY_WARNING = "Some PDF pages contain no extractable text; OCR may be needed."


class OCRPassError(ValueError):
    """Pass refused or failed; retain previous committed extraction."""


class OCRPassCancelled(OCRPassError):
    """User cancellation; discard this pass, preserve earlier committed data."""


class OCRPassTimeout(OCRPassError):
    """Pass deadline reached; discard this pass, preserve earlier data."""


def _page_number(section: dict) -> int | None:
    locator = section.get("locator")
    page = locator.get("page") if isinstance(locator, dict) else None
    return page if type(page) is int and page > 0 else None


def _render(path: Path, digest: str, page: int, *, workspace: Path,
            timeout: float, cancel: Callable[[], bool] | None) -> bytes:
    # Lazy optional renderer: ordinary extraction never loads a PDFium worker.
    try:
        from .visual_preview import PreviewCancelled, PreviewError, render_pdf_page
    except ImportError:
        raise OCRPassError("The local PDF page renderer is unavailable.") from None
    try:
        # Explicit OCR reads only an admitted local original and uses an
        # admitted local workspace for the renderer's transient output.
        path = Path(path)
        workspace = Path(workspace)
        if path.suffix.casefold() != ".pdf":
            raise OCRPassError("OCR source is not a PDF.")
        _local_stat(path)
        _local_stat(workspace, directory=True)
        return render_pdf_page(path, digest, page, workspace=workspace,
                               timeout=timeout, cancel=cancel, max_edge=RENDER_EDGE)
    except PreviewCancelled:
        raise OCRPassCancelled("OCR cancelled; previous extraction retained.") from None
    except (PreviewError, OSError, ValueError):
        raise OCRPassError(f"PDF OCR page {page} could not be rendered; previous extraction retained.") from None


def _renderer_version() -> str | None:
    try:
        return version("pypdfium2")[:64]
    except PackageNotFoundError:
        return None


def _capability(provider: TesseractOCR) -> OCRCapability:
    try:
        cap = provider.capability()
    except (OSError, ValueError):
        raise OCRPassError("Configured local OCR capability is unavailable.") from None
    if (not cap.available or not cap.version or not cap.language
            or not re.fullmatch(r"[0-9a-f]{64}", cap.executable_sha256)
            or not re.fullmatch(r"[0-9a-f]{64}", cap.model_sha256)):
        raise OCRPassError("Configured local OCR capability is unavailable or unverified.")
    return cap


def enrich_pdf_ocr(
    extracted: dict, path: Path, expected_sha256: str, provider: TesseractOCR,
    *, workspace: Path, cancel: Callable[[], bool] | None = None,
    progress: Callable[[int, int, int], None] | None = None,
    supplemental_page: int | None = None,
) -> dict:
    """Return independent common extraction, or raise without publishing.

    Invoke only after explicit opt-in. Existing native text and earlier OCR
    remain untouched. At most eight new empty pages per successful pass; if
    more remain, caller may request a later pass. Any attempted-page failure
    (including timeout/cancel or changed capability) discards this invocation.
    Successful no-text recognition is recorded as such, not as proof a page
    is blank or fully transcribed. No OCR is attempted on failed/unvisited
    native pages. The default pass skips pages with nonempty text; one
    explicitly selected, successful native page can receive separate whole-page
    supplemental recognition without replacing the original text.
    """
    deadline = time.monotonic() + MAX_PASS_SECONDS

    def remaining() -> float:
        if cancel is not None and cancel():
            raise OCRPassCancelled("OCR cancelled; previous extraction retained.")
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise OCRPassTimeout("OCR pass time limit reached; previous extraction retained.")
        return seconds

    remaining()
    if (not isinstance(extracted, dict) or extracted.get("format") != "pdf"
            or extracted.get("status") not in ("ok", "partial", "needs_ocr")
            or not isinstance(expected_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)):
        raise OCRPassError("OCR needs a verified, successfully extracted PDF.")
    metadata = extracted.get("metadata")
    sections = extracted.get("sections")
    warnings = extracted.get("warnings")
    if (not isinstance(metadata, dict) or not isinstance(sections, list)
            or len(sections) > MAX_SECTIONS or not isinstance(warnings, list)
            or len(warnings) > MAX_WARNINGS or any(not isinstance(w, str) for w in warnings)):
        raise OCRPassError("Previous PDF extraction is invalid.")
    page_count = metadata.get("page_count")
    empty = metadata.get("pages_without_text", [])
    if (type(page_count) is not int or page_count < 1 or not isinstance(empty, list)
            or len(empty) > MAX_PDF_PAGES
            or any(type(n) is not int or not 1 <= n <= min(page_count, MAX_PDF_PAGES) for n in empty)
            or len(set(empty)) != len(empty)):
        raise OCRPassError("Previous PDF page accounting is invalid.")
    if supplemental_page is not None and (type(supplemental_page) is not int or supplemental_page <= 0):
        raise OCRPassError("Choose one valid PDF page for supplemental OCR.")
    native_empty: set[int] = set()
    with_text: set[int] = set()
    prior_sections: set[int] = set()
    total_chars = 0
    for section in sections:
        if not isinstance(section, dict) or not isinstance(section.get("text"), str):
            raise OCRPassError("Previous PDF section is invalid.")
        text = section["text"]
        total_chars += len(text)
        if len(text) > MAX_SECTION_CHARS or total_chars > MAX_TOTAL_CHARS:
            raise OCRPassError("Previous PDF extraction exceeds its text limit.")
        page = _page_number(section)
        if page is not None:
            if text.strip():
                with_text.add(page)
            elif section.get("kind") == "page":
                native_empty.add(page)
            if section.get("kind") == "ocr_page":
                if page in prior_sections or not text.strip():
                    raise OCRPassError("Previous OCR page record is invalid.")
                prior_sections.add(page)
    if not set(empty) <= (native_empty | with_text):
        raise OCRPassError("Native PDF empty-page accounting is incomplete.")
    prior = metadata.get("ocr_pages", [])
    if not isinstance(prior, list) or len(prior) > len(empty):
        raise OCRPassError("Previous OCR page provenance is invalid.")
    done: set[int] = set()
    prior_ok: set[int] = set()
    for record in prior:
        if not isinstance(record, dict):
            raise OCRPassError("Previous OCR page provenance is invalid.")
        page = record.get("page")
        if (type(page) is not int or page not in empty or page in done
                or record.get("source_sha256") != expected_sha256
                or record.get("status") not in ("ok", "no_text")
                or record.get("provider") != OCR_PROVIDER or record.get("renderer") != RENDERER
                or not isinstance(record.get("version"), str) or not record["version"]
                or not isinstance(record.get("language"), str) or not record["language"]
                or any(not isinstance(record.get(key), str) or not re.fullmatch(r"[0-9a-f]{64}", record[key])
                       for key in ("executable_sha256", "model_sha256"))
                or type(record.get("truncated")) is not bool
                or (record["status"] == "no_text" and record["truncated"])):
            raise OCRPassError("Previous OCR page provenance does not match this source.")
        done.add(page)
        if record["status"] == "ok":
            prior_ok.add(page)
    completed = metadata.get("ocr_completed_pages", sorted(done))
    if (prior_sections != prior_ok or not isinstance(completed, list)
            or any(type(n) is not int for n in completed)
            or completed != sorted(done)):
        raise OCRPassError("Previous OCR text and provenance disagree.")
    # Supplemental provenance is independent of the original empty-page pass.
    # Validate even on repeats, without invoking the provider.
    supplement = metadata.get("ocr_supplemental_pages", [])
    supplement_done = metadata.get("ocr_supplemental_completed_pages", [])
    if (not isinstance(supplement, list) or not isinstance(supplement_done, list)
            or len(supplement) != len(supplement_done) or len(supplement) > MAX_PDF_PAGES
            or any(type(n) is not int for n in supplement_done)
            or len(set(supplement_done)) != len(supplement_done)):
        raise OCRPassError("Previous supplemental OCR provenance is invalid.")
    native_candidates = supplemental_pages({**extracted, "metadata": {
        **metadata, "ocr_supplemental_pages": [], "ocr_supplemental_completed_pages": []}})
    supplemental_ok = set()
    for page, record in zip(supplement_done, supplement):
        if (not isinstance(record, dict) or type(record.get("page")) is not int or record["page"] != page
                or page not in native_candidates or record.get("scope") != SUPPLEMENTAL_SCOPE
                or record.get("source_sha256") != expected_sha256 or record.get("provider") != OCR_PROVIDER
                or record.get("renderer") != RENDERER or record.get("status") not in ("ok", "no_text")
                or any(not isinstance(record.get(k), str) or not record[k] for k in ("version", "language"))
                or any(not isinstance(record.get(k), str) or not re.fullmatch(r"[0-9a-f]{64}", record[k])
                       for k in ("executable_sha256", "model_sha256"))
                or type(record.get("truncated")) is not bool
                or (record["status"] == "no_text" and record["truncated"])):
            raise OCRPassError("Previous supplemental OCR provenance does not match this source.")
        if record["status"] == "ok":
            supplemental_ok.add(page)
    found = set()
    for section in sections:
        if section.get("kind") == SUPPLEMENTAL_KIND:
            page = _page_number(section)
            if (page not in supplemental_ok or page in found or not section["text"].strip()
                    or section["locator"] != {"page": page, "source": SUPPLEMENTAL_SOURCE}
                    or section.get("label") != supplemental_label(page)):
                raise OCRPassError("Previous supplemental OCR text and provenance disagree.")
            found.add(page)
    if found != supplemental_ok:
        raise OCRPassError("Previous supplemental OCR text and provenance disagree.")
    if supplemental_page is not None:
        if supplemental_page in supplement_done:
            return copy.deepcopy(extracted)
        if supplemental_page not in native_candidates:
            raise OCRPassError("Supplemental OCR requires a successfully extracted page with native text.")
        pending = [supplemental_page]
        done = set(supplement_done)
    else:
        pending = [page for page in sorted(empty) if page not in done and page not in with_text]
    result = copy.deepcopy(extracted)
    if not pending:
        return result
    if len(sections) >= MAX_SECTIONS or total_chars >= MAX_TOTAL_CHARS:
        raise OCRPassError("No further OCR text fits the existing document extraction limits.")

    pinned = _capability(provider)
    remaining()
    renderer_version = _renderer_version()
    new_sections = result["sections"]
    new_metadata = result["metadata"]
    records = new_metadata.setdefault("ocr_supplemental_pages" if supplemental_page is not None else "ocr_pages", [])
    # Empty pages have actual 1-based native locators. Keep baseline sections
    # untouched and append independent OCR sections with distinct provenance.
    scheduled = pending[:MAX_PASS_PAGES]
    new_count = 0
    for page in scheduled:
        budget = remaining()
        if _capability(provider) != pinned:
            raise OCRPassError("Local OCR capability changed; previous extraction retained.")
        budget = remaining()
        png = _render(path, expected_sha256, page, workspace=workspace, cancel=cancel,
                      timeout=min(MAX_RENDER_SECONDS, budget))
        budget = remaining()
        try:
            recognized = provider.recognize_png(png, timeout=min(MAX_RECOGNIZE_SECONDS, budget),
                                                cancel=cancel)
        except (OSError, ValueError):
            raise OCRPassError(f"PDF OCR page {page} recognition failed; previous extraction retained.") from None
        finally:
            # No retained image, and no cached PDF raster reference in data.
            del png
        remaining()
        if recognized.status == "cancelled":
            raise OCRPassCancelled("OCR cancelled; previous extraction retained.")
        if recognized.status == "timeout":
            raise OCRPassTimeout(f"PDF OCR page {page} timed out; previous extraction retained.")
        if recognized.status not in ("ok", "no_text"):
            raise OCRPassError(f"PDF OCR page {page} recognition failed ({recognized.status}); previous extraction retained.")
        if _capability(provider) != pinned:
            raise OCRPassError("Local OCR capability changed; previous extraction retained.")
        remaining()
        text = recognized.text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8").strip()
        if (recognized.status == "ok") != bool(text):
            raise OCRPassError("Local OCR output status and text disagree; previous extraction retained.")
        truncated = False
        if recognized.status == "ok":
            allowed = min(MAX_SECTION_CHARS, MAX_TOTAL_CHARS - total_chars)
            if allowed <= 0 or len(new_sections) >= MAX_SECTIONS:
                raise OCRPassError("OCR text exceeds the document extraction limit; previous extraction retained.")
            if len(text) > allowed:
                text = text[:allowed]
                truncated = True
            if supplemental_page is not None:
                new_sections.append({"kind": SUPPLEMENTAL_KIND, "label": supplemental_label(page),
                                     "locator": {"page": page, "source": SUPPLEMENTAL_SOURCE}, "text": text})
            else:
                new_sections.append({"kind": "ocr_page", "label": f"PDF page {page} (OCR)",
                                     "locator": {"page": page, "source": "ocr"}, "text": text})
            total_chars += len(text)
            with_text.add(page)
        records.append({
            "page": page, "status": recognized.status,
            "provider": OCR_PROVIDER, "version": pinned.version,
            "language": pinned.language, "executable_sha256": pinned.executable_sha256,
            "model_sha256": pinned.model_sha256, "source_sha256": expected_sha256,
            "renderer": RENDERER, "renderer_version": renderer_version,
            "truncated": truncated,
        })
        if supplemental_page is not None:
            records[-1]["scope"] = SUPPLEMENTAL_SCOPE
        done.add(page)
        new_count += 1
        if progress is not None:
            progress(page, new_count, len(scheduled))
        # A successful capped pass may publish these completed pages; if more
        # text can no longer fit, leave later pages pending, never fabricate
        # success for them. An attempted-page failure still discards the pass.
        if total_chars >= MAX_TOTAL_CHARS or len(new_sections) >= MAX_SECTIONS:
            break
    remaining()
    if supplemental_page is not None:
        # Preserve native extraction status (supplemental OCR is a second
        # observation of the same successfully indexed physical page).
        new_metadata["ocr_supplemental_completed_pages"] = [r["page"] for r in records]
        if len(warnings) < MAX_WARNINGS:
            suffix = " No text recognized." if records[-1]["status"] == "no_text" else ""
            if records[-1]["truncated"]:
                suffix += " OCR text truncated by extraction limits."
            result["warnings"].append(
                f"{OCR_WARNING_PREFIX} supplemental whole-page recognition for page {supplemental_page}; "
                "native text unchanged; OCR may duplicate native text or contain errors." + suffix)
        return result
    new_metadata["ocr_completed_pages"] = sorted(done)
    remaining_pages = [page for page in sorted(empty) if page not in done and page not in with_text]
    unresolved = [page for page in sorted(empty) if page not in with_text]
    has_truncation = any(record.get("truncated") for record in records)
    # OCR is a best-effort text recognition layer, not proof that each visual
    # character was captured. Never promote a native extraction status to ok
    # based on OCR. The original native pages_without_text stays immutable.
    other_warnings = [warning for warning in warnings
                      if warning != NATIVE_EMPTY_WARNING and not warning.startswith(OCR_WARNING_PREFIX)]
    if with_text or other_warnings or metadata.get("failed_pages") or page_count > MAX_PDF_PAGES:
        result["status"] = "partial"
    else:
        result["status"] = "needs_ocr"
    new_warnings = list(warnings)
    summary = (f"{OCR_WARNING_PREFIX} {len(done)} page(s) with no native extracted text completed; "
               f"{len(remaining_pages)} pending; {len(unresolved)} still have no recognized text.")
    if has_truncation:
        summary += " Some OCR text was truncated by extraction limits."
    if len(new_warnings) < MAX_WARNINGS:
        new_warnings.append(summary)
    result["warnings"] = new_warnings
    return result
