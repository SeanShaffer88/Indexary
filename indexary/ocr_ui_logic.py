"""Presentation helpers for explicit, per-document optional OCR."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping
from .ocr_pdf import SUPPLEMENTAL_KIND, SUPPLEMENTAL_SOURCE, supplemental_pages
import re

# Keep the UI disclosure aligned with the library's bounded pass contract.
OCR_PASS_PAGES = 8
MAX_INDEXED_PDF_PAGES = 1000


def ocr_page_counts(doc: Mapping[str, Any] | None) -> tuple[set[int], set[int]]:
    if not doc or doc.get('format') != 'pdf' or doc.get('stale') or doc.get('status') not in ('ok', 'partial', 'needs_ocr'):
        return set(), set()
    metadata, source = doc.get('metadata'), doc.get('source')
    if not isinstance(metadata, Mapping) or not isinstance(source, Mapping) or not re.fullmatch(r'[0-9a-f]{64}', str(source.get('sha256', ''))):
        return set(), set()
    count, values = metadata.get('page_count'), metadata.get('pages_without_text', [])
    if type(count) is not int or count < 1 or not isinstance(values, list) or len(values) > MAX_INDEXED_PDF_PAGES:
        return set(), set()
    if any(type(n) is not int or not 1 <= n <= min(count,MAX_INDEXED_PDF_PAGES) for n in values) or len(set(values)) != len(values):
        return set(), set()
    empty = set(values)
    # No-text observations are completed too, even if no searchable section exists.
    provenance = metadata.get('ocr_pages', [])
    if not isinstance(provenance, list):
        return set(), set()
    if len(provenance) > len(empty) or any(not isinstance(record, Mapping) or type(record.get('page')) is not int or record['page'] not in empty for record in provenance):
        return set(), set()
    prior = {record['page'] for record in provenance}
    if len(prior) != len(provenance):
        return set(), set()
    completed = metadata.get('ocr_completed_pages', sorted(prior))
    if not isinstance(completed, list) or any(type(n) is not int or n not in empty for n in completed) or completed != sorted(prior):
        return set(), set()
    return empty, set(completed)


def eligible_ocr_pages(doc: Mapping[str, Any] | None) -> tuple[int, ...]:
    empty, complete = ocr_page_counts(doc)
    if not empty or doc is None:
        return ()
    sections = doc.get('sections')
    if not isinstance(sections, list):
        return ()
    occupied, native_empty = set(), set()
    for section in sections:
        if not isinstance(section, Mapping) or not isinstance(section.get('text'), str):
            return ()
        locator = section.get('locator')
        page = locator.get('page') if isinstance(locator, Mapping) else None
        if type(page) is int and page > 0:
            if section['text'].strip():
                occupied.add(page)
            elif section.get('kind') == 'page':
                native_empty.add(page)
    if not empty <= (native_empty | occupied):
        return ()
    return tuple(sorted(empty - complete - occupied))


def ocr_text_section(section: Mapping[str, Any], doc: Mapping[str, Any] | None = None) -> bool:
    if section.get('kind') in ('ocr_page', SUPPLEMENTAL_KIND):
        return True
    # An FTS hit may carry a shortened preview of a canonical OCR section.
    sections = doc.get('sections') if doc else None
    return isinstance(sections, list) and any(
        isinstance(s, Mapping) and s.get('kind') in ('ocr_page', SUPPLEMENTAL_KIND) and s.get('locator') == section.get('locator')
        and s.get('label') == section.get('label') for s in sections)


def ocr_pass_summary(before: tuple[int, ...], result: Mapping[str, Any]) -> str:
    empty, done = ocr_page_counts(result)
    newly_done = set(before) & done
    sections = result.get('sections')
    recognized = set()
    if isinstance(sections, list):
        for section in sections:
            if isinstance(section, Mapping) and section.get('kind') == 'ocr_page' and str(section.get('text') or '').strip():
                locator = section.get('locator')
                if isinstance(locator, Mapping) and type(locator.get('page')) is int:
                    recognized.add(locator['page'])
    changed = len(recognized & newly_done)
    remaining = len(eligible_ocr_pages(result))
    return (f"OCR pass finished: {len(newly_done)} {'page' if len(newly_done)==1 else 'pages'} checked, {changed} with recognized text; "
            f"{remaining} eligible pages remain. " + ("Recognized text is searchable." if changed else "No new searchable text."))


def suggested_ocr_paths(platform: str) -> tuple[str, str]:
    """Literal conventional Windows location only; no stat, resolution or probing."""
    if platform == 'nt':
        return (r'C:\Program Files\Tesseract-OCR\tesseract.exe', r'C:\Program Files\Tesseract-OCR\tessdata')
    return '', ''


def validate_ocr_selection(executable: str, model_dir: str, language: str) -> tuple[Path, Path, str]:
    """Lexical checks only; provider independently verifies local filesystem identity."""
    exe, model, lang = executable.strip(), model_dir.strip(), language.strip()
    if not exe or not model or exe.startswith(('\\\\','//')) or model.startswith(('\\\\','//')):
        raise ValueError('Choose an installed local Tesseract executable and local model folder.')
    exe_path, model_path = Path(exe), Path(model)
    if not exe_path.is_absolute() or not model_path.is_absolute() or exe_path.suffix.lower() != '.exe':
        raise ValueError('Choose the absolute paths to Tesseract.exe and its local tessdata folder.')
    if not re.fullmatch(r'[a-zA-Z0-9_]{1,32}', lang) or lang.lower() == 'osd':
        raise ValueError('Enter one installed language model code, e.g. eng.')
    return exe_path, model_path, lang

def eligible_supplemental_page(doc: Mapping[str, Any] | None, page: int | None) -> bool:
    """UI only; authoritative extraction and transaction validate again."""
    if not isinstance(doc, dict) or type(page) is not int:
        return False
    source = doc.get("source")
    return (isinstance(source, dict) and bool(re.fullmatch(r"[0-9a-f]{64}", str(source.get("sha256", ""))))
            and page in supplemental_pages(doc))


def supplemental_pass_summary(page: int, result: Mapping[str, Any]) -> str:
    metadata = result.get("metadata", {})
    receipt = next((r for r in metadata.get("ocr_supplemental_pages", [])
                    if r.get("page") == page), None)
    if receipt is None:
        return "Supplemental OCR did not add a page receipt."
    if receipt.get("status") == "ok":
        capped = " OCR text truncated by extraction limits." if receipt.get("truncated") else ""
        return f"Page {page}: supplemental OCR searchable; native text unchanged (may repeat)." + capped
    return f"Page {page}: no supplemental text recognized; native text unchanged."
