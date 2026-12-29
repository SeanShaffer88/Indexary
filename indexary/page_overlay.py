"""Read-only, exact-page PDF map projection. No layout or reading-order inference."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any
import math
import json

from .pdf_geometry import (COORDINATES, PROVIDER_VERSION, PDFIUM_VERSION, MAX_MAP_PAGES, MAX_MAP_BYTES,
                           GeometryError, valid_box, validate_geometry)

MAX_FIND = 2000


@dataclass(frozen=True)
class DisplayRegion:
    index: int
    text: str
    box: tuple[float, float, float, float]


def snapshot_maps(values: Any, digest: str) -> dict[int, dict]:
    """Copy only bounded, individually validated and unambiguous map records."""
    if not isinstance(values, list) or len(values) > MAX_MAP_PAGES:
        return {}
    result = {}
    size = 0
    seen = set()
    duplicates = set()
    for value in values:
        if not isinstance(value, dict) or type(value.get("page")) is not int or not 1 <= value["page"] <= 1000:
            continue
        page = value["page"]
        if page in seen:
            duplicates.add(page)
        seen.add(page)
        try:
            checked = validate_geometry(value,page,digest)
            size += len(json.dumps(checked,ensure_ascii=False,allow_nan=False).encode("utf8"))
            if size > MAX_MAP_BYTES:
                return {}
            result[page] = deepcopy(checked)
        except GeometryError:
            continue
    for page in duplicates:
        result.pop(page, None)
    return result


def expected_corners(rotation: int, width: int, height: int) -> list[list[int]]:
    """PDF bounding-box corners BL, BR, TR, TL, in top-down bitmap coordinates."""
    if (type(rotation) is not int or rotation not in (0, 90, 180, 270)
            or type(width) is not int or type(height) is not int
            or not 0 < width <= 2400 or not 0 < height <= 2400):
        raise GeometryError("Invalid page image transform.")
    return {
        0: [[0, height], [width, height], [width, 0], [0, 0]],
        90: [[0, 0], [0, height], [width, height], [width, 0]],
        180: [[width, 0], [0, 0], [0, height], [width, height]],
        270: [[width, height], [width, 0], [0, 0], [0, height]],
    }[rotation]


def project_regions(saved: dict, mapping: Any, page: int, digest: str,
                    size: tuple[int, int]) -> tuple[DisplayRegion, ...]:
    """Project visible complete native rectangles only with matching renderer proof.

    mapping comes from the same verified byte snapshot render, not an assumed
    crop/rotation transform. PDFium PageToDevice must confirm all four corners.
    """
    saved = validate_geometry(saved, page, digest)
    if saved["status"] != "ok":
        raise GeometryError("No complete saved native text map for this page.")
    if not isinstance(mapping, dict) or set(mapping) != {
            "page", "sha256", "provider_version", "pdfium_version", "coordinates",
            "bbox", "rotation", "size", "corners"}:
        raise GeometryError("The page renderer did not provide a qualified mapping.")
    if (type(mapping["page"]) is not int or mapping["page"] != page or mapping["sha256"] != digest
            or mapping["provider_version"] != PROVIDER_VERSION or mapping["pdfium_version"] != PDFIUM_VERSION
            or mapping["coordinates"] != COORDINATES or not valid_box(mapping["bbox"])
            or mapping["bbox"] != saved["page_bbox"] or type(mapping["rotation"]) is not int
            or mapping["rotation"] != saved["rotation"] or not isinstance(mapping["size"], list)
            or any(type(v) is not int for v in mapping["size"]) or mapping["size"] != list(size)):
        raise GeometryError("Saved map and rendered page do not have matching provenance.")
    width, height = size
    corners = expected_corners(saved["rotation"], width, height)
    if (not isinstance(mapping["corners"], list) or len(mapping["corners"]) != 4
            or any(not isinstance(c, list) or len(c) != 2 or any(type(v) is not int for v in c)
                   for c in mapping["corners"]) or mapping["corners"] != corners):
        raise GeometryError("PDFium did not confirm this page's crop and rotation mapping.")
    left, bottom, right, top = saved["page_bbox"]
    origin, x_corner, _, y_corner = corners

    def point(x: float, y: float) -> tuple[float, float]:
        u, v = (x-left)/(right-left), (y-bottom)/(top-bottom)
        return (origin[0] + u*(x_corner[0]-origin[0]) + v*(y_corner[0]-origin[0]),
                origin[1] + u*(x_corner[1]-origin[1]) + v*(y_corner[1]-origin[1]))

    result = []
    for region in saved["regions"]:
        a,b,c,d = region["bbox"]
        # Native text rectangles can cross crop boundaries. Never draw or
        # offer entirely clipped rectangles as if they were on the page.
        a,b,c,d = max(a,left), max(b,bottom), min(c,right), min(d,top)
        if a >= c or b >= d:
            continue
        pts = [point(x,y) for x in (a,c) for y in (b,d)]
        box = (max(0,min(q[0] for q in pts)), max(0,min(q[1] for q in pts)),
               min(width,max(q[0] for q in pts)), min(height,max(q[1] for q in pts)))
        if not all(math.isfinite(x) for x in box) or box[0] >= box[2] or box[1] >= box[3]:
            continue
        result.append(DisplayRegion(region["index"],region["text"],box))
    return tuple(result)


def filter_regions(regions: tuple[DisplayRegion,...], query: str) -> tuple[DisplayRegion,...]:
    """Case-insensitive literal region-text filtering; not equivalent to FTS."""
    if len(query) > MAX_FIND:
        raise ValueError("Find text is limited to 2,000 characters.")
    needle = query.strip().casefold()
    return tuple(region for region in regions if not needle or needle in region.text.casefold())


def hit_test(regions: tuple[DisplayRegion,...], x: float, y: float) -> DisplayRegion | None:
    matching = [r for r in regions if r.box[0] <= x <= r.box[2] and r.box[1] <= y <= r.box[3]]
    # Overlaps are legitimate. Choose smallest visible rectangle then stable
    # provider index; keyboard region list always exposes all visible matches.
    return min(matching,key=lambda r: ((r.box[2]-r.box[0])*(r.box[3]-r.box[1]),r.index),default=None)
