"""UI-only presentation and validation helpers, independently testable without Tk."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
from typing import Any, Mapping

FORMAT_NAMES = {
    "pdf": "PDF", "docx": "Word", "xlsx": "Excel", "pptx": "PowerPoint",
    "txt": "Text", "md": "Markdown", "csv": "CSV", "html": "HTML",
    "htm": "HTML", "zip": "ZIP", "odt": "OpenDocument", "ods": "OpenDocument",
    "odp": "OpenDocument", "epub": "EPUB",
}
STATUS_NAMES = {
    "ok": "Indexed", "partial": "Partial", "needs_ocr": "OCR needed",
    "unsupported": "Unsupported", "error": "Error", "missing": "Missing",
    "stale": "Changed on disk", "": "Unknown",
}
# Opening an original delegates to the user's existing local viewer. Active
# HTML, archives, Office files and executables use the containing folder only.
OPENABLE = frozenset({".pdf", ".txt", ".md"})

PALETTES: dict[str, dict[str, str]] = {
    "Light": {"bg": "#edf1f6", "panel": "#ffffff", "text": "#162233", "muted": "#47566a",
              "border": "#a9b6c7", "accent": "#075a9e", "selected": "#135b99", "selected_text": "#ffffff",
              "field": "#ffffff", "hover": "#dceafa", "focus": "#075a9e", "hit": "#ffe8a1", "hit_text": "#222222",
              "error": "#992a29", "success": "#145e3d"},
    "Dark": {"bg": "#101820", "panel": "#192530", "text": "#edf4fa", "muted": "#b7c7d6",
             "border": "#506373", "accent": "#9dd7ff", "selected": "#225983", "selected_text": "#ffffff",
             "field": "#0d1720", "hover": "#294051", "focus": "#9dd7ff", "hit": "#ffe8a1", "hit_text": "#222222",
             "error": "#ffb6b3", "success": "#a3f0c4"},
    "AMOLED": {"bg": "#000000", "panel": "#000000", "text": "#ffffff", "muted": "#c8c8c8",
               "border": "#707070", "accent": "#b5e0ff", "selected": "#205880", "selected_text": "#ffffff",
               "field": "#000000", "hover": "#202830", "focus": "#b5e0ff", "hit": "#ffe8a1", "hit_text": "#222222",
               "error": "#ffb6b3", "success": "#a3f0c4"},
}


def one_line(value: Any, limit: int = 400) -> str:
    """Keep document content inert and readable in a single tree/list row."""
    if value is None:
        return ""
    # Replace NUL/control bytes; text is always plain Tk text, never markup.
    chars = (c if c.isprintable() else " " for c in str(value)[: max(limit * 4, limit)])
    text = " ".join("".join(chars).split())
    if len(text) > limit:
        return text[:limit - 1] + "…"
    return text


def readable_text(value: Any, limit: int = 60_000) -> str:
    if value is None:
        return ""
    s = str(value)
    text = "".join(c if c.isprintable() or c in "\n\r\t" else "�" for c in s[:limit])
    if len(s) > limit:
        text += "\n\n[Preview shortened; full text is available in JSON export.]"
    return text


def format_name(value: Any) -> str:
    fmt = str(value or "").lower().lstrip(".")
    return FORMAT_NAMES.get(fmt, fmt.upper() or "Unknown")


def status_name(value: Any, stale: bool = False) -> str:
    if stale:
        return STATUS_NAMES["stale"]
    key = str(value or "").lower()
    return STATUS_NAMES.get(key, one_line(key.replace("_", " "), 40).capitalize())


def format_locator(locator: Any) -> str:
    if not isinstance(locator, Mapping) or not locator:
        return ""
    pieces = []
    handled = set()
    def add(key: str, label: str) -> None:
        v = locator.get(key)
        if v is not None and v != "":
            pieces.append(f"{label} {one_line(v, 130)}")
        handled.add(key)
    for k, label in (("page", "Page"), ("slide", "Slide"), ("sheet", "Sheet"),
                     ("table", "Table"), ("row", "Row"), ("paragraph", "Paragraph"), ("cell", "Cell")):
        add(k, label)
    # Extractors may represent a line span in a variety of explicit keys.
    for a, b in (("start_line", "end_line"), ("line_start", "line_end")):
        if a in locator:
            start = one_line(locator[a], 40)
            end = one_line(locator.get(b), 40)
            pieces.append(f"Lines {start}–{end}" if end and end != start else f"Line {start}")
            handled.update((a, b))
    add("line", "Line")
    for k in ("entry", "member", "path", "chapter", "section", "block", "heading"):
        add(k, k.capitalize())
    for k, v in locator.items():
        if k not in handled and v is not None and v != "":
            pieces.append(f"{one_line(k, 45)}: {one_line(v, 130)}")
    return " · ".join(pieces)


def section_title(section: Mapping[str, Any]) -> str:
    loc = format_locator(section.get("locator"))
    label = one_line(section.get("label"), 120)
    if loc and label and loc.casefold() != label.casefold():
        return f"{label} — {loc}"
    return label or loc or one_line(section.get("kind"), 60) or "Extracted section"


def scan_summary(values: Mapping[str, Any]) -> str:
    modes = [("indexed", "indexed"), ("skipped", "unchanged"), ("errors", "errors"), ("missing", "missing")]
    text = " · ".join(f"{values.get(k, 0)} {label}" for k, label in modes)
    if values.get("cancelled"):
        text = "Scan stopped · " + text
    return text


def highlight_spans(text: str, query: str, max_spans: int = 240) -> list[tuple[int, int]]:
    """Literal-word visual emphasis, not a claim of exact FTS token positions."""
    if max_spans <= 0:
        return []
    tokens = list(dict.fromkeys(re.findall(r"[^\W_]+(?:[_-][^\W_]+)*", query[:2000], flags=re.UNICODE)))[:30]
    if not tokens:
        return []
    # Matching spans use original string offsets, including Unicode; no regex injection.
    pattern = re.compile("|".join(re.escape(t) for t in sorted(tokens, key=len, reverse=True)), re.IGNORECASE)
    result = []
    for m in pattern.finditer(text):
        result.append(m.span())
        if len(result) >= max_spans:
            break
    return result


def _is_reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def safe_open_target(path: str | Path, *, containing_folder: bool = False) -> Path:
    """Accept only an existing regular original on a local non-link path.

    This is a deliberate desktop action, not a security sandbox for viewers.
    Active and unrecognized document/attachment formats may only reveal a folder.
    """
    raw = str(path)
    if raw.startswith(("\\\\", "//")) or "\x00" in raw or not raw:
        raise ValueError("Network, device and empty paths cannot be opened.")
    p = Path(path)
    if not p.is_absolute() or any(part == ".." for part in p.parts):
        raise ValueError("The indexed path is not an absolute local path.")
    if os.name == "nt":
        import ctypes
        # Refuse remote drive roots as well as network paths.
        if ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(p.anchor)) not in (2, 3, 5, 6):
            raise ValueError("Only local drives can be opened.")
    for candidate in (*reversed(p.parents), p):
        info = candidate.lstat()
        if stat.S_ISLNK(info.st_mode) or _is_reparse(info):
            raise ValueError("Links and reparse points cannot be opened.")
    if not stat.S_ISREG(p.lstat().st_mode):
        raise ValueError("The source is not a regular file.")
    if containing_folder:
        return p.parent
    if p.suffix.lower() not in OPENABLE:
        raise ValueError("Use Open folder for this file type.")
    return p


def choose_preview(sections: Any, match: Mapping[str, Any] | None = None, limit: int = 1000) -> tuple[list[Mapping[str, Any]], int | None, int]:
    """Return bounded inspector sections while retaining an exact matched passage."""
    full = [s for s in sections if isinstance(s, Mapping)] if isinstance(sections, list) else []
    limit = max(1, limit)
    shown = list(full[:limit])
    active = next((n for n, s in enumerate(shown) if s.get("text")), 0) if shown else None
    if match and match.get("text") is not None and match.get("locator") is not None:
        loc, label, body = match.get("locator"), match.get("label"), match.get("text")
        exact = next((i for i, s in enumerate(full) if s.get("locator") == loc and s.get("label") == label and s.get("text") == body), None)
        if exact is not None:
            if exact < len(shown):
                active = exact
            else:
                if len(shown) >= limit:
                    shown[-1] = full[exact]
                else:
                    shown.append(full[exact])
                active = len(shown) - 1
        elif body:
            # The search engine may return a passage smaller than its source section.
            passage = {"kind": "passage", "label": label or "Matched passage", "locator": loc, "text": body}
            if len(shown) >= limit:
                shown[-1] = passage
            else:
                shown.append(passage)
            active = len(shown) - 1
    return shown, active, len(full)
