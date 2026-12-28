# Optional local OCR in Indexary

OCR is an explicit action on a selected, nonstale PDF containing pages where
normal PDF text extraction found no text. Existing extracted text remains
separate; OCR text can contain recognition errors. The original is not changed.
The default missing-text pass still skips pages containing any native text.
For one successfully indexed mixed page, select its section in the source
inspector, optionally view the original, then choose **OCR page N
(supplemental)...**. The confirmation names the exact page and explicitly
discloses whole-page recognition, possible errors and duplicated native text.
It does not infer whether an image is present or attempt region-only OCR.
Native text and native extraction status remain unchanged, and the supplemental
section and receipt have distinct labels/scope. A repeat on the same source
revision is a no-op. The selected page and revision are bound to confirmation;
changing either during setup prevents OCR. Failed, capped-unvisited and
already-completed pages cannot be selected.

CLI equivalent (same explicit local engine and model selection; use only the
actual indexed document ID and 1-based page number):

    python -m indexary --library INDEX ocr ID --page N --tesseract ENGINE --tessdata MODEL_DIR

Omitting `--page` still uses the original empty-page-only pass. Supplemental OCR
runs at most one page per request with the same time, size, cancellation and
source-hash boundaries. The stored path is re-admitted as a local drive before
source stat/digest. Windows admits ordinary fixed/removable local disk-volume
letters only; network mappings, DOS aliases, redirectors, and unresolved drive
identities fail closed. The same restriction applies to new library scans.
These are best-effort checks, not a race-proof filesystem security boundary. The result is searchable under its real PDF page with
locator source `ocr_supplemental`; local JSON records retain a separate
`ocr_supplemental_pages` receipt with renderer, engine/model hashes and scope.
This is not OCR layout reconstruction or an accuracy guarantee.

1. Index a PDF as usual, then choose it in Library or Search.
2. Choose **OCR missing text (N)…** in the source inspector. The dialog says
   how many pages remain and how many (at most eight) can run in this pass.
3. Choose a trusted installed Tesseract executable, its local `tessdata`
   directory, and one installed recognition language code (such as `eng`).
   The conventional Windows install path is offered as a literal suggestion
   when the dialog is opened; existence is not probed before Start OCR. No tool discovery, installation or
   network activity occurs. Start OCR explicitly authorizes that executable.
4. **Start OCR** begins an indeterminate progress display. **Cancel OCR** stops
   the pass; the library publishes only a successfully completed pass. If a
   source or canonical revision changes during setup or before the worker starts,
   reopen OCR to confirm the current index record.
5. Search recognized terms or choose the separate `PDF page N (OCR)` section.
   The inspector flags OCR-generated text, and the end-of-pass status reports
   checked pages, pages with recognized text, and remaining eligible pages.
   A completed page with no text recognized is not a promise that the page
   is empty. Repeat the explicit action for any remaining pages.

OCR processing is optional and local; the PDF renderer and installed
Tesseract model must be available. Tesseract is not silently bundled or
installed. Native regular document extraction and the PDF preview remain
available separately. OCR, indexing, and visual render work are not launched
concurrently through the same window's controls.

Verification: `python -m unittest discover -s tests -p test_ocr_ui.py -v` exercises
production GUI action/queue/cancel/refresh methods using synthetic canonical
records and mock Tk widgets plus mock local provider/library. It checks
eligibility, recognized versus native labeling, changed-record refusal and
no provider invocation after cancelled setup. This is source-state evidence,
not native visual/keyboard or packaged OCR qualification; those require the
integrated worker and a controlled synthetic image-only PDF on Windows.

Native smoke on an approved graphical test lane:

    $env:INDEXARY_TEST_TESSERACT='C:\Program Files\Tesseract-OCR\tesseract.exe'
    $env:INDEXARY_TEST_TESSDATA='C:\Program Files\Tesseract-OCR\tessdata'
    python -m indexary.gui_ocr_smoke --scratch E:\DevWork
    Indexary.exe --self-test E:\DevWork NEW_REPORT_FILE --self-test-ocr

The separate opt-in smoke paints a synthetic image-only PDF from invented
text, checks that its raster text is not searchable before deliberate OCR,
starts and immediately cancels one pass, starts another explicit pass, checks
canonical OCR provenance and exact search/page locator, and verifies unchanged
original bytes. Only the configuration-dialog return is substituted. No user
files or desktop pixels are captured. It does not claim physical user
acceptance or cancellation during an already-running OCR executable.
