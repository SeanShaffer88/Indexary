# Explicit PDF native text page map

Indexary already indexes page text and can render the original PDF page. The
optional selected-page **Map PDF page N text** action adds a separate PDFium
native text-region map to the same local record, without changing native text,
OCR, search passages or the original PDF.

1. Index a local PDF; select its exact page in the inspector. Choose **Map PDF
   page N text...**. The operation is local and cancellable. The resulting
   read-only dialog shows each provider rectangle's text and coordinates.
2. Repeat the action to inspect the saved map. The source SHA-256 and exact
   current document revision are verified before returning a saved map; there
   is no new provider launch for an unchanged already-mapped page.
3. To export it, select **Include mapped page regions** before exporting JSON.
   The default export still excludes metadata and source path. The geometry
   option includes only the page-map metadata unless other explicit metadata
   options are enabled. Export with geometry verifies the same source bytes
   again. Stale or unavailable originals are refused.

CLI equivalent (replace ID and N with the indexed document ID and its
1-based physical PDF page number):

    python -m indexary --library INDEX map-page ID --page N
    python -m indexary --library INDEX export ID output.json --include-geometry

The first command displays only the selected map, and saves the receipt to the
canonical JSON and local sidecar by a compare-and-swap against the reviewed
source revision. The second omits the absolute source path by default. Maps
are metadata only; normal scanning does not create them. Reindexing changed
source bytes discards obsolete geometry, with the rest of the old extraction.
Known stale records do not present old geometry. Map inspection and explicit
geometry export verify byte identity even when size and timestamp match.

## What the coordinates mean

The provider is the pinned PDFium 5.16.1 binding / PDFium
161.0.8216.0@sourcebuild-toolchained, already distributed in the isolated
page-renderer worker. It provides native text rectangles and text inside each
rectangle. The bbox field is [left, bottom, right, top] in provider PDF canvas
units, not pixels; each map records page bounding box (media/crop intersection),
clockwise rotation, source SHA and physical page. Rectangles are returned in
provider order. These are **not** reconstructed paragraphs, reading order,
tables, cells, or accessible document structure. Text in overlapping regions
may repeat or contain nearby material. Rectangles can overlap or extend outside
the crop box; the bounding boxes are not normalized or clipped to an image.
An image-only no_text result does not prove an empty page.

## Limits and safety

- Explicit mapping only, one current page at a time on Windows, at most
  16 stored page maps per document.
- At most 20,000 native characters, 512 provider rectangles, 50,000 UTF-16
  units of rectangle text per page; 2 MiB parent-worker output and cumulative
  page-map JSON per document. Partial status identifies a count/text/rectangle
  limit; unprocessed rectangles are not invented or truncated silently.
- PDF snapshot is read-only, capped at 64 MiB, exact indexed SHA-256. A strict
  local drive/component check precedes file reads in both parent and worker;
  the frozen worker or development module/interpreter and working directory
  are admitted before launch.
  A local Windows subprocess is limited to 20 seconds, with cancellation and
  direct-child termination. Native parser isolation is not a hardened OS
  sandbox, race-proof filesystem boundary, or hard memory quota.
- No PDF actions, form interaction, OCR, model download, external Java or
  network requests; no persistent raster or geometry provider process.
- Failed/cancelled operations preserve prior committed maps and native
  search. A changed or inaccessible source suppresses stale search passages
  and current geometry display; the historical receipt is retained by existing
  index/sidecar recovery semantics. Successful geometry never updates FTS.

Native qualification uses generated synthetic PDFs (interleaved columns,
bordered table-like rectangles, crop and rotation, blank/encrypted pages,
source mutation, cancellation, CAS and repeat). See exact release receipt
for actual counts and frozen worker/GUI/CLI outcomes. This does not establish
general reading-order or table extraction accuracy.
