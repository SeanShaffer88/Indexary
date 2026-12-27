"""Bounded, read-only document extraction for Indexary.

No Office automation, macros, link resolution outside an input archive, OCR,
or archive extraction. Locators describe actual source positions, not a
reconstructed layout. Run in a time-bounded worker for untrusted PDFs.
"""
from __future__ import annotations

import csv
import io
import posixpath
import re
import stat
import struct
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

SUPPORTED_EXTENSIONS = frozenset(
    {".pdf", ".docx", ".xlsx", ".pptx", ".txt", ".md", ".csv", ".html", ".htm", ".zip"}
)
MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_TEXT_BYTES = 8 * 1024 * 1024
MAX_ZIP_BYTES = 128 * 1024 * 1024
MAX_ZIP_ENTRIES = 4096
MAX_XML_BYTES = 12 * 1024 * 1024
MAX_XML_DEPTH = 96
MAX_XML_NODES = 200_000
MAX_SECTIONS = 10_000
MAX_SECTION_CHARS = 65_536
MAX_TOTAL_CHARS = 4_000_000
MAX_WARNINGS = 100
MAX_PDF_PAGES = 1000

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PR = "{http://schemas.openxmlformats.org/package/2006/relationships}"
CP = "{http://schemas.openxmlformats.org/package/2006/metadata/core-properties}"
DC = "{http://purl.org/dc/elements/1.1/}"
DCT = "{http://purl.org/dc/terms/}"


class ExtractionError(ValueError):
    """Controlled rejection of an unsupported, unsafe, or oversized input."""


class _Result:
    def __init__(self, format_: str) -> None:
        self.format = format_
        self.status = "ok"
        self.metadata: dict = {}
        self.sections: list[dict] = []
        self.warnings: list[str] = []
        self.total_chars = 0
        self.stopped = False

    def warn(self, message: str, *, partial: bool = True) -> None:
        # Bound repeated parser errors without losing the fact of incomplete data.
        if len(self.warnings) < MAX_WARNINGS and message not in self.warnings:
            self.warnings.append(message)
        if partial and self.status == "ok":
            self.status = "partial"

    def add(self, kind: str, label: str, locator: dict, text: str) -> bool:
        if self.stopped:
            return False
        if len(self.sections) >= MAX_SECTIONS or self.total_chars >= MAX_TOTAL_CHARS:
            self.warn("Document exceeded extraction section or character limit.")
            self.stopped = True
            return False
        remaining = MAX_TOTAL_CHARS - self.total_chars
        allowed = min(MAX_SECTION_CHARS, remaining)
        if len(text) > allowed:
            text = text[:allowed]
            self.warn("Section text truncated by extraction character limit.")
        # JSON strings cannot safely represent lone surrogates from a parser.
        text = text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
        self.sections.append({
            "kind": kind,
            "label": label[:256],
            "locator": locator,
            "text": text,
        })
        self.total_chars += len(text)
        return True

    def output(self) -> dict:
        def sanitize(value):
            if isinstance(value, str):
                return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
            if isinstance(value, dict):
                return {key: sanitize(item) for key, item in value.items()}
            if isinstance(value, list):
                return [sanitize(item) for item in value]
            return value

        return sanitize({"format": self.format, "status": self.status,
                         "metadata": self.metadata, "sections": self.sections,
                         "warnings": self.warnings})


def _read_bounded(path: Path, limit: int) -> bytes:
    with path.open("rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ExtractionError("Input exceeds text byte limit.")
    return data


def _decode_text(data: bytes) -> str:
    # BOMs are deliberate encodings; arbitrary legacy encodings are not guessed.
    try:
        if data.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            return data.decode("utf-32", "strict")
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            return data.decode("utf-16", "strict")
        value = data.decode("utf-8-sig", "strict")
        if "\x00" in value:
            raise ExtractionError("Unexpected NUL in text; encoding is unknown or input is binary.")
        return value
    except UnicodeDecodeError:
        raise ExtractionError("Text is not UTF-8 or BOM-marked UTF-16/32.") from None


def _xml(data: bytes) -> ET.Element:
    if len(data) > MAX_XML_BYTES:
        raise ExtractionError("XML part exceeds byte limit.")
    # OOXML uses UTF-8 or UTF-16. Decode before scanning for declarations:
    # scanning raw bytes alone misses UTF-16/32 DOCTYPE and ENTITY.
    if data.startswith((b"\x00<\x00?", b"<\x00?\x00")):
        enc = "utf-16-be" if data[0] == 0 else "utf-16-le"
        try:
            decoded = data.decode(enc, "strict")
        except UnicodeDecodeError:
            raise ExtractionError("Invalid XML encoding.") from None
    else:
        decoded = _decode_text(data)
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", decoded, re.I):
        raise ExtractionError("XML DTD/entity declarations are not permitted.")
    parser = ET.XMLPullParser(events=("start", "end"))
    depth = nodes = 0
    root = None
    try:
        for offset in range(0, len(decoded), 64 * 1024):
            parser.feed(decoded[offset:offset + 64 * 1024])
            for event, element in parser.read_events():
                if event == "start":
                    if root is None:
                        root = element
                    depth += 1
                    nodes += 1
                    if depth > MAX_XML_DEPTH or nodes > MAX_XML_NODES:
                        raise ExtractionError("XML exceeds nesting or node limit.")
                else:
                    depth -= 1
        parser.close()
        # close() validates end of document; all queued events are already read.
        if root is None or depth != 0:
            raise ExtractionError("Empty or incomplete XML.")
        return root
    except ET.ParseError:
        raise ExtractionError("Malformed XML part.") from None


def _safe_member_name(name: str) -> bool:
    if not name or len(name) > 4096 or "\\" in name or "\x00" in name or name.startswith("/"):
        return False
    return all(part not in ("", ".", "..") and ":" not in part
               for part in name.rstrip("/").split("/"))


def _check_zip_directory(source: Path) -> None:
    # Reject huge central directories before ZipFile allocates an object for
    # each member. A standard EOCD can appear at most 65535 bytes before EOF
    # plus its 22-byte fixed record. This format does not require ZIP64 at the
    # admitted file/expanded-size/entry limits.
    with source.open("rb") as stream:
        stream.seek(0, 2)
        size = stream.tell()
        stream.seek(max(0, size - 65557))
        data = stream.read(65557)
    position = data.rfind(b"PK\x05\x06")
    while position >= 0:
        if len(data) - position >= 22:
            _, disk, directory_disk, disk_entries, entries, directory_bytes, directory_offset, comment_length = (
                struct.unpack_from("<4s4H2LH", data, position)
            )
            if len(data) - position == 22 + comment_length:
                if disk or directory_disk or disk_entries != entries:
                    raise ExtractionError("Multi-volume ZIP archives are unsupported.")
                if entries > MAX_ZIP_ENTRIES or directory_bytes > MAX_XML_BYTES:
                    raise ExtractionError("Archive exceeds entry or directory size limit.")
                if directory_offset == 0xFFFFFFFF:
                    raise ExtractionError("ZIP64 directory offsets are unsupported.")
                return
        position = data.rfind(b"PK\x05\x06", 0, position)
    raise ExtractionError("ZIP central directory is missing or malformed.")


class _Archive:
    def __init__(self, source: Path) -> None:
        _check_zip_directory(source)
        self.actual_read = 0
        self.zf = zipfile.ZipFile(source, "r")
        try:
            members = self.zf.infolist()
            if len(members) > MAX_ZIP_ENTRIES:
                raise ExtractionError("Archive exceeds entry limit.")
            sizes = 0
            self.infos: dict[str, zipfile.ZipInfo] = {}
            seen = set()
            for member in members:
                name = member.filename
                # ZipInfo truncates names at NUL, orig_filename preserves the input.
                if member.orig_filename != name or not _safe_member_name(name):
                    raise ExtractionError("Unsafe archive member path.")
                key = name.rstrip("/").casefold()
                if key in seen:
                    raise ExtractionError("Duplicate or ambiguous archive member path.")
                seen.add(key)
                unix_mode = (member.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(unix_mode):
                    raise ExtractionError("Archive contains a symbolic link.")
                if member.flag_bits & 1:
                    raise ExtractionError("Encrypted archive entries are not supported.")
                sizes += member.file_size
                if sizes > MAX_ZIP_BYTES:
                    raise ExtractionError("Archive exceeds expanded size limit.")
                if not member.is_dir():
                    self.infos[name] = member
            self.total_size = sizes
        except Exception:
            self.zf.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.zf.close()

    def read_xml(self, name: str) -> ET.Element:
        member = self.infos.get(name)
        if member is None:
            raise ExtractionError("Required OOXML part is missing.")
        if member.file_size > MAX_XML_BYTES:
            raise ExtractionError("XML part exceeds byte limit.")
        if self.actual_read + member.file_size > MAX_ZIP_BYTES:
            raise ExtractionError("Cumulative archive reading limit exceeded.")
        self.actual_read += member.file_size
        # Read directly from ZIP; never extract entries or follow archive paths.
        with self.zf.open(member, "r") as f:
            data = f.read(MAX_XML_BYTES + 1)
        if len(data) > MAX_XML_BYTES:
            raise ExtractionError("XML part exceeds byte limit.")
        return _xml(data)

    def relations(self, source: str) -> dict[str, tuple[str, str] | None]:
        parent = posixpath.dirname(source)
        relpart = posixpath.join(parent, "_rels", posixpath.basename(source) + ".rels")
        if relpart not in self.infos:
            return {}
        result = {}
        for rel in self.read_xml(relpart).findall(PR + "Relationship"):
            key = rel.get("Id", "")
            target = rel.get("Target", "")
            type_ = rel.get("Type", "")
            if not key or key in result:
                raise ExtractionError("Invalid or duplicate OOXML relationship ID.")
            if rel.get("TargetMode", "Internal") != "Internal":
                result[key] = None
                continue
            try:
                uri = urlsplit(target)
                decoded = unquote(uri.path, errors="strict")
                if uri.scheme or uri.netloc or uri.query or uri.fragment or "\\" in decoded or "\x00" in decoded:
                    raise ValueError
                normalized = posixpath.normpath(
                    decoded.lstrip("/") if decoded.startswith("/") else posixpath.join(parent, decoded)
                )
                if not _safe_member_name(normalized):
                    raise ValueError
            except (ValueError, UnicodeError):
                # An unrelated relationship (e.g. external hyperlink) is not used.
                result[key] = None
                continue
            result[key] = (normalized, type_)
        return result

    def metadata(self, out: _Result) -> None:
        if "docProps/core.xml" not in self.infos:
            return
        root = self.read_xml("docProps/core.xml")
        for key, tag in (
            ("title", DC + "title"), ("subject", DC + "subject"),
            ("creator", DC + "creator"), ("description", DC + "description"),
            ("keywords", CP + "keywords"), ("created", DCT + "created"),
            ("modified", DCT + "modified"), ("language", DC + "language"),
        ):
            value = root.findtext(tag)
            if value:
                out.metadata[key] = value[:4096]


def _word_text(node: ET.Element) -> str:
    """Actual body text, not field expressions or deleted revision text."""
    parts = []
    stack = [node]
    while stack:
        el = stack.pop()
        if el.tag in (W + "del", W + "delText", W + "instrText"):
            continue
        if el.tag == W + "t":
            parts.append(el.text or "")
        elif el.tag == W + "tab":
            parts.append("\t")
        elif el.tag in (W + "br", W + "cr"):
            parts.append("\n")
        else:
            stack.extend(reversed(list(el)))
    return "".join(parts)


def _docx(a: _Archive, out: _Result) -> None:
    root = a.read_xml("word/document.xml")
    if root.tag != W + "document":
        raise ExtractionError("Unsupported Word XML namespace.")
    body = root.find(W + "body")
    if body is None:
        raise ExtractionError("DOCX document body is missing.")
    a.metadata(out)
    paragraph_index = table_index = 0
    for node in body:
        if out.stopped:
            break
        if node.tag == W + "p":
            paragraph_index += 1
            text = _word_text(node)
            style_node = node.find(W + "pPr/" + W + "pStyle")
            style = style_node.get(W + "val", "") if style_node is not None else ""
            locator = {"paragraph": paragraph_index}
            if style:
                locator["style"] = style
            if text.strip():
                heading = style.casefold().startswith("heading") or style.casefold() == "title"
                out.add("heading" if heading else "paragraph",
                        f"{style or 'Paragraph'} {paragraph_index}", locator, text)
        elif node.tag == W + "tbl":
            table_index += 1
            if any(el is not node for el in node.iter(W + "tbl")):
                out.warn("Nested Word tables are flattened into their parent cells.")
            for row_index, row in enumerate(node.findall(W + "tr"), 1):
                cells = []
                for cell in row.findall(W + "tc"):
                    paragraphs = [_word_text(p) for p in cell.iter(W + "p")]
                    cells.append("\n".join(paragraphs))
                if not out.add("table_row", f"Table {table_index}, row {row_index}",
                               {"table": table_index, "row": row_index}, "\t".join(cells)):
                    break
        elif node.tag not in (W + "sectPr", W + "bookmarkStart", W + "bookmarkEnd"):
            out.warn("Some nonparagraph body elements are not indexed.")
    out.metadata["body_paragraph_count"] = paragraph_index
    out.metadata["body_table_count"] = table_index
    if any(name.startswith(("word/header", "word/footer", "word/footnotes",
                            "word/endnotes", "word/comments", "word/embeddings"))
           for name in a.infos):
        out.warn("Body only: headers, footers, footnotes, comments or embedded objects are not indexed.")


def _rich_text(node: ET.Element) -> str:
    # Shared and inline strings can have phonetic annotation children; do not
    # include them in the visible value.
    pieces = []
    for child in node:
        if child.tag == S + "t":
            pieces.append(child.text or "")
        elif child.tag == S + "r":
            pieces.extend(x.text or "" for x in child.findall(S + "t"))
    return "".join(pieces)


def _column_name(index: int) -> str:
    result = ""
    while index > 0:
        index, tail = divmod(index - 1, 26)
        result = chr(65 + tail) + result
    return result or "A"


def _column_index(name: str) -> int:
    n = 0
    for c in name:
        n = n * 26 + ord(c) - 64
    return n


def _xlsx(a: _Archive, out: _Result) -> None:
    workbook = a.read_xml("xl/workbook.xml")
    if workbook.tag != S + "workbook":
        raise ExtractionError("Unsupported spreadsheet XML namespace.")
    rels = a.relations("xl/workbook.xml")
    a.metadata(out)
    shared: list[str] = []
    for target in rels.values():
        if target is not None and target[1].endswith("/sharedStrings"):
            shared = [_rich_text(item) for item in a.read_xml(target[0]).findall(S + "si")]
            break
    # Some minimal producers use the conventional location without declaring a
    # relationship. Do not fetch anything external; only read the exact member.
    if not shared and "xl/sharedStrings.xml" in a.infos:
        shared = [_rich_text(item) for item in a.read_xml("xl/sharedStrings.xml").findall(S + "si")]
    sheets = workbook.findall(S + "sheets/" + S + "sheet")
    out.metadata["sheet_names"] = [sheet.get("name", "") for sheet in sheets]
    out.metadata["cell_values"] = "Stored values; formulas are not evaluated; date serials/styles are not interpreted."
    for sheet in sheets:
        if out.stopped:
            break
        name = sheet.get("name", "")
        if not name or len(name) > 128:
            raise ExtractionError("Worksheet name is missing or exceeds limit.")
        target = rels.get(sheet.get(R + "id", ""))
        if target is None or not target[1].endswith("/worksheet"):
            out.warn("Unsupported or external sheet relationship skipped.")
            continue
        worksheet = a.read_xml(target[0])
        if worksheet.tag != S + "worksheet":
            raise ExtractionError("Unsupported worksheet XML namespace.")
        data = worksheet.find(S + "sheetData")
        if data is None:
            continue
        previous = 0
        for row in data.findall(S + "row"):
            try:
                row_number = int(row.get("r", str(previous + 1)))
            except ValueError:
                raise ExtractionError("Invalid worksheet row number.") from None
            if not previous < row_number <= 1_048_576:
                raise ExtractionError("Invalid or out-of-order worksheet row number.")
            previous = row_number
            values = []
            previous_col = 0
            for cell in row.findall(S + "c"):
                coords = cell.get("r", "")
                if coords:
                    match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", coords)
                    if not match or int(match.group(2)) != row_number:
                        raise ExtractionError("Invalid worksheet cell coordinate.")
                    column = _column_index(match.group(1))
                else:
                    column = previous_col + 1
                    coords = _column_name(column) + str(row_number)
                if not previous_col < column <= 16_384:
                    raise ExtractionError("Invalid or out-of-order worksheet column.")
                previous_col = column
                cell_type = cell.get("t", "")
                raw = cell.findtext(S + "v")
                formula = cell.findtext(S + "f")
                if cell_type == "s":
                    try:
                        index = int(raw or "")
                        if not 0 <= index < len(shared):
                            raise ValueError
                        value = shared[index]
                    except ValueError:
                        out.warn("Invalid shared string index; cell value omitted.")
                        value = ""
                elif cell_type == "inlineStr":
                    inline = cell.find(S + "is")
                    value = _rich_text(inline) if inline is not None else ""
                elif cell_type == "b" and raw in ("0", "1"):
                    value = "TRUE" if raw == "1" else "FALSE"
                else:
                    value = raw or ""
                if formula is not None:
                    if raw is None:
                        out.warn("One or more formulas have no cached result; formula text only.")
                        value = "=" + formula + " [no cached result]"
                    else:
                        value = f"{value} [formula ={formula}]"
                if value:
                    values.append(f"{coords}: {value}")
            if values and not out.add("sheet_row", f"{name}, row {row_number}",
                                      {"sheet": name, "row": row_number}, "\t".join(values)):
                break


def _drawing_paragraph(node: ET.Element) -> str:
    return "".join(el.text or "" if el.tag == A + "t" else "\n"
                   for el in node.iter() if el.tag in (A + "t", A + "br"))


def _slide_body(root: ET.Element) -> tuple[str, list[list[list[str]]]]:
    paragraphs = []
    tables = []
    # Don't duplicate table cell text in the slide summary. Grouped shapes are
    # traversed, but notes are handled independently.
    stack = [root]
    while stack:
        node = stack.pop()
        if node.tag == A + "tbl":
            rows = []
            for row in node.findall(A + "tr"):
                rows.append(["\n".join(_drawing_paragraph(p) for p in cell.iter(A + "p"))
                             for cell in row.findall(A + "tc")])
            tables.append(rows)
        elif node.tag == A + "p":
            paragraph = _drawing_paragraph(node)
            if paragraph.strip():
                paragraphs.append(paragraph)
        else:
            stack.extend(reversed(list(node)))
    return "\n".join(paragraphs), tables


def _pptx(a: _Archive, out: _Result) -> None:
    presentation = a.read_xml("ppt/presentation.xml")
    if presentation.tag != P + "presentation":
        raise ExtractionError("Unsupported presentation XML namespace.")
    rels = a.relations("ppt/presentation.xml")
    a.metadata(out)
    slides = presentation.findall(P + "sldIdLst/" + P + "sldId")
    out.metadata["slide_count"] = len(slides)
    for index, slide_id in enumerate(slides, 1):
        if out.stopped:
            break
        target = rels.get(slide_id.get(R + "id", ""))
        if target is None or not target[1].endswith("/slide"):
            out.warn("Unsupported or external slide relationship skipped.")
            continue
        slide = a.read_xml(target[0])
        if slide.tag != P + "sld":
            raise ExtractionError("Unsupported slide XML namespace.")
        text, tables = _slide_body(slide)
        out.add("slide", f"Slide {index}", {"slide": index}, text)
        for table_index, table in enumerate(tables, 1):
            for row_index, row in enumerate(table, 1):
                if not out.add("table_row", f"Slide {index}, table {table_index}, row {row_index}",
                               {"slide": index, "table": table_index, "row": row_index},
                               "\t".join(row)):
                    break
        for linked in a.relations(target[0]).values():
            if linked is None or not linked[1].endswith("/notesSlide"):
                continue
            notes = a.read_xml(linked[0])
            note_text = []
            for shape in notes.iter(P + "sp"):
                placeholder = shape.find(P + "nvSpPr/" + P + "nvPr/" + P + "ph")
                if placeholder is not None and placeholder.get("type", "obj") != "body":
                    continue
                note_text.extend(_drawing_paragraph(p) for p in shape.iter(A + "p"))
            value = "\n".join(s for s in note_text if s.strip())
            if value:
                out.add("speaker_notes", f"Slide {index} speaker notes",
                        {"slide": index, "notes": True}, value)
            break
    if any(name.startswith(("ppt/embeddings/", "ppt/charts/", "ppt/diagrams/")) for name in a.infos):
        out.warn("Embedded objects, chart data and SmartArt are not indexed.")


def _pdf(source: Path, out: _Result) -> None:
    try:
        from pypdf import PdfReader, apply_configuration
    except ImportError:
        raise ExtractionError("PDF parser is not installed.") from None
    # pypdf internal decoding limits still apply. Caller should isolate parser
    # in a time-bounded subprocess to bound hostile PDF CPU and memory.
    # Disable the optional external JBIG2 decoder, and tighten pypdf's
    # own stream/parser limits. Text extraction does not need image decoding.
    with apply_configuration(
        jbig2dec_binary=None,
        disable_legacy_handling=True,
        maximum_declared_stream_length=16_000_000,
        array_based_stream_maximum_output_length=16_000_000,
        lzw_maximum_output_length=16_000_000,
        run_length_maximum_output_length=16_000_000,
        zlib_maximum_output_length=16_000_000,
        brotli_maximum_output_length=16_000_000,
        stream_decoding_work_maximum_length=48_000_000,
        stream_parsing_work_maximum_count=500_000,
        page_tree_maximum_entries=5_000,
        page_tree_maximum_depth=64,
        page_tree_maximum_page_entries=200_000,
        xform_maximum_invocations_per_extraction=500,
    ), source.open("rb") as stream:
        reader = PdfReader(stream, strict=False)
        if reader.is_encrypted:
            raise ExtractionError("Encrypted PDF is not supported; no password attempted.")
        for key in ("/Title", "/Author", "/Subject", "/Keywords", "/Creator",
                    "/Producer", "/CreationDate", "/ModDate"):
            if reader.metadata is not None:
                try:
                    value = reader.metadata.get(key)
                    if isinstance(value, (str, int, float)):
                        out.metadata[key[1:].lower()] = str(value)[:4096]
                except Exception:
                    out.warn("Some PDF metadata could not be read.", partial=False)
        count = len(reader.pages)
        out.metadata["page_count"] = count
        out.metadata["text_method"] = "PDF text extraction; no OCR, layout reconstruction or table inference."
        if count > MAX_PDF_PAGES:
            out.warn("PDF page cap reached; remaining pages are not indexed.")
        empty_pages = []
        failed_pages = []
        actual = 0
        for index in range(min(count, MAX_PDF_PAGES)):
            if out.stopped:
                break
            try:
                value = reader.pages[index].extract_text() or ""
            except Exception:
                failed_pages.append(index + 1)
                out.warn(f"PDF page {index + 1} text extraction failed.")
                continue
            if value.strip():
                actual += 1
            else:
                empty_pages.append(index + 1)
            out.add("page", f"Page {index + 1}", {"page": index + 1}, value)
        if empty_pages:
            out.metadata["pages_without_text"] = empty_pages
            out.warn("Some PDF pages contain no extractable text; OCR may be needed.")
        if failed_pages:
            out.metadata["failed_pages"] = failed_pages
        if actual == 0 and empty_pages and not failed_pages and count <= MAX_PDF_PAGES:
            out.status = "needs_ocr"
        elif actual == 0 and failed_pages:
            out.status = "error"
        elif count == 0:
            out.warn("PDF contains no pages.")


def _plain(source: Path, out: _Result) -> None:
    value = _decode_text(_read_bounded(source, MAX_TEXT_BYTES))
    lines = value.splitlines()
    out.metadata["line_count"] = len(lines)
    paragraph = []
    start = 1

    def flush(end: int) -> None:
        nonlocal paragraph
        if paragraph:
            out.add("paragraph", f"Lines {start}–{end}",
                    {"line_start": start, "line_end": end}, "\n".join(paragraph))
            paragraph = []

    for index, line in enumerate(lines, 1):
        if out.stopped:
            break
        if out.format == "md" and re.match(r"^ {0,3}#{1,6}(?:\s|$)", line):
            flush(index - 1)
            out.add("heading", f"Line {index}", {"line_start": index, "line_end": index}, line)
        elif not line.strip():
            flush(index - 1)
        elif not paragraph:
            start = index
            paragraph = [line]
        else:
            paragraph.append(line)
    if not out.stopped:
        flush(len(lines))


def _csv(source: Path, out: _Result) -> None:
    value = _decode_text(_read_bounded(source, MAX_TEXT_BYTES))
    reader = csv.reader(io.StringIO(value, newline=""), strict=True)
    previous_line = 0
    try:
        for row_index, row in enumerate(reader, 1):
            if not out.add("table_row", f"CSV row {row_index}",
                           {"row": row_index, "line_start": previous_line + 1,
                            "line_end": reader.line_num}, "\t".join(row)):
                break
            previous_line = reader.line_num
    except csv.Error:
        raise ExtractionError("Malformed CSV or field exceeds parser limit.") from None


class _HTMLText(HTMLParser):
    BLOCK = frozenset({"p", "div", "h1", "h2", "h3", "h4", "h5", "h6",
                       "blockquote", "li", "tr", "br", "section", "article", "pre"})
    HIDDEN = frozenset({"script", "style", "template", "noscript"})
    def __init__(self, out: _Result) -> None:
        super().__init__(convert_charrefs=True)
        self.out = out
        self.hidden: list[str] = []
        self.parts: list[str] = []
        self.line_start: int | None = None
        self.line_end = 1

    def flush(self) -> None:
        value = "".join(self.parts).strip()
        if value and self.line_start is not None:
            self.out.add("paragraph", f"HTML lines {self.line_start}–{self.line_end}",
                         {"line_start": self.line_start, "line_end": self.line_end}, value)
        self.parts = []
        self.line_start = None

    def handle_starttag(self, tag, attrs) -> None:
        if self.hidden:
            if tag in self.HIDDEN:
                self.hidden.append(tag)
            return
        if tag in self.HIDDEN:
            self.flush()
            self.hidden.append(tag)
        elif tag in self.BLOCK:
            self.flush()
        elif tag in ("td", "th"):
            self.parts.append("\t")

    def handle_endtag(self, tag) -> None:
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag in self.BLOCK:
            self.flush()

    def handle_data(self, data) -> None:
        if self.hidden or self.out.stopped:
            return
        line = self.getpos()[0]
        if self.line_start is None:
            self.line_start = line
        self.line_end = max(line, line + data.count("\n"))
        self.parts.append(data)


def _html(source: Path, out: _Result) -> None:
    parser = _HTMLText(out)
    parser.feed(_decode_text(_read_bounded(source, MAX_TEXT_BYTES)))
    parser.close()
    parser.flush()
    out.metadata["html_method"] = "Static text only; no JavaScript, CSS, network or linked resource loading."


def _zip(a: _Archive, out: _Result) -> None:
    out.metadata.update({"entry_count": len(a.infos), "expanded_bytes": a.total_size,
                         "archive_method": "Inventory only; file contents were not extracted."})
    for name, member in a.infos.items():
        if not out.add("archive_entry", name, {"entry": name}, f"{name} ({member.file_size} bytes)"):
            break


def extract_document(path: Path) -> dict:
    """Return a JSON-safe extraction result, with explicit error/partial states.

    Opens only the supplied ordinary file. Caller owns path traversal, hashing,
    worker process deadline and stale-record checks. Exceptions are sanitized
    to avoid disclosing paths or parser-dependent private text in warnings.
    """
    source = Path(path)
    suffix = source.suffix.lower()
    out = _Result(suffix.removeprefix("."))
    if suffix not in SUPPORTED_EXTENSIONS:
        out.status = "unsupported"
        out.warn("Unsupported file extension.", partial=False)
        return out.output()
    try:
        info = source.lstat()
        if (not stat.S_ISREG(info.st_mode) or source.is_symlink()
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise ExtractionError("Only ordinary non-link files are supported.")
        if info.st_size > MAX_INPUT_BYTES:
            raise ExtractionError("Input exceeds file size limit.")
        if suffix == ".pdf":
            _pdf(source, out)
        elif suffix in (".txt", ".md"):
            _plain(source, out)
        elif suffix == ".csv":
            _csv(source, out)
        elif suffix in (".html", ".htm"):
            _html(source, out)
        else:
            with _Archive(source) as archive:
                {".docx": _docx, ".xlsx": _xlsx, ".pptx": _pptx, ".zip": _zip}[suffix](archive, out)
    except ExtractionError as e:
        out = _Result(suffix.removeprefix("."))
        out.status = "error"
        out.warn(str(e), partial=False)
    except (OSError, zipfile.BadZipFile, ET.ParseError):
        out = _Result(suffix.removeprefix("."))
        out.status = "error"
        out.warn("Unable to read the input; it may be missing, corrupt or inaccessible.", partial=False)
    except Exception:
        # A parser failure is not a successful empty extraction. Avoid returning
        # partial data when an input's identity or structure cannot be trusted.
        out = _Result(suffix.removeprefix("."))
        out.status = "error"
        out.warn("Document parsing failed; the format may be corrupt or unsupported.", partial=False)
    return out.output()
