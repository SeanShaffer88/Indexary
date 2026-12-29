# Indexary

**Find the passage. Keep the original.** An offline document index and portable
structured JSON export tool.

Indexary reads explicitly selected files, extracts searchable sections, and
maintains a private library. Original documents stay where they are. The
initial development version does not edit documents or run embedded content,
and does not use online services.

## 0.6.0-dev private development preview

Python 3.11+ with Tk and SQLite FTS5, plus pypdf 6.21.4 for PDF text. The source
distribution is MIT licensed; pypdf is BSD-3-Clause. Office Open XML
extraction needs no Microsoft Office installation. Use a separate environment
containing the pinned PDF dependency.

From the project directory:

```text
python -m indexary --help
python -m indexary.gui --help
```

Select only the folders or files you intend to index. Windows admits ordinary
fixed/removable disk-volume paths; network mappings, DOS aliases and other
unverified drive identities are refused. The library and JSON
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
memory isolation is not claimed. The app shows the extracted passage and its real locator.

This preview adds bounded search recovery after indexed files move or change,
an optional on-demand original PDF page viewer, and explicit local Tesseract OCR
for PDF pages with no native extracted text. The default skips pages containing
native text. For a mixed page (typed header/footer with scanned content), select its
indexed section and choose **OCR page N (supplemental)**, or use CLI
`ocr ID --page N` with the same local engine options. Only that physical page is
recognized; supplemental text is stored separately and may repeat native text.
Recognition errors are possible. OCR needs an explicitly selected installed
engine/model; nothing downloads or installs them. See [OCR setup](docs/OCR-GUI.md).

Use the optional project-local preview dependency, pinned pypdfium2 5.16.1, for
PDF rendering and explicit selected-page native text maps on Windows.
**Map PDF page N text** (CLI: map-page ID --page N) records provider text
rectangles with original canvas coordinates and source provenance, without
changing indexed native text or OCR. Export maps explicitly with
--include-geometry; see [PDF page maps](docs/PDF-PAGE-GEOMETRY.md).
These rectangles are not reconstructed reading order or inferred table cells.
A complete saved map can also be inspected on its exact original page:
open **View PDF page N**, enable **Show mapped regions**, select or
literal-filter visible text rectangles and inspect their text. The
overlay checks the same rendered snapshot's PDFium crop/rotation
corner mapping; it never creates new maps or changes search data.
Experimental structured PDF layout from OpenDataLoader is available only
through its explicitly selected, qualified Linux route; Windows intentionally
refuses it and keeps the native text index. See [PDF layout limits](docs/PDF-LAYOUT-EXPERIMENT.md).
The separate [LiteParse experiment](docs/LITEPARSE-EXPERIMENT.md) is a Windows
developer-only qualification adapter, not connected to the app. Its
coordinates and output are not native page maps or rendered overlays.
This 0.6.0-dev successor reconciles the contextual PDF reader from 0.5.0-dev
with the developer-only LiteParse experiment. It does not add a Windows
LiteParse layout provider, new runtime dependency, or new user-facing feature.
Office rendering, region-only OCR, nested archive extraction and page-accurate
external viewer navigation remain future work. This is an unsigned private
development preview, not a stable installer.
