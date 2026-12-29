# Optional offline OCR provider (experimental)

OCR is opt-in and accepts one rendered PNG page. Indexary does not install, discover, update, or download the engine, language data, or models; it does not send pixels or text to a remote service. The existing extractor is primary: the default indexed-document missing-text action uses OCR only on PDF pages with no native extracted text. Any native text excludes that page from the default pass. An independently selected native-text page may be explicitly recognized as supplemental whole-page OCR; see OCR-GUI.md. The lower-level PNG provider is not a standalone image-indexing feature. Do not replace valid PDF text, interpret OCR output as guaranteed transcription, or silently duplicate searchable sections. Store PDF page locator and OCR provenance (provider/version/model hash/language and renderer identity). Treat no_text, unavailable, timeout, failed, invalid_image, limit, and cancelled as distinct outcomes; none is successful recognized text. Retain existing text and expose partial/unavailable state for failed pages. Existing documents do not refresh automatically when OCR becomes available; an explicit indexed-document OCR action is required.

## Integration API

    from pathlib import Path
    from indexary.ocr import TesseractOCR

    provider = TesseractOCR(Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe"),
                            Path(r"C:\Program Files\Tesseract-OCR\tessdata"),
                            "eng")
    capability = provider.capability()
    if capability.available:
        result = provider.recognize_png(rendered_png, timeout=10, cancel=cancel_callback)
        if result.status == "ok":
            # Index only this actual page's text with OCR provenance.
            pass

The configured executable and model must be explicitly trusted local Windows paths. Do not infer them from documents, PATH or untrusted metadata. Only ordinary Windows disk-volume drive paths are admitted: UNC, device/redirector/DOS alias or mapped network drives, reparse/symlink components, reserved device names, alternate streams, and non-.exe executables are rejected before file probing/spawn. The provider is unavailable on other platforms rather than assuming their filesystem is local. Capability identifies engine/model file hashes and verifies Tesseract 5 version. File fingerprint reads are capped at 128 MiB each; identity/size/timestamps and SHA are compared before/after version probe and each recognition. Changes invalidate the session and discard any produced text until an explicitly reconfigured provider is created. These checks are not a security boundary against hostile concurrent replacement of a trusted installation. A capability check is not proof recognition actually works. The caller should check capability once at the start of an explicit scan session, use a cumulative document/page/time budget, call one page at a time with the remaining time, and respect the existing extraction section and text cap. Capability and model bundle changes require explicit refresh/provenance handling. No bundled dependency or installation in this change.

PNG framing, CRC, max 16 MiB input, 4096 max edge, 12 million maximum pixels, 8192 max chunks and recognized pixel formats are validated. Animated PNG rejected, ancillary metadata removed before sending to decoder; transparency retained. Native still parses compressed pixels and is not security sandboxed. Tesseract reads PNG via stdin and returns plain UTF-8 text via stdout; no document pathname, persistent OCR raster, shell, or arbitrary model options. Direct subprocess stdout is limited to 256 KiB and stderr to 32 KiB, page timeout 20 seconds max, polling cancellation, direct child terminated on failure. One OpenMP thread, sanitized runtime environment. This bounds process/I/O but is **not** an OS memory quota, network sandbox, descendant process supervisor, hard filesystem quota, or defense against untrusted executables. Native parser/engine must remain trusted and independently maintained. No network tracing was performed; code has no networking/downloader or URL argument route.

## Windows native proof and repeat

At qualification on Windows, Toolbox OcrBatch route points to Tesseract OCR v5.4.0.20240606/Leptonica1.84.1, installed English and OSD models, engine SHA256 BABB405F4366B480D02CD8FF2BAC8D497170F6C1711CE6F3D5D8BF0FB7FA6ED9, English traineddata SHA256 7D4322BD2A7749724879683FC3912CB542F19906C83BCC1A52132556427170B2.

    $env:INDEXARY_TEST_TESSERACT = 'C:\Program Files\Tesseract-OCR\tesseract.exe'
    $env:INDEXARY_TEST_TESSDATA = 'C:\Program Files\Tesseract-OCR\tessdata'
    python -m unittest discover -s tests -p test_ocr.py -v

Without those explicit paths the real engine test skips, not passes. Actual Windows offscreen generated 1400 x 820 grayscale/white contrast text fixture recognized all invented text lines (blank-line separation preserved), blank PNG yields no_text, original bytes unchanged, explicit cancel returns cancelled. Thirteen other tests cover local-only admission, reparse rejection, bounded fingerprint growth, session change rejection before/during recognition, process limits with actual Python children, unavailable provider, path/language config, PNG boundaries and metadata removal, failure semantics and provenance. No personal document or desktop capture used. An additional actual image-only PDF test with the shared preview renderer and pypdf confirms the page has no text layer, renders within 2400 edge at the expected aspect ratio, recognizes all three invented lines (including SYNTHETIC ARCHIVE 7362), leaves source bytes intact and no PNG cache. Run test_ocr_pdf.py in an integrated checkout with the optional renderer and pypdf dependencies; it skips when those are unavailable. This proves the two native providers work together; indexing, refresh and GUI/packaged OCR acceptance remain separate.

## Licensing

Tesseract engine is Apache-2.0: https://github.com/tesseract-ocr/tesseract/blob/main/LICENSE
Official model repository is Apache-2.0: https://github.com/tesseract-ocr/tessdata/blob/main/LICENSE
Installed Windows package has Apache-2.0 notice in doc/LICENSE; its exact third-party runtime binaries have separate licenses and their distribution terms/signatures have not been comprehensively reviewed. Use the already installed user-configured dependency; **do not redistribute it or models** with Indexary from this proof. If a future release bundles OCR, verify exact upstream archive/model origin/hash and all dependency notices/licenses first.

## Pure PDF enrichment pass

For explicit PDF OCR, the separate helper `indexary.ocr_pdf.enrich_pdf_ocr(extracted, path, expected_sha256, provider, workspace=..., cancel=..., progress=...)` returns an independent common extraction; it does not change the library or source. The default pass uses only the native metadata.pages_without_text list, excluding prior completed pages, failed/unvisited native pages and any page with existing nonempty content. Native sections remain prefix-identical; recognized text appends kind ocr_page and locator {page:N, source:"ocr"}. Metadata adds only ocr_pages (page, outcome, pinned engine/model hashes, language, version, renderer policy and version where available, source SHA, truncation) and ocr_completed_pages. Successful no-text outcomes count as completed, not recognized text. A pass processes at most eight new pages within a cumulative 90-second budget, capped render and recognition child durations of 20 seconds or remaining budget, whichever is shorter. Repeated successful passes skip completed pages. Existing extraction character and section bounds are enforced, with explicit truncation provenance. Baseline warnings remain unchanged prefix; add a concise progress summary where space permits. Best-effort OCR text remains partial, not a guarantee of every visual character. Only the actual library can publish this result after revalidating original source SHA and its exact prior record with a CAS update. If any attempted page fails, cancellation occurs, capability changes, or timeout occurs, raise OCRPassError (with OCRPassCancelled/OCRPassTimeout as appropriate) and discard the whole pass. A successful capped pass can commit completed pages; another explicit pass may process remaining ones. This is a process budget and boundary checks, not a hard operating-system deadline for a local filesystem stall.

Synthetic test_ocr_pdf_enrichment.py covers all-or-nothing failure after prior page success, timeout/cancel/change discard, eight-page batches and exact append-only cumulative state, no-text outcomes, existing-text preservation and section/total character limits. Actual test_ocr_pdf.py uses the real baseline extractor on an image-only PDF, shared PDFium preview and real Tesseract, then pure enrichment with exact native locators/provenance and repeat no-op. Index/FTS/CAS and packaged UI remain separate integration gates.


## Explicit indexed-PDF OCR

The desktop action uses a separately approved exact canonical revision, or the CLI can
invoke one pass for an index ID (never a scan option):

    python -m indexary --library E:\MyIndex ocr 42 --tesseract "C:\Program Files\Tesseract-OCR\tesseract.exe" --tessdata "C:\Program Files\Tesseract-OCR\tessdata" --language eng

Use the same trusted paths you explicitly selected in the GUI. CLI output is a JSON
status/provenance summary, not OCR text or the executable/model paths. View the
record with show or search its text afterward. The CLI does not discover or install
OCR dependencies. Repeating the command skips completed eligible pages. Successful
no-text outcomes are recorded but never represented as proof that a page is blank.
The baseline native extraction remains, and changed-source reading must be rescanned.

The actual Windows synthetic raster PDF fixture also passed the complete Library
scan, explicit OCR transaction, FTS search for the recovered phrase with page 1
OCR locator, no-op repeat and reopen; exact PDF bytes and provider digests were
verified and no raster cache remained. This is synthetic native-source qualification,
not general OCR accuracy or packaged GUI acceptance.
