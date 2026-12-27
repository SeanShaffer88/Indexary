# Indexary — first product blueprint

## Intent

Keep every original file in place. Derive a structured, searchable representation
in an explicitly selected private library. A document cannot be considered equal
to the extraction of its text: the original remains authoritative, the JSON is
portable evidence and the index is reproducible. A passage should retain a
location such as PDF page, spreadsheet sheet/row, slide or Word paragraph.
Never invent PDF page numbers for formats with flow-based pagination.

Indexary is not a PDF editor, cloud drive or general-purpose file manager.
It is a local Windows-first reference library and structured extraction utility.
The first development milestone uses Python, SQLite FTS5, pypdf and a native Tk
desktop UI; later qualification will determine Windows portable packaging.

## User workflow

1. Add explicit folders/files. No home-drive scan or file association changes.
2. Show meaningful scanning progress, cancellation, unchanged/updated files,
   status and warnings for incomplete extraction.
3. Search broadly or by format, with a result's source and passage locator.
4. Inspect extracted text and metadata before exporting. A text inspection is
   not a page rendering. Opening the original is a deliberate action.
5. Export a schema-versioned JSON record. Treat exports as sensitive documents.
6. Remove a record from the index without removing the original.

## Initial formats

- PDF (page text, limited metadata; scanned images marked for future OCR).
- DOCX (paragraphs and table rows; no fabricated pages).
- XLSX (sheet names and row locations, cells/formula representation as available).
- PPTX (numbered slide content).
- TXT, Markdown and CSV; safe HTML extraction and ZIP member inventory when
  supported.
- No Office macros, formulas, links, executables or archive members run.
- Encrypted/unreadable documents are reported, not bypassed.
- Future stages: ODF, EPUB chapters, pictures with local OCR, audio/video tag
  metadata and optionally user-provided/local transcripts, nested container
  indexing with explicit limits, thumbnails and richer table extraction.

## Architecture

Offline only; no analytics, service account, external model, service or update
request. Extractors emit normalized section records; a bounded worker process
handles untrusted document parsing; library storage owns canonical JSON and an
SQLite FTS5 index, with exportable JSON records. Original bytes are read and
hashed, not stored inside the database or replaced. Default export strips
absolute source location and file metadata but still contains document text:
never assume a JSON export is sanitized for sharing.

The library owns only its app data directory. Generated sidecars are derivatives;
the transactional canonical DB is authoritative and can reconcile sidecars.
Limit recursive discovery to explicit scope, avoid symlink/reparse traversal,
and never delete or overwrite original user files. On a revised file, invalid
or stale extraction cannot masquerade as current content. Do not treat hash
differences as authorization to delete duplicates.

## Desktop design

Search-first, compact but comfortable, light/dark appearance, legible text and
strong focus/status cues. Keep filters separate from search results, and details
collapsible. No fake usage charts or automatic online AI. Human-readable
passage display and raw export are separate. Keyboard navigation and concise
source labels matter more than visual complexity.

References for inspiration, not copied artwork/code:
- [Zotero redesign](https://www.zotero.org/blog/zotero-7/) — collapsible sections and density options.
- [Paperless-ngx](https://docs.paperless-ngx.com/) — searchable passages, filters, document-centric information.
- [Recoll](https://recoll.org/) — full-text search and source navigation.
- [Docling Document](https://docling-project.github.io/docling/concepts/docling_document/) — comparable structured representation; do not claim JSON extraction is unprecedented.
- [Julio Reguero document viewer concept](https://dribbble.com/shots/21865627-Side-Project-Document-Viewer-Concept) — contextual inspector.
- [Stefan Jovanovic dark document manager](https://dribbble.com/shots/5941287-Document-Management-System-UI-Design-Dark-Theme).
- [Tenso document workspace](https://dribbble.com/shots/27778255-Document-Management-Workspace-Dashboard).

The project was inspired by Sean's observation in a supplied video explaining
why large file blobs should remain separate from a database, with structured
information managed independently. No media from the video is included.

## Verification gates

Synthetic PDFs, Office XML fixtures and plain files; source SHA before/after;
malformed/oversized/encrypted input refusal; literal and phrase search,
format filters, escaped metacharacters, precise locators, different same-name
files, duplicate hash indicators, incremental changes, cancellation, reopen,
stale/missing inputs, sidecar recovery, no-overwrite export and index-only
removal. Real Windows UI accessibility, resize, scan cancellation, actual
source-open behavior, packaging and representative performance must be tested
before stable release. A source-only preview is not a native installer.
