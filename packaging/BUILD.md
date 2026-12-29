# Windows private preview build instructions and 0.1.0 receipt

Built 2026-12-27 on Windows 11 x64 26300 using installed CPython 3.15.3,
Tk, SQLite FTS5 and PyInstaller 6.22.3. Runtime Python package dependency
pypdf 6.21.4 wheel SHA256
33e4fb41ca352810eb4e9838aa0d82d6888a5f8bf682f43e99cce5faa666255c
matched the PyPI publisher digest. Only project-local dependency staging.

The worker, GUI and CLI use PyInstaller onedir. For packaging, put each
distribution in a fresh staging directory. Use paths to source and the
project-local pypdf target directory. All builds exclude optional PIL,
brotli, _brotli, cryptography, Crypto and numpy to avoid pulling unrelated
installed libraries. Build commands (replace SRC, DEPS and OUT paths;
set PyInstaller work/cache paths under OUT):

python -m PyInstaller --onedir --console --name IndexaryWorker --paths SRC --paths DEPS --copy-metadata pypdf --exclude-module PIL --exclude-module brotli --exclude-module _brotli --exclude-module cryptography --exclude-module Crypto --exclude-module numpy SRC/packaging/worker_entry.py

python -m PyInstaller --onedir --windowed --name Indexary --paths SRC --paths DEPS --copy-metadata pypdf --exclude-module PIL --exclude-module brotli --exclude-module _brotli --exclude-module cryptography --exclude-module Crypto --exclude-module numpy SRC/packaging/gui_entry.py

python -m PyInstaller --onedir --console --name IndexaryCLI --paths SRC --paths DEPS --copy-metadata pypdf --exclude-module PIL --exclude-module brotli --exclude-module _brotli --exclude-module cryptography --exclude-module Crypto --exclude-module numpy SRC/packaging/cli_entry.py

Compose the three generated onedir outputs, preserving _internal directories:
Indexary.exe and GUI _internal at root; worker/IndexaryWorker.exe and its
_internal; cli/IndexaryCLI.exe and its _internal; copy the exact worker to
cli/worker/ too. Include matching dependency notices. No global installation.

The GUI development self-test uses two explicit arguments:
Indexary.exe --self-test SCRATCH_DIRECTORY NEW_REPORT_FILE
It operates on synthetic temporary documents and quits. The smoke gate passes
when report text ends EXACT PACKAGED GUI SMOKE EXIT 0 and process exit is zero.
The packaged CLI can be tested against synthetic PDF, TXT, CSV as documented.

Recheck every dependency notice before public distribution; this is an unsigned
private development preview, not a stable installer.

## 0.2.0-dev PDF page viewer and local OCR

Source users may explicitly install the `preview` extra in their project-local
Python environment. Do not install globally. The indexed text inspector remains
usable without it; attempts to view original PDF pages show an explicit missing
renderer message. No dependency is downloaded by the installed application.

Official PyPI `pypdfium2` 5.16.1 Windows x86-64 wheel (Python 3, ABI none):
https://pypi.org/project/pypdfium2/5.16.1/

- File: `pypdfium2-5.16.1-py3-none-win_amd64.whl`, 4,294,249 bytes.
- SHA-256: `90e3484ee3eec10daddf2d1509e7d7bd06e845437b76941e870720633df13391`.
- Official code: https://github.com/pypdfium2-team/pypdfium2
- The Python binding is Apache-2.0 / BSD-3-Clause. PDFium and all included
  third-party dependency notices must accompany redistributions; preserve the
  entire wheel `pypdfium2-5.16.1.dist-info/licenses/` tree, including
  `BUILD_LICENSES/`. Do not relabel those licenses as MIT. PDFium project:
  https://pdfium.googlesource.com/pdfium/+/refs/heads/main/LICENSE

The renderer is invoked by the existing worker executable only when a page is
requested. For the Windows onedir worker build, stage the verified wheel in the
isolated DEPS directory and add `--collect-all pypdfium2 --collect-all
pypdfium2_raw --copy-metadata pypdfium2`. Include all original license files
again in the distributable notices. The GUI and CLI themselves do not import
PDFium. Copy the pypdfium2 distribution metadata into each so the OCR receipt
can record the renderer version; do not copy the PDFium DLL into either UI
process distribution. No PIL dependency is needed for PNG encoding. Verify the final worker
includes its PDFium DLL, version metadata and dependency license tree, and test
its exact frozen `--preview` route on Windows before a release. No claim of
frozen/package qualification is made by source-only tests.

Preview reads exactly one SHA-256-verified snapshot, up to 64 MiB. It renders a
static RGB page without interactive PDF actions or annotations, caps the image
edge at 2400 pixels and child runtime at 20 seconds by default (60 maximum),
and deletes temporary output. Local non-reparse checks and pre/post-open file
identity are best-effort checks, not race-proof against a hostile filesystem.
Cancellation reaps the direct child; termination uncertainty is reported.
Rendering is optional, on-demand, not cached or
submitted to an online service. The child process is isolated from the GUI,
but is not a hardened malware sandbox; Windows native memory consumption is
not a hard-capped security boundary. Plain/Office/archive records continue to
show extracted text and locator, not a falsely reconstructed page layout.

For actual graphical verification after the normal GUI smoke, run the separate
synthetic two-color PDF test with exact source text locators:

    python -m indexary.gui_preview_smoke --scratch E:\DevWork
    Indexary.exe --self-test E:\DevWork NEW_REPORT_FILE --self-test-preview

This opt-in test requires the renderer in the worker distribution. It checks
page two from search, page one navigation, pixel content via Tk, zoom, stale
hash rejection, and plain-text fallback. Do not run on a user's occupied desktop.


## Exact 0.2.0-dev build plan (before native frozen qualification)

Use the clean, independently reviewed integration commit in a fresh output
directory. Existing project-local dependencies only: pypdf 6.21.4 and the
SHA-256 verified pypdfium2 wheel above; do not install packages globally or
change PATH. Build three onedir distributions with the installed pinned
PyInstaller 6.22.3; pass explicit `--distpath`, `--workpath`, and `--specpath`
inside that output directory. Set TEMP/TMP and PyInstaller config cache to its
owned scratch. Use the baseline commands above with these exact changes:

- All: add the project-local PDFium wheel extraction directory via
  `--paths PREVIEW_DEPS`; keep the pinned pypdf directory and baseline excludes.
- Worker: add `--collect-all pypdfium2 --collect-all pypdfium2_raw --copy-metadata pypdfium2`.
  Verify the worker includes the version metadata, the PDFium DLL, and license
  tree. This same complete worker is duplicated under cli/worker; compare all
  relative paths and bytes.
- GUI and CLI: add `--copy-metadata pypdfium2 --exclude-module pypdfium2 --exclude-module pypdfium2_raw`;
  verify dist-info metadata remains present for OCR provenance and no PDFium DLL
  is reachable in either process distribution.
- Retain the complete original dependency notices from both wheels under
  a separate notices directory, including every PDFium BUILD_LICENSES file.
  Compare those files to the verified wheel, not merely their names. Preserve
  normal bundled Python/Tcl/Tk and PyInstaller notices from the private baseline
  distribution and inspect the exact selected runtime dependencies again.
- Compose exactly the same worker/GUI/CLI layout as above; no installer or
  signing, no global changes, no Tesseract executable/model/runtime DLLs, no
  OpenDataLoader JAR or Java runtime. OCR uses only a trusted explicit installed
  local Tesseract configuration; optional layout route fails closed on Windows.

Version 0.2.0-dev corresponds to package metadata 0.2.0.dev0. Record exact source
commit/tree and every distributed file SHA-256/size in a manifest. Include
notices and documentation, never fixtures, personal source text, or build caches.
Qualify frozen CLI help, scan, bounded search status, explicit OCR and repeat;
run the app-owned synthetic baseline, exact-page preview and OCR GUI smoke paths
on a free controlled Windows desktop, or an approved guest with exact local OCR
dependencies. Native source and headless UI tests are not packaged acceptance.

## 0.3.0-dev selected-page supplemental OCR

Use the same exact three-distribution build recipe and dependencies from
0.2.0-dev. Package metadata is now 0.3.0.dev0; keep Tesseract/Java/models
unbundled. The source worker is identical in scope: explicit bounded page
rendering only. The new CLI `ocr ID --page N` and inspector action record
independent whole-page supplemental OCR, not replacement native text. Frozen
qualification must cover both original image-only and mixed native+image
fixtures, verified original hashes and source locators, explicit opt-in,
cancellation, repeat, and native text preservation. Include the existing
baseline and page-preview GUI checks. The expanded `--self-test-ocr` smoke
exercises both OCR actions through actual GUI buttons and the actual worker
with the trusted test-only provider chooser return substituted; it does not
replace physical user acceptance. Start on an explicitly authorized separate
graphical lane, never capture personal desktop content. Include a new
commit/tree-specific source manifest and package file hashes rather than
reuse any earlier qualification receipt.


## 0.4.0-dev explicit PDF selected-page text maps

Use the exact same pinned pypdf/PDFium and three onedir distribution recipe
above. Source version 0.4.0.dev0; the PDFium worker additionally dispatches
--geometry using explicit selected-page/source hash. No new dependency,
Tesseract/model/Java bundle, or new automatic scan action. Qualify the exact
frozen map-page ID --page N CLI command, path-omitting geometry export,
repeat/invalid-page/stale source behavior, plus legacy OCR and preview.
The expanded --self-test-preview exercises the actual GUI selected-page map
dialog, read-only region text and coordinates, metadata-only export, and
stale refusal. Run baseline and OCR GUI smoke unchanged. The map is PDFium
native text rectangles, not inferred tables or reading order. See the exact
source, package manifests and current native qualification receipt.


## 0.6.0-dev contextual PDF reader integration

Build the same three Windows x64 onedir entry points with pinned pypdf 6.21.4,
pypdfium2 5.16.1 and PDFium DLL; no new dependencies. Version 0.6.0.dev0.
The separate LiteParse developer experiment remains disconnected from the app;
no LiteParse runtime is bundled and Windows structured layout remains unsupported.
The existing worker --preview route accepts an optional --mapped mode for
bounded same-snapshot native transform metadata plus PNG, and --local for
explicit plain-image retry through the same strict local admission.
Ordinary legacy --preview output remains unchanged.

Run the complete source suite and the existing frozen CLI regression before
packaging. The --self-test-preview GUI fixture now exercises an actual
verified saved-page overlay, direct mapped-page action, literal native
rectangle filter, selected text, settled 680x500 layout and keyboard
traversal, zoom/navigation, strict ordinary-image retry, and stale refusal.
Use synthetic inputs only. Raw coordinates and rectangle text are not
reconstructed reading order or table cells, and may include hidden or
cropped glyphs; no per-glyph visual/OCR claim.
