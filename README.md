# Indexary

**Find the passage. Keep the original.** An offline document index and portable
structured JSON export tool.

Indexary reads explicitly selected files, extracts searchable sections, and
maintains a private library. Original documents stay where they are. The
initial development version does not edit documents or run embedded content,
and does not use online services.

## Development preview

Python 3.11+ with Tk and SQLite FTS5, plus pypdf 6.21.4 for PDF text. The source
distribution is MIT licensed; pypdf is BSD-3-Clause. Office Open XML
extraction needs no Microsoft Office installation. Use a separate environment
containing the pinned PDF dependency.

From the project directory:

```text
python -m indexary --help
python -m indexary.gui --help
```

Select only the folders or files you intend to index. The library and JSON
records contain document text; protect them like the original working files.
The developer test suite uses synthetic documents, not private user data.

## Design and verification

See [the blueprint](docs/DESIGN.md). This is a development preview, not a
stable Windows release. Actual extraction status and qualification limits
belong in the verification receipt.

The CLI accepts a named library directory before the subcommand:

```text
python -m indexary --library ./private-library scan ./example-documents
python -m indexary --library ./private-library search "a phrase" --format pdf
python -m indexary --library ./private-library list
python -m indexary --library ./private-library show 1
python -m indexary --library ./private-library export 1 ./document.json
python -m indexary --library ./private-library gui
```

Use `--include-path` only when the export should also contain private path and
source metadata. The default export still contains all extracted text and
locators: review it before sharing. The parser's 64 MiB file cap and 45-second
deadline intentionally stop overly large or unresponsive documents. Windows
memory isolation is not claimed. OCR, embedded rendered PDF/Office previews,
nested archive extraction and page-accurate external viewer navigation are
future work. The app shows the extracted passage and its real locator.
