"""Presentation helpers for explicit, per-document optional OCR."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping
import re

# Keep the UI disclosure aligned with the library's bounded pass contract.
OCR_PASS_PAGES = 8


def _page_set(values: Any) -> set[int]:
    return {value for value in values if type(value) is int and value > 0} if isinstance(values, list) else set()


def ocr_page_counts(doc: Mapping[str, Any] | None) -> tuple[set[int], set[int]]:
    if not doc or doc.get('format') != 'pdf' or doc.get('stale'):
        return set(), set()
    metadata = doc.get('metadata')
    if not isinstance(metadata, Mapping):
        return set(), set()
    empty = _page_set(metadata.get('pages_without_text'))
    count = metadata.get('page_count')
    if type(count) is int and count >= 0:
        empty = {n for n in empty if n <= count}
    return empty, _page_set(metadata.get('ocr_completed_pages')) & empty


def eligible_ocr_pages(doc: Mapping[str, Any] | None) -> tuple[int, ...]:
    empty, complete = ocr_page_counts(doc)
    return tuple(sorted(empty - complete))


def ocr_text_section(section: Mapping[str, Any], doc: Mapping[str, Any] | None = None) -> bool:
    if section.get('kind') == 'ocr_page':
        return True
    # An FTS hit may carry a shortened preview of a canonical OCR section.
    sections = doc.get('sections') if doc else None
    return isinstance(sections, list) and any(
        isinstance(s, Mapping) and s.get('kind') == 'ocr_page' and s.get('locator') == section.get('locator')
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
    remaining = len(empty - done)
    return (f"OCR pass finished: {len(newly_done)} pages checked, {changed} with recognized text; "
            f"{remaining} eligible pages remain. " + ("Recognized text is searchable." if changed else "No new searchable text."))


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
