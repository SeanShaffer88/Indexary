# Experimental LiteParse provider (internal proof only)

This source adapter is deliberately **not connected to Indexary's scan, GUI,
CLI, search, or persistence**. The existing native text extractor and optional
Linux OpenDataLoader route remain unchanged. It does not weaken the latter's
network-isolation requirement. This is a Windows-only, explicitly invoked
qualification capability, not a new release feature.

## Reviewed artifact

- Official Apache-2.0 source: https://github.com/run-llama/liteparse
- [crates-v2.26.0 release](https://github.com/run-llama/liteparse/releases/tag/crates-v2.26.0), commit `6269ef2cd43ce25e0fa48509509febf7a85f731e`.
- Official x64 portable archive: `lit-windows-x64.tar.gz`, 12,472,165 bytes,
  SHA-256 `6ffae77a5e5283ecfc36243e4856d9aca4a20786b81235bf874d7ec1852ace8b`.
- `lit.exe` and sibling `pdfium.dll` are pinned by SHA-256 and exact size in
  the adapter. The binaries are unsigned; the release asset digest was verified,
  not an independently attested reproducible build. No runtime is redistributed.
  Review bundled dependency notices and security advisories before packaging.

## Internal contract

The caller supplies an exact local PDF and known SHA-256, explicit `lit.exe`,
app-owned local scratch directory, a trusted independent full-page viewport
inventory `(width, height)` in PDF points, and a cancellation callback that
raises on cancellation. No path discovery, auto-download, provider credentials,
GUI, or write to the source PDF/library occurs. The adapter stages reviewed
file bytes into a temporary workspace, rejects changed identities and digests,
forces no OCR, no links, one worker, and empty model/data directories. It uses a
small allowlisted environment and bounded piped stdout and deadline. Exact
source/runtime identities and hashes are checked again after extraction; the
original paths are not passed to the child. Staged source, executable and DLL
identities and hashes are checked again after the child exits. This is not a memory quota,
network sandbox, general process-tree sandbox or protection against an attacker
with concurrent writes to the same account's working directory. The stdout
deadline kills and reaps the direct child, not an independently managed process
tree; an unexpected descendant inheriting stdout could retain the pipe and
leave a blocked daemon reader after the bounded join. Failure is returned, not
a claim of descendant termination or isolation. Only trusted
local inputs and a reviewed runtime are in scope. Production invocation needs
independent Windows confinement qualification and additional error handling.

The response accepts only all requested pages in order, matching the independent
viewport dimensions. A blank/image-only page is explicitly `no_native_text`.
LiteParse's success exit is insufficient: `--target-pages 99` returned zero
pages despite exit 0; `--max-pages 1` returned one of three pages despite exit 0.
Geometry uses rotated crop viewport, top-left origin, PDF points. It must never
be treated as Indexary's bottom-left canvas geometry or pixel overlay receipt.
Only bounded native text items and simple rectangular table cells/references
are projected. Row-major cell bands must not overlap beyond a 0.5-point rounding
tolerance (and at most 10% of the smaller adjacent band); referenced item boxes need positive intersection and centers inside
the corresponding cell with that same tolerance. Cell text must match the
referenced items after whitespace normalization. These are consistency checks,
not independent proof of inferred cell semantics. Unknown paths/metadata are
not retained. No guarantee of correct
reading order, merged cells, headings or OCR accuracy. This proof does not add
an OCR route even though LiteParse itself supports one.

## Qualification

Run `python -B -m unittest discover -s tests -p test_liteparse_layout.py -v`.
The optional Windows tests run only when `INDEXARY_LITEPARSE_TEST_EXE` points to
an independently reviewed exact portable executable, `INDEXARY_LITEPARSE_TEST_FIXTURES`
points to the prior *synthetic* Indexary `native geometry.pdf` and `synthetic scan.pdf`
with the exact test hashes, and `INDEXARY_LITEPARSE_TEST_SCRATCH` points to a
fresh local owned directory. They do not download, install, activate a provider,
or access a user document. The real fixture checks a 2x2 detected table, crop and
rotation, blank and textless pages, incorrect expected inventory, wrong artifact,
changed source during extraction, and a bounded synthetic process output/deadline.
The test suite is not a substitute for production network isolation or malicious
PDF/OS-level sandbox testing.

If later connected to the product, keep it optional, retain native text as the
search authority, create separate provenance and explicit review UI, fail closed
on any source generation change, and validate coordinate mapping against actual
rendered pixels before any overlay. No automatic OCR, metadata import or provider
fallback. Requalify the precise integration commit and compare existing native
results; do not assume this isolated proof applies to a later build.
