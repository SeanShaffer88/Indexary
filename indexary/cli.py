"""Command-line entry point; no implicit scanning or file execution."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from .library import Library, default_workspace

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="indexary", description="Offline structured document indexing; originals stay untouched.")
    parser.add_argument("--library", type=Path, default=default_workspace(), help="App-owned index/record directory")
    commands = parser.add_subparsers(dest="command")
    scan = commands.add_parser("scan", help="Index explicit files and folders")
    scan.add_argument("paths", nargs="+", type=Path)
    search = commands.add_parser("search", help="Search literal words or quoted phrases")
    search.add_argument("query")
    search.add_argument("--format", dest="fmt")
    search.add_argument("--limit", type=int, default=100)
    commands.add_parser("list", help="List indexed documents and stale status")
    info = commands.add_parser("show", help="Show the canonical record")
    info.add_argument("id", type=int)
    export = commands.add_parser("export", help="Export JSON to a new file; source path and metadata omitted by default")
    export.add_argument("id", type=int)
    export.add_argument("destination", type=Path)
    export.add_argument("--include-path", action="store_true", help="Include private source path and metadata")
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
                result = library.scan(args.paths)
            elif args.command == "search":
                result = library.search(args.query, args.fmt, args.limit)
            elif args.command == "list":
                result = library.list_documents()
            elif args.command == "show":
                result = library.get_document(args.id)
            elif args.command == "export":
                result = {"exported": str(library.export_json(args.id, args.destination, args.include_path))}
            elif args.command == "remove":
                library.remove_document(args.id)
                result = {"removed_index_entry": args.id}
            else:
                raise ValueError("Unknown command")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.command == "scan" and (result["errors"] or result["cancelled"] or result["mirror_errors"]):
            return 1
        return 0
    except (OSError, ValueError, KeyError, sqlite3.Error) as e:
        print(f"Indexary: {e}", file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
