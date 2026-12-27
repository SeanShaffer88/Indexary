# Indexary 0.1.0-dev qualification

- Cloud source: original integrated suite 43/43 passed. Added cross-platform
  fixture test for raw backslash ZIP path; Linux test fixture fix passed.
- Windows source: 44 cases, 39 passed, 5 skipped. Three skips are optional
  real Office fixture-generator libraries not installed on this host (OOXML
  synthetic tests passed; equivalent generated real fixtures passed on Linux).
  Two skips lack Windows symlink privilege (refusal verified on Linux and
  in ZIP symlink test). Native test initially found two test-fixture problems;
  fixed them without waiving assertions. Foreign database refusal and rename
  confirmed actual handle cleanup.
- Windows native GUI smoke: 16 reported checks passed, including actual scan,
  search, inspected passage, JSON export, all three themes, collapsible panes,
  mapped controls at 1040x650 and 830x540, actual file-type filter, changed-source
  suppression, stale refusal and stable fixtures. Fixed real narrow-window
  layout via scrollable details and adaptive minimum-width sash.
- Exact packaged GUI smoke: the identical suite passed, process exit 0.
- Exact packaged CLI: three synthetic documents (PDF, TXT, CSV) indexed,
  search matched PDF page 1, JSON export omitted path/metadata, repeat scan
  skipped all three, source SHA hashes matched. Mixed PDF's blank page is
  explicitly marked partial. Packaged worker extracted the synthetic PDF
  without PYTHONPATH or installed pypdf; no external resources used.
- Synthetic metadata/index benchmark (Linux, 1200 docs / 9600 sections, no
  extraction throughput): seed 3.2605 s; list 0.033 s; first 100 hits 0.0552 s;
  reopen 0.0401 s; subsequent search 0.0503 s.
- Real Windows rendering beyond mapped controls, physical keyboard/screen
  reader and high DPI, OCR, legacy/other file formats, large real-document
  extraction throughput, cold deployment on a separate PC and installer
  qualification remain additional work. No production release.
- Windows parser worker has timeout/cancellation, not a hardened OS sandbox
  or job-memory limit. Treat hostile files conservatively.

All tests used synthetic documents. User sources and reference clips are not
included in the source/package.
