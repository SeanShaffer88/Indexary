"""Real Tk synthetic desktop qualification; does not index any user files.

Run on Windows or a graphical test machine:
    python -m indexary.gui_smoke --scratch E:\\DevWork

Covers real scan/search and explicit export with only the file-picker return
substituted. Does not claim a physical user's acceptance, OCR or external viewer
launch, screenshot fidelity, or Windows screen reader/DPI behavior.
"""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import tempfile
import time
import traceback
import tkinter as tk
from unittest.mock import patch

from .gui import FILTERS, IndexaryWindow


def wait_for(root: tk.Tk, condition, label: str, errors: list[str], limit: float=35) -> None:
    until=time.monotonic()+limit
    while time.monotonic()<until:
        root.update()
        if errors:
            raise AssertionError("Tk callback failed: "+errors[0])
        if condition():
            print("PASS",label,flush=True)
            return
        time.sleep(.025)
    raise AssertionError("Timed out: "+label)


def run(scratch: Path|None = None) -> int:
    # Temporary workspace is the only location written. No user library opens.
    with tempfile.TemporaryDirectory(prefix="indexary-gui-proof-",dir=scratch) as tmp:
        base=Path(tmp)
        documents=base/"synthetic-documents"
        documents.mkdir()
        workspace=base/"library"
        guide=documents/"Fixture guide.txt"
        guide.write_text("Header\nneedlelex is only here.\nFurther information.\n",encoding="utf-8")
        csv=documents/"Fixture inventory.csv"
        csv.write_text("item,amount\nbluebox,17\n",encoding="utf-8")
        before={p:p.read_bytes() for p in (guide,csv)}
        root=tk.Tk()
        root.title("Indexary synthetic desktop qualification")
        errors:list[str]=[]
        def capture_callback(kind,value,tb):
            errors.append("".join(traceback.format_exception(kind,value,tb)))
        root.report_callback_exception=capture_callback
        app=IndexaryWindow(root,workspace)
        root.title("Indexary synthetic desktop qualification")
        try:
            wait_for(root,lambda:app.initialized,"first-open empty local index",errors)
            assert not app.rows
            app._start_scan([documents])
            wait_for(root,lambda:not app.scan_busy and len(app.rows)==2,"explicit recursive scan, two fixtures",errors)
            app.search_var.set("needlelex")
            wait_for(root,lambda:app.result_var.get().startswith("Search") and len(app.rows)==1 and app.current_doc is not None and "needlelex" in app.preview.get("1.0","end"),"search result and actual passage inspector",errors)
            assert "Line" in app.location_var.get() or app.selected.get("locator")  # extractor supplies actual locator
            assert str(app.open_button.cget("state")) == "normal"
            dest=base/"fixture-export.json"
            with patch("indexary.gui.filedialog.asksaveasfilename",return_value=str(dest)):
                app.export_button.invoke()
                wait_for(root,lambda:dest.is_file() and not app.action_busy,"explicit GUI JSON export via current selection",errors)
            exported=json.loads(dest.read_text(encoding="utf-8"))
            assert exported.get("schema_version")==1
            assert "path" not in exported.get("source",{}),"export should redact absolute source path by default"
            assert exported.get("sections"),"export must retain structured sections"
            # Exercise real theme application on constructed widgets.
            for name in ("Dark","AMOLED","Light"):
                app.theme_var.set(name)
                app._apply_palette()
                root.update()
                expected={"Dark":"#0d1720","AMOLED":"#000000","Light":"#ffffff"}[name]
                assert app.preview.cget("background") == expected
                assert app.style.lookup("Treeview","fieldbackground")==expected
                print("PASS",name,"palette applied",flush=True)
            # Manipulate the real panedwindow and text style, not fake object state.
            app._toggle_filters(); root.update()
            assert str(app.sidebar) not in app.panes.panes()
            app._toggle_filters(); root.update()
            assert str(app.sidebar) in app.panes.panes()
            app._toggle_inspector(); root.update()
            assert str(app.inspector) not in app.panes.panes()
            app._toggle_inspector(); root.update()
            assert str(app.inspector) in app.panes.panes()
            print("PASS both collapsible panes restored",flush=True)
            for size, zoom_steps in (("1040x650",2),("830x540",-2)):
                root.geometry(size)
                change=1 if zoom_steps>0 else -1
                for _ in range(abs(zoom_steps)):
                    app._resize_text(change)
                root.update_idletasks(); root.update()
                for wid in (app.search_entry, app.add_files_button, app.add_folder_button, app.tree, app.export_button, app.cancel_button):
                    assert wid.winfo_ismapped() and wid.winfo_width()>1 and wid.winfo_height()>1, f"Widget not mapped at {size}: {wid}"
                print("PASS actual mapped controls at",size,"font",app.ui_size,flush=True)
            # Explicit empty search + filter on CSV via the real list widget.
            app.search_var.set("")
            wait_for(root,lambda:app.result_var.get().startswith("Library") and len(app.rows)==2,"clear search",errors)
            csv_filter=next(i for i,(_,k) in enumerate(FILTERS) if k=="csv")
            app.filter_list.selection_clear(0,"end"); app.filter_list.selection_set(csv_filter); app._filter_selected()
            wait_for(root,lambda:len(app.rows)==1 and next(iter(app.rows.values())).get("format")=="csv","actual file-type filter",errors)
            # Stale source must not appear as a current search hit or allow export.
            guide.write_text("changed file",encoding="utf-8")
            app.filter_var.set(""); app.search_var.set("needlelex"); app._refresh()
            wait_for(root,lambda:app.result_var.get().startswith("Search") and not app.rows,"stale search result suppressed",errors)
            app.search_var.set(""); app._refresh()
            wait_for(root,lambda:len(app.rows)==2 and any(row.get("stale") for row in app.rows.values()),"stale record visible in library",errors)
            stale_id=next(iid for iid,row in app.rows.items() if row.get("stale"))
            app.tree.selection_set(stale_id); app._selection_changed()
            wait_for(root,lambda:app.current_doc is not None and app.current_doc.get("stale") and str(app.export_button.cget("state"))=="disabled","stale record refuses export",errors)
            assert csv.read_bytes()==before[csv] and guide.read_text(encoding="utf-8")=="changed file"
            assert not errors, errors
            print("PASS synthetic originals preserved except intentional stale fixture change; no GUI callbacks failed",flush=True)
        finally:
            app.query_worker.close(); app.detail_worker.close()
            root.destroy()
    return 0


def main() -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch",type=Path,help="Parent for disposable synthetic index and source fixtures")
    args=parser.parse_args()
    return run(args.scratch)


if __name__=="__main__":
    raise SystemExit(main())
