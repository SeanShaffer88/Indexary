# Optional PDF table / geometry experiment

**Linux-only developer preview; Windows deliberately unavailable.** Normal
PDF indexing uses pypdf and has no new dependencies. The optional provider
does not replace baseline text, FTS results, page counts or OCR status.
Detected element order, headings, table semantics and coordinates may be
wrong. The local deterministic engine performs no OCR.

## Explicit activation

A developer who already has Java 11+ and the exact verified OpenDataLoader PDF
2.7.0 distribution may extract its bundled JAR to an explicit local folder.
The application neither downloads nor installs software. Do not fetch or
execute an unverified JAR. The provider is Linux-only pending native Windows
process/resource/network boundary qualification; no weaker-network fallback.
Linux must support unprivileged network namespaces and have `unshare` and
`prlimit` on PATH.

Official distribution: https://pypi.org/project/opendataloader-pdf/2.7.0/
Exact wheel: `opendataloader_pdf-2.7.0-py3-none-any.whl`, 22,873,526 bytes,
SHA-256 `c31e0d89fd582176d63e20447d64275cca66fe1b17749b13735cd46cb087ae3d`.
Inside it, `opendataloader_pdf/jar/opendataloader-pdf-cli.jar`, 24,408,829 bytes, SHA-256
`69c9a63964fee62f4894c09d8016126dadcfbf09d6e09799c8f14a31f630b08e`.
PyPI metadata and publishing provenance were verified, including metadata
SHA-256 `9b8e7336e1b06d5358769ca495e5e4d4ae20e3daa298e7296cfc041096c4de64`.

```sh
python -m indexary --library /private/index scan /local/documents --pdf-layout-jar /local/provider/opendataloader-pdf-cli.jar
python -m indexary --library /private/index scan /local/documents --pdf-layout-jar /local/provider/opendataloader-pdf-cli.jar --refresh-pdf-layout
python -m indexary --library /private/index show 1
python -m indexary --library /private/index export 1 /local/export.json --include-layout
```

The provider runs only for requested PDFs. A current successful layout is
skipped on repeat; refresh retries it. Unchanged sources retain their document
ID, text, FTS row identities and basic status. Failures are separate layout
provenance; a previously valid alternate remains valid for the same exact
source bytes with a failed `last_attempt`. Failed initial alternate runs
leave basic extraction searchable. A changed source is reindexed under the
normal stale/error rules: never preserve a stale alternate. CLI nonzero
status on a layout failure does not mean the basic scan failed; inspect
`layout_errors` separately.

Canonical JSON stores the provider, version, JAR digest and experimental
`blocks` in `metadata.pdf_layout`, with page numbers, provider PDF point
coordinates (not pixels), and 1-based table row/column/span metadata. JSON
export omits private metadata by default; `--include-layout` explicitly
includes this alternate, not other metadata or source path, and contains
document text. Existing schema version and basic records are unchanged.

## Isolation and bounds

The verified JAR and exact SHA-256 source bytes are copied into a private
temporary staging directory. Linux admission walks parent directories using
FD-relative no-follow opens; the leaf is opened no-follow/nonblocking and
must be regular. Staging uses bounded chunks, exact JAR size and digest,
checks original descriptor metadata and visible path identity, and refuses
growth, replacement, and links. No unbounded JAR read or copy. The runtime
must be supplied from a trusted local installation: absolute paths resolved
from the user's trusted PATH for Java, unshare and prlimit are prerequisite,
not validated executables or a promise against a malicious PATH. The JVM runs inside its own network namespace
with hybrid/image output explicitly off and one worker thread. Failure to
create that namespace exits before Java starts. No automatic fallback to a
networked process. The JVM is launched without shell and without inherited
Java/proxy configuration; no output beside the original. Limits: source
64MiB, 200 layout pages, 8MiB output file, 10,000 parsed element visits,
1M text characters, 40-level nesting; 35 CPU seconds, 40s wall limit,
2GiB virtual address space, 384MiB heap, 64MiB direct memory, 128MiB
metaspace, 64MiB compressed class space, 64MiB code cache, 128 descriptors.
Cancellation and timeout attempt bounded Linux process-group kill/reap while cleaning
staging. A cleanup timeout or OSError is normalized as layout failure; cancellation
remains cancellation if cleanup cannot be confirmed. This is not a full adversarial filesystem sandbox; do not treat a
PDF parser as a security boundary against arbitrary hostile native code.

## Evidence and limits

Actual OpenJDK 21.0.13.1 / Python 3.12.16, Linux, 2.7.0 official JAR.
Standalone qualification in a network namespace showed only loopback,
an external connect failed ENETUNREACH, two 5-page conversions produced
identical JSON within about 0.62–0.68s wall, and original hashes matched.
Merged bordered table correctly returned eight cells, row/column/span,
page and cell bounding boxes. Mixed/image-only/blank pages were not
misrepresented as OCR. Malformed and encrypted PDFs refused. Three
two-column fixtures retained the tokens but interleaved the columns
incorrectly: **not a reading-order guarantee**.

New integrated test harness: `INDEXARY_ODL_TEST_JAR=/verified/jar python -m unittest discover -s tests -p test_pdf_layout.py -v`.
Synthetic-only, no personal documents. Requires ReportLab for real fixtures.
Tests establish exact cells, page and bbox, unchanged PDF upgrade + TXT skip,
same ID and FTS rows, repeated skip, optional failures, changed-source error,
private export, stale CAS refusal, malformed schema, actual CLI,
PID reaping on cancellation/timeout, simulated cleanup failure and fail-closed
platform behavior. Additional independent SQLite interleave fixtures prove
newer changed-byte rescans survive an older optional worker that returns
or fails, preserving their canonical metadata, FTS rows and mirror. The
same-size/same-mtime changed-byte fixture suppresses the old baseline when no
new scan has committed. Staging tests cover growth, replacement, links,
nonblocking FIFO refusal and mismatched digest.
The Windows provider remains unavailable; no native Windows isolation,
physical-user performance, adversarial corpus, rotations, complex tables,
or general reading-order guarantee is claimed.

## Licensing

Indexary remains MIT and does not bundle this JAR. The provider's core
is Apache-2.0, but its distributed JAR has separately licensed component
notices including veraPDF under MPL-2.0. Keep the full official distribution's
LICENSE, NOTICE, THIRD_PARTY_LICENSES.md, THIRD_PARTY_NOTICES.md and all
included third-party license texts when distributing any runtime. Review
exact component obligations before redistribution. See the release source:
https://github.com/opendataloader-project/opendataloader-pdf/blob/v2.7.0/THIRD_PARTY/THIRD_PARTY_LICENSES.md
and https://opendataloader.org/docs/license. No hybrid model or runtime was
downloaded or bundled with Indexary.
