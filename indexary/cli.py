"""Command-line entry point; no implicit scanning or file execution."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from .library import Library, default_workspace, ocr_revision

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="indexary", description="Offline structured document indexing; originals stay untouched.")
    parser.add_argument("--library", type=Path, default=default_workspace(), help="App-owned index/record directory")
    commands = parser.add_subparsers(dest="command")
    scan = commands.add_parser("scan", help="Index explicit files and folders")
    scan.add_argument("paths", nargs="+", type=Path)
    scan.add_argument("--pdf-layout-jar", type=Path, help="Opt in to experimental pinned local PDF table/geometry provider (Linux qualification only)")
    scan.add_argument("--refresh-pdf-layout", action="store_true", help="Retry layout even when bytes and previous layout are current; requires --pdf-layout-jar")
    search = commands.add_parser("search", help="Search literal words or quoted phrases")
    search.add_argument("query")
    search.add_argument("--format", dest="fmt")
    search.add_argument("--limit", type=int, default=100)
    search.add_argument("--status", action="store_true", help="Include bounded search completeness diagnostics (JSON object)")
    commands.add_parser("list", help="List indexed documents and stale status")
    info = commands.add_parser("show", help="Show the canonical record")
    info.add_argument("id", type=int)
    ocr = commands.add_parser("ocr", help="Explicitly OCR one indexed PDF's eligible pages (local Windows provider)")
    ocr.add_argument("id", type=int)
    ocr.add_argument("--tesseract", required=True, type=Path, help="Trusted local Tesseract executable")
    ocr.add_argument("--tessdata", required=True, type=Path, help="Trusted local language data directory")
    ocr.add_argument("--language", default="eng", help="Installed single OCR language (default eng)")
    ocr.add_argument("--page", type=int, help="Explicitly recognize one indexed native-text PDF page as supplemental whole-page OCR (may duplicate native text)")
    geometry = commands.add_parser("map-page", help="Explicitly inspect and store native PDF text rectangles for one indexed page (Windows)")
    geometry.add_argument("id", type=int)
    geometry.add_argument("--page", required=True, type=int, help="1-based PDF page number")
    export = commands.add_parser("export", help="Export JSON to a new file; source path and metadata omitted by default")
    export.add_argument("id", type=int)
    export.add_argument("destination", type=Path)
    export.add_argument("--include-path", action="store_true", help="Include private source path and metadata")
    export.add_argument("--include-layout", action="store_true", help="Include experimental PDF geometry without private path or other metadata")
    export.add_argument("--include-geometry", action="store_true", help="Include explicitly mapped PDF text regions without private path or other metadata")
    remove = commands.add_parser("remove", help="Remove one index entry and its owned JSON mirror; never delete original")
    remove.add_argument("id", type=int)
    commands.add_parser("gui", help="Open the local desktop app")
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "gui":
        from .gui import main as gui_main
        gui_main(args.library)
        return 0
    try:
        # A redirected Windows console may default to a legacy code page.
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        with Library(args.library) as library:
            if args.command == "scan":
                result = library.scan(args.paths, pdf_layout_jar=args.pdf_layout_jar, refresh_pdf_layout=args.refresh_pdf_layout)
            elif args.command == "search":
                diagnosed = library.search_with_status(args.query, args.fmt, args.limit)
                result = diagnosed if args.status else diagnosed["results"]
                if not args.status and not diagnosed["complete"]:
                    print("Indexary: search incomplete; results may omit matches. Use --status for diagnostics.", file=sys.stderr)
            elif args.command == "list":
                result = library.list_documents()
            elif args.command == "show":
                result = library.get_document(args.id)
            elif args.command == "ocr":
                from .ocr import TesseractOCR
                approved = library.get_document(args.id)
                provider = TesseractOCR(args.tesseract, args.tessdata, args.language)
                record = library.enrich_pdf_ocr(args.id, provider, expected_revision=ocr_revision(approved),
                    **({"supplemental_page": args.page} if args.page is not None else {}))
                metadata = record["metadata"]
                result = {"id": record["id"], "status": record["status"],
                          "ocr_completed_pages": metadata.get("ocr_completed_pages", []),
                          "ocr_pages": metadata.get("ocr_pages", [])}
                if args.page is not None:
                    result.update(selected_page=args.page,
                                  ocr_supplemental_completed_pages=metadata.get("ocr_supplemental_completed_pages", []),
                                  ocr_supplemental_pages=metadata.get("ocr_supplemental_pages", []))
            elif args.command == "map-page":
                approved = library.get_document(args.id)
                record = library.map_pdf_geometry(args.id, args.page, expected_revision=ocr_revision(approved))
                result = next(item for item in record["metadata"]["pdf_page_geometry"] if item["page"] == args.page)
            elif args.command == "export":
                result = {"exported": str(library.export_json(args.id, args.destination, args.include_path,
                    include_layout=args.include_layout, **({"include_geometry": True} if args.include_geometry else {})))}
            elif args.command == "remove":
                library.remove_document(args.id)
                result = {"removed_index_entry": args.id}
            else:
                raise ValueError("Unknown command")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.command == "scan" and (result["errors"] or result["cancelled"] or result["mirror_errors"] or result["layout_errors"]):
            return 1
        return 0
    except KeyboardInterrupt:
        print("Indexary: interrupted.", file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, sqlite3.Error, TimeoutError) as e:
        print(f"Indexary: {e}", file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
