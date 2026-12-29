"""Indexary's offline desktop library/search interface (Tk/ttk).

Run with ``python -m indexary.gui [--library path]``. No directory is indexed
until the user explicitly chooses Add files or Add folder.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, font, messagebox, ttk
from typing import Any, Callable, Mapping

from .visual_preview import preview_page, search_summary
from .preview_dialog import PagePreviewDialog
from .ocr_dialog import choose_ocr_provider
from .pdf_geometry import MAP_KEY, geometry_page_available
from .ocr_ui_logic import (OCR_PASS_PAGES, eligible_ocr_pages, ocr_page_counts, ocr_pass_summary, ocr_text_section,
                           eligible_supplemental_page, supplemental_pass_summary, SUPPLEMENTAL_SOURCE)

from .gui_logic import (OPENABLE, PALETTES, choose_preview, format_locator,
                        format_name, highlight_spans, one_line, readable_text,
                        safe_open_target, scan_summary, section_title, status_name)


FILTERS: tuple[tuple[str, str | None], ...] = (
    ("All files", None), ("PDF", "pdf"), ("Word", "docx"), ("Excel", "xlsx"),
    ("PowerPoint", "pptx"), ("Text", "txt"), ("Markdown", "md"), ("CSV", "csv"),
    ("HTML", "html"), ("HTM", "htm"), ("ZIP", "zip"),
)


class LatestLane:
    """Serial read worker. Replace queued obsolete requests; never touches Tk."""
    def __init__(self, output: queue.Queue, name: str):
        self.output = output
        self.pending: queue.Queue = queue.Queue(maxsize=1)
        self.closed = False
        threading.Thread(target=self._run, name=name, daemon=True).start()

    def submit(self, kind: str, token: int, fn: Callable[[], Any]) -> None:
        if self.closed:
            return
        try:
            self.pending.get_nowait()
        except queue.Empty:
            pass
        self.pending.put_nowait((kind, token, fn))

    def _run(self) -> None:
        while True:
            task = self.pending.get()
            if task is None:
                return
            kind, token, fn = task
            try:
                self.output.put((kind, token, fn(), None))
            except Exception as exc:
                self.output.put((kind, token, None, str(exc)))

    def close(self) -> None:
        self.closed = True
        try:
            self.pending.get_nowait()
        except queue.Empty:
            pass
        self.pending.put_nowait(None)


def _launch_target(target: Path) -> None:
    # Deliberate local-only OS action. Never interpret shell syntax or a URL.
    if os.name == "nt":
        os.startfile(str(target))  # type: ignore[attr-defined]
    else:
        opener = ["open", str(target)] if sys.platform == "darwin" else ["xdg-open", str(target)]
        subprocess.Popen(opener, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)


class IndexaryWindow:
    def __init__(self, root: tk.Tk, workspace: Path):
        self.root = root
        self.workspace = workspace
        self.output: queue.Queue = queue.Queue()
        self.query_worker = LatestLane(self.output, "Indexary search")
        self.detail_worker = LatestLane(self.output, "Indexary inspector")
        self.search_generation = 0
        self.detail_generation = 0
        self.scan_generation = 0
        self.action_generation = 0
        self.scan_cancel = threading.Event()
        self.scan_busy = False
        self.ocr_busy = False
        self.geometry_busy = False
        self.geometry_cancel = threading.Event()
        self.geometry_target = None
        self.geometry_dialog = None
        self.ocr_cancel = threading.Event()
        self.ocr_pending_pages: tuple[int, ...] = ()
        self.ocr_supplemental_page: int | None = None
        self.action_busy = False
        self.closing = False
        self.search_after: str | None = None
        self.inspector_layout_after: str | None = None
        self.sash_layout_after: str | None = None
        self.sashes_initialized = False
        self.rows: dict[str, dict] = {}
        self.selected: dict | None = None
        self.current_doc: Mapping[str, Any] | None = None
        self.preview_sections: list[Mapping[str, Any]] = []
        self.visual_dialog: PagePreviewDialog | None = None
        self.cached_counts: dict[str, int] = {}
        self.initialized = False
        self.filters_visible = True
        self.inspector_visible = True
        self.ui_size = 11
        self.theme_var = tk.StringVar(value="Light")
        self.search_var = tk.StringVar()
        self.filter_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(value="Opening local library…")
        self.scan_var = tk.StringVar(value="Add files or a folder to begin.")
        self.result_var = tk.StringVar(value="Library")
        self.total_var = tk.StringVar(value="")
        self.title_var = tk.StringVar(value="No selection")
        self.location_var = tk.StringVar(value="Choose a result to inspect its source.")
        self.path_var = tk.StringVar(value="")
        self.detail_var = tk.StringVar(value="")
        self.section_var = tk.StringVar(value="")
        self.include_path_var = tk.BooleanVar(value=False)
        self.include_geometry_var = tk.BooleanVar(value=False)
        self.root.title("Indexary — Offline document library")
        self.root.geometry("1220x760")
        self.root.minsize(830, 540)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.style = ttk.Style(root)
        if "clam" in self.style.theme_names():
            self.style.theme_use("clam")
        self.body_font = font.Font(root, family="Segoe UI" if os.name == "nt" else "TkDefaultFont", size=self.ui_size)
        self.heading_font = font.Font(root, family=self.body_font.actual("family"), size=self.ui_size + 1, weight="bold")
        self.brand_font = font.Font(root, family=self.body_font.actual("family"), size=self.ui_size + 8, weight="bold")
        self._build()
        self._apply_palette()
        self._bind_keys()
        self.search_var.trace_add("write", self._debounce_search)
        self.root.after(70, self._poll)
        self._queue_sash_layout()
        self.root.after_idle(self.search_entry.focus_set)
        self._refresh()

    def _build(self) -> None:
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(2, weight=1)
        header = ttk.Frame(self.root, padding=(14, 10, 14, 5))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)
        ttk.Label(header, text="Indexary", style="Brand.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(header, text="Offline library  •  Originals stay untouched", style="Muted.TLabel").grid(row=1, column=0, columnspan=6, sticky="w", pady=(2, 0))
        ttk.Label(header, text="Appearance", style="Muted.TLabel").grid(row=0, column=2, padx=(8, 5))
        theme = ttk.Combobox(header, textvariable=self.theme_var, values=tuple(PALETTES), width=10, state="readonly")
        theme.grid(row=0, column=3, sticky="e")
        theme.bind("<<ComboboxSelected>>", lambda _: self._apply_palette())
        ttk.Button(header, text="Text −", width=7, command=lambda: self._resize_text(-1)).grid(row=0, column=4, padx=(8, 3))
        ttk.Button(header, text="Text +", width=7, command=lambda: self._resize_text(1)).grid(row=0, column=5)

        tool = ttk.Frame(self.root, padding=(14, 4, 14, 10))
        tool.grid(row=1, column=0, sticky="ew")
        tool.columnconfigure(1, weight=1)
        ttk.Label(tool, text="Search").grid(row=0, column=0, padx=(0, 6), sticky="w")
        self.search_entry = ttk.Entry(tool, textvariable=self.search_var)
        self.search_entry.grid(row=0, column=1, sticky="ew", padx=(0, 6), ipady=3)
        self.search_entry.bind("<Return>", self._do_search)
        ttk.Button(tool, text="Search", style="Accent.TButton", command=self._do_search).grid(row=0, column=2, padx=(0, 4))
        ttk.Button(tool, text="Clear", command=self._clear).grid(row=0, column=3, padx=(0, 8))
        # The second row avoids squeezing the primary search field at narrow widths.
        actions = ttk.Frame(tool)
        actions.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(7, 0))
        self.add_files_button = ttk.Button(actions, text="Add files…", command=self._add_files)
        self.add_files_button.pack(side="left", padx=(0, 3))
        self.add_folder_button = ttk.Button(actions, text="Add folder…", command=self._add_folder)
        self.add_folder_button.pack(side="left", padx=3)
        self.filters_button = ttk.Button(actions, text="Hide filters", command=self._toggle_filters)
        self.filters_button.pack(side="left", padx=3)
        self.inspector_button = ttk.Button(actions, text="Hide details", command=self._toggle_inspector)
        self.inspector_button.pack(side="left", padx=(3, 0))

        self.panes = ttk.Panedwindow(self.root, orient="horizontal")
        self.panes.grid(row=2, column=0, sticky="nsew", padx=14)
        self.panes.bind("<Configure>", self._queue_sash_layout, add="+")
        self.panes.bind("<ButtonRelease-1>", self._queue_sash_layout, add="+")
        self.sidebar = ttk.Frame(self.panes, padding=(10, 10), style="Panel.TFrame")
        self.sidebar.columnconfigure(0, weight=1)
        ttk.Label(self.sidebar, text="LIBRARY", style="Section.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 7))
        ttk.Label(self.sidebar, textvariable=self.total_var, style="PanelMuted.TLabel", wraplength=165).grid(row=1, column=0, sticky="ew", pady=(0, 9))
        ttk.Separator(self.sidebar).grid(row=2, column=0, sticky="ew", pady=(0, 9))
        ttk.Label(self.sidebar, text="FILE TYPE", style="Section.TLabel").grid(row=3, column=0, sticky="w", pady=(0, 7))
        # Type filters scroll when enlarged text or a short display makes them tall.
        self.sidebar.rowconfigure(4, weight=1)
        filter_frame = ttk.Frame(self.sidebar, style="Panel.TFrame")
        filter_frame.grid(row=4, column=0, sticky="nsew")
        filter_frame.columnconfigure(0, weight=1)
        filter_frame.rowconfigure(0, weight=1)
        self.filter_list = tk.Listbox(filter_frame, activestyle="dotbox", exportselection=False, selectmode="single", font=self.body_font, borderwidth=0, highlightthickness=1, width=15)
        self.filter_list.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(filter_frame, orient="vertical", command=self.filter_list.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.filter_list.configure(yscrollcommand=sb.set)
        self._rebuild_filters()
        self.filter_list.bind("<<ListboxSelect>>", self._filter_selected)
        ttk.Label(self.sidebar, text="Only files you choose are indexed.", style="PanelMuted.TLabel", wraplength=160).grid(row=5, column=0, sticky="ew", pady=(9, 0))

        self.center = ttk.Frame(self.panes, padding=(10, 10), style="Panel.TFrame")
        self.center.columnconfigure(0, weight=1)
        self.center.rowconfigure(1, weight=1)
        top = ttk.Frame(self.center, style="Panel.TFrame")
        top.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        top.columnconfigure(0, weight=1)
        ttk.Label(top, textvariable=self.result_var, style="PanelHeading.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(top, text="Refresh", command=self._refresh).grid(row=0, column=1)
        cols = ("name", "type", "location", "passage", "status")
        self.tree = ttk.Treeview(self.center, columns=cols, show="headings", selectmode="browse")
        self.tree.grid(row=1, column=0, sticky="nsew")
        for col, title, width, minimum in zip(cols, ("Document", "Type", "Source location", "Extracted passage", "Status"),
                                               (220, 88, 160, 300, 115), (120, 76, 115, 160, 100)):
            self.tree.heading(col, text=title, anchor="w")
            self.tree.column(col, width=width, minwidth=minimum, stretch=(col in {"name", "passage"}), anchor="w")
        y = ttk.Scrollbar(self.center, orient="vertical", command=self.tree.yview)
        x = ttk.Scrollbar(self.center, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=y.set, xscrollcommand=x.set)
        y.grid(row=1, column=1, sticky="ns")
        x.grid(row=2, column=0, sticky="ew")
        self.tree.bind("<<TreeviewSelect>>", self._selection_changed)
        self.tree.bind("<Return>", self._focus_details)
        self.tree.bind("<Double-1>", self._focus_details)
        ttk.Label(self.center, text="Select a row to inspect its passage. Search matches retain their source location.", style="PanelMuted.TLabel", wraplength=390).grid(row=3, column=0, columnspan=2, sticky="ew", pady=(7, 0))

        self.inspector = ttk.Frame(self.panes, padding=(10, 10), style="Panel.TFrame")
        self.inspector.columnconfigure(0, weight=1)
        self.inspector.rowconfigure(0, weight=1)
        # Under a short display or larger text, the details scroll independently.
        # Action buttons remain pinned; a tall path or warning cannot displace them.
        scroll = ttk.Frame(self.inspector, style="Panel.TFrame")
        scroll.grid(row=0, column=0, sticky="nsew")
        scroll.columnconfigure(0, weight=1)
        scroll.rowconfigure(0, weight=1)
        self.inspector_canvas = tk.Canvas(scroll, borderwidth=0, highlightthickness=0,
                                          width=1, height=1, yscrollincrement=18,
                                          takefocus=True)
        self.inspector_canvas.grid(row=0, column=0, sticky="nsew")
        outer_scroll = ttk.Scrollbar(scroll, orient="vertical", command=self.inspector_canvas.yview)
        outer_scroll.grid(row=0, column=1, sticky="ns")
        self.inspector_canvas.configure(yscrollcommand=outer_scroll.set)
        self.inspector_content = ttk.Frame(self.inspector_canvas, style="Panel.TFrame", padding=(0, 0, 3, 0))
        self.inspector_content.columnconfigure(0, weight=1)
        self.inspector_content.rowconfigure(11, weight=1)
        self.inspector_window = self.inspector_canvas.create_window(0, 0, window=self.inspector_content, anchor="nw")
        self.inspector_canvas.bind("<Configure>", self._queue_inspector_layout)
        self.inspector_content.bind("<Configure>", self._queue_inspector_layout)
        self.inspector_canvas.bind("<Prior>", lambda _: self.inspector_canvas.yview_scroll(-1, "pages"))
        self.inspector_canvas.bind("<Next>", lambda _: self.inspector_canvas.yview_scroll(1, "pages"))
        self.inspector_canvas.bind("<MouseWheel>", lambda e: self.inspector_canvas.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        ttk.Label(self.inspector_content, text="SOURCE INSPECTOR", style="Section.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 7))
        self.inspector_title = ttk.Label(self.inspector_content, textvariable=self.title_var, style="PanelHeading.TLabel", wraplength=315)
        self.inspector_title.grid(row=1, column=0, sticky="ew", pady=(0, 5))
        self.inspector_location = ttk.Label(self.inspector_content, textvariable=self.location_var, style="PanelMuted.TLabel", wraplength=315)
        self.inspector_location.grid(row=2,column=0, sticky="ew", pady=(0, 5))
        self.inspector_path = ttk.Entry(self.inspector_content, textvariable=self.path_var, state="readonly")
        self.inspector_path.grid(row=3,column=0, sticky="ew", pady=(0, 6))
        self.inspector_info = ttk.Label(self.inspector_content, textvariable=self.detail_var, style="PanelMuted.TLabel", wraplength=315)
        self.inspector_info.grid(row=4,column=0, sticky="ew", pady=(0, 6))
        self.section_box = ttk.Combobox(self.inspector_content, textvariable=self.section_var, state="disabled")
        self.section_box.grid(row=5, column=0, sticky="ew", pady=(0, 8))
        self.section_box.bind("<<ComboboxSelected>>", self._display_section)
        self.page_button = ttk.Button(self.inspector_content, text="View original PDF page", command=self._open_page_preview, state="disabled")
        self.page_button.grid(row=6, column=0, sticky="ew", pady=(0, 6))
        self.ocr_button = ttk.Button(self.inspector_content, text="OCR missing PDF text...", command=self._choose_ocr, state="disabled")
        self.ocr_button.grid(row=7, column=0, sticky="ew", pady=(0, 6))
        self.supplemental_button = ttk.Button(self.inspector_content, text="OCR selected page...",
                                              command=self._choose_supplemental_ocr, state="disabled")
        self.supplemental_button.grid(row=8, column=0, sticky="ew", pady=(0, 6))
        self.geometry_button = ttk.Button(self.inspector_content, text="Map PDF page text...", command=self._start_geometry, state="disabled")
        self.geometry_button.grid(row=9, column=0, sticky="ew", pady=(0, 6))
        self.extracted_label = ttk.Label(self.inspector_content, text="Extracted text (not original layout)", style="PanelMuted.TLabel", wraplength=250)
        self.extracted_label.grid(row=10, column=0, sticky="ew", pady=(0, 4))
        text_frame = ttk.Frame(self.inspector_content, style="Panel.TFrame")
        text_frame.grid(row=11, column=0, sticky="nsew")
        text_frame.columnconfigure(0, weight=1)
        text_frame.rowconfigure(0, weight=1)
        self.preview = tk.Text(text_frame, font=self.body_font, wrap="word", width=32, height=6,
                               padx=10, pady=10, borderwidth=0, highlightthickness=1, undo=False, state="disabled")
        self.preview.grid(row=0, column=0, sticky="nsew")
        vs = ttk.Scrollbar(text_frame, orient="vertical", command=self.preview.yview)
        vs.grid(row=0, column=1, sticky="ns")
        self.preview.configure(yscrollcommand=vs.set)
        a = ttk.Frame(self.inspector, style="Panel.TFrame")
        self.inspector_actions = a
        a.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        a.columnconfigure((0, 1), weight=1)
        self.open_button = ttk.Button(a, text="Open original", command=lambda: self._open_source(False), state="disabled")
        self.open_button.grid(row=0, column=0, sticky="ew", padx=(0, 3))
        self.folder_button = ttk.Button(a, text="Open folder", command=lambda: self._open_source(True), state="disabled")
        self.folder_button.grid(row=0, column=1, sticky="ew", padx=(3, 0))
        self.export_button = ttk.Button(a, text="Export JSON…", command=self._export, state="disabled", style="Accent.TButton")
        self.export_button.grid(row=1, column=0, sticky="ew", pady=(6, 0), padx=(0, 3))
        self.remove_button = ttk.Button(a, text="Remove from index…", command=self._remove, state="disabled")
        self.remove_button.grid(row=1, column=1, sticky="ew", pady=(6, 0), padx=(3, 0))
        self.include_path = ttk.Checkbutton(a, text="Include source path + metadata", variable=self.include_path_var, state="disabled", style="Panel.TCheckbutton")
        self.include_path.grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.include_geometry = ttk.Checkbutton(a, text="Include mapped page regions", variable=self.include_geometry_var,
                                               state="disabled", style="Panel.TCheckbutton")
        self.include_geometry.grid(row=3, column=0, columnspan=2, sticky="w", pady=(2, 0))
        for widget in (self.inspector_path, self.section_box, self.page_button, self.ocr_button, self.supplemental_button, self.geometry_button, self.preview):
            widget.bind("<FocusIn>", self._scroll_inspector_focus, add="+")
        self.panes.add(self.sidebar, weight=0)
        self.panes.add(self.center, weight=3)
        self.panes.add(self.inspector, weight=2)

        footer = ttk.Frame(self.root, padding=(14, 9, 14, 10))
        footer.grid(row=3, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        ttk.Label(footer, textvariable=self.status_var, style="Muted.TLabel").grid(row=0,column=0,sticky="w")
        self.progress = ttk.Progressbar(footer, orient="horizontal", mode="determinate", length=180)
        self.progress.grid(row=0, column=1, padx=8, sticky="e")
        self.cancel_button = ttk.Button(footer, text="Cancel scan", command=self._cancel_scan, state="disabled")
        self.cancel_button.grid(row=0,column=2,sticky="e")
        ttk.Label(footer, textvariable=self.scan_var, style="Muted.TLabel", wraplength=720).grid(row=1,column=0,columnspan=3,sticky="ew",pady=(4,0))

    def _apply_palette(self) -> None:
        p = PALETTES.get(self.theme_var.get(), PALETTES["Light"])
        self.root.configure(background=p["bg"])
        s = self.style
        s.configure(".", font=self.body_font, background=p["bg"], foreground=p["text"], bordercolor=p["border"], focuscolor=p["focus"], lightcolor=p["border"], darkcolor=p["border"])
        s.configure("TFrame", background=p["bg"])
        s.configure("Panel.TFrame", background=p["panel"])
        s.configure("TLabel", background=p["bg"], foreground=p["text"])
        s.configure("Muted.TLabel", foreground=p["muted"])
        s.configure("Brand.TLabel", font=self.brand_font, foreground=p["accent"])
        s.configure("PanelHeading.TLabel", font=self.heading_font, background=p["panel"], foreground=p["text"])
        s.configure("Section.TLabel", font=self.heading_font, background=p["panel"], foreground=p["accent"])
        s.configure("PanelMuted.TLabel", background=p["panel"], foreground=p["muted"])
        s.configure("TButton", padding=(8, 5), font=self.body_font, background=p["panel"], foreground=p["text"], focuscolor=p["focus"])
        s.map("TButton", background=[("active", p["hover"]), ("pressed", p["hover"])], foreground=[("disabled", p["muted"])])
        s.configure("Accent.TButton", background=p["selected"], foreground=p["selected_text"])
        s.map("Accent.TButton", background=[("disabled", p["panel"]), ("active", p["selected"])], foreground=[("disabled",p["muted"]), ("!disabled",p["selected_text"])])
        for kind in ("TEntry", "TCombobox"):
            s.configure(kind, fieldbackground=p["field"], background=p["panel"], foreground=p["text"], insertcolor=p["text"], bordercolor=p["border"], selectbackground=p["selected"], selectforeground=p["selected_text"], arrowcolor=p["text"])
            s.map(kind, fieldbackground=[("readonly", p["field"]), ("disabled",p["panel"])], foreground=[("disabled",p["muted"])])
        s.configure("Panel.TCheckbutton", background=p["panel"], foreground=p["text"])
        s.map("Panel.TCheckbutton", foreground=[("disabled",p["muted"])], background=[("active",p["hover"])])
        s.configure("Treeview", background=p["field"], fieldbackground=p["field"], foreground=p["text"], rowheight=max(30, self.ui_size*2+10), font=self.body_font)
        s.map("Treeview", background=[("selected",p["selected"])], foreground=[("selected",p["selected_text"])])
        s.configure("Treeview.Heading", font=self.heading_font, background=p["bg"], foreground=p["text"], padding=(5, 6))
        s.configure("Horizontal.TProgressbar", background=p["accent"], troughcolor=p["field"], bordercolor=p["border"])
        self.inspector_canvas.configure(background=p["panel"])
        if self.visual_dialog is not None:
            self.visual_dialog.canvas.configure(background=p["field"], highlightbackground=p["border"], highlightcolor=p["focus"])
        self.filter_list.configure(background=p["field"], foreground=p["text"], selectbackground=p["selected"], selectforeground=p["selected_text"], highlightbackground=p["border"], highlightcolor=p["focus"])
        self.preview.configure(background=p["field"], foreground=p["text"], selectbackground=p["selected"], selectforeground=p["selected_text"], highlightbackground=p["border"], highlightcolor=p["focus"], insertbackground=p["text"])
        self.preview.tag_configure("match", background=p["hit"], foreground=p["hit_text"])
        self._queue_inspector_layout()
        self._queue_sash_layout()

    def _resize_text(self, change: int) -> None:
        self.ui_size = max(10, min(17, self.ui_size + change))
        self.body_font.configure(size=self.ui_size)
        self.heading_font.configure(size=self.ui_size+1)
        self.brand_font.configure(size=self.ui_size+8)
        self._apply_palette()

    def _bind_keys(self) -> None:
        def bind(sequence: str, fn: Callable[[], Any]) -> None:
            def cb(_event: Any) -> str:
                fn()
                return "break"
            self.root.bind(sequence, cb)
        bind("<Control-f>", self._focus_search)
        bind("<Control-o>", self._add_files)
        bind("<Control-Shift-O>", self._add_folder)
        bind("<Control-e>", self._export)
        bind("<Control-i>", self._toggle_inspector)
        bind("<Control-plus>", lambda: self._resize_text(1))
        bind("<Control-equal>", lambda: self._resize_text(1))
        bind("<Control-minus>", lambda: self._resize_text(-1))

    def _focus_search(self) -> None:
        self.search_entry.focus_set()
        self.search_entry.selection_range(0, "end")

    def _focus_details(self, _event: Any = None) -> str:
        if not self.inspector_visible:
            self._toggle_inspector()
        self.preview.focus_set()
        return "break"

    def _queue_sash_layout(self, _event: Any = None) -> None:
        if self.sash_layout_after is None:
            self.sash_layout_after = self.root.after_idle(self._layout_sashes)

    def _layout_sashes(self) -> None:
        """Keep every visible pane usable without discarding valid user sash choices."""
        self.sash_layout_after = None
        width = self.panes.winfo_width()
        if width < 100:
            return
        # Themed sash widths vary across platforms. Budget conservatively for
        # their actual gaps plus the inspector's horizontal frame padding.
        gap = max(6, int(self.style.lookup("TPanedwindow", "sashwidth") or 6))
        side_min = max(140, self.body_font.measure("Markdown  (999)") + 39)
        detail_min = max(220, self.inspector_actions.winfo_reqwidth() + 24)
        center_min = 150
        n = int(self.filters_visible) + int(self.inspector_visible)
        if n == 0:
            self.sashes_initialized = True
            return
        usable = width - n * gap
        side = 0
        detail = 0
        try:
            if self.filters_visible:
                side = self.panes.sashpos(0)
            if self.inspector_visible:
                detail = width - self.panes.sashpos(n - 1) - gap
            # Compact displays prioritize readable inspector actions. The table
            # has a horizontal scrollbar, so it can yield some width safely.
            if self.filters_visible:
                side = max(side_min, side if self.sashes_initialized else 175)
            if self.inspector_visible:
                detail = max(detail_min, detail if self.sashes_initialized else 355)
            if self.filters_visible and self.inspector_visible:
                side = min(side, max(side_min, usable - detail_min - center_min))
                detail = min(detail, max(detail_min, usable - side - center_min))
                # If very high text scaling leaves insufficient room, preserve
                # the action controls and give center/sidebar their remaining space.
                if side + detail + center_min > usable:
                    side = min(side, max(90, usable - detail - center_min))
            elif self.filters_visible:
                side = min(side, max(90, usable - center_min))
            elif self.inspector_visible:
                detail = min(detail, max(detail_min, usable - center_min))
            if self.filters_visible and self.panes.sashpos(0) != side:
                self.panes.sashpos(0, side)
            if self.inspector_visible:
                target = max(side + gap if self.filters_visible else 0, width - gap - detail)
                if self.panes.sashpos(n - 1) != target:
                    self.panes.sashpos(n - 1, target)
            self.sashes_initialized = True
        except (tk.TclError, ValueError):
            # A pending pane removal can invalidate a sash during geometry changes.
            return

    def _queue_inspector_layout(self, _event: Any = None) -> None:
        if self.inspector_layout_after is None:
            self.inspector_layout_after = self.root.after_idle(self._layout_inspector)

    def _layout_inspector(self) -> None:
        self.inspector_layout_after = None
        width = max(1, self.inspector_canvas.winfo_width())
        available = max(1, self.inspector_canvas.winfo_height())
        wrap = max(80, width - 8)
        for label in (self.inspector_title, self.inspector_location, self.inspector_info, self.extracted_label):
            if int(label.cget("wraplength")) != wrap:
                label.configure(wraplength=wrap)
        # Stretch the passage at generous heights; otherwise expose the entire
        # natural-size inspector through its scrollbar instead of clipping.
        needed = max(available, self.inspector_content.winfo_reqheight())
        self.inspector_canvas.itemconfigure(self.inspector_window, width=width, height=needed)
        self.inspector_canvas.configure(scrollregion=(0, 0, width, needed))
        if needed <= available:
            self.inspector_canvas.yview_moveto(0)

    def _scroll_inspector_focus(self, event: Any) -> None:
        # Keyboard Tab into the scrollable contents keeps the focused control visible.
        widget = event.widget
        viewport = self.inspector_canvas.winfo_height()
        content_height = max(1, self.inspector_content.winfo_height())
        if content_height <= viewport:
            return
        top = widget.winfo_rooty() - self.inspector_content.winfo_rooty()
        current = int(self.inspector_canvas.canvasy(0))
        bottom = top + min(widget.winfo_height(), viewport)
        if top < current or bottom > current + viewport:
            self.inspector_canvas.yview_moveto(max(0, top) / content_height)

    def _toggle_filters(self) -> None:
        if self.filters_visible:
            self.panes.forget(self.sidebar)
        else:
            self.panes.insert(0, self.sidebar, weight=0)
        self.filters_visible = not self.filters_visible
        self.filters_button.configure(text="Hide filters" if self.filters_visible else "Show filters")
        self._queue_sash_layout()

    def _toggle_inspector(self) -> None:
        if self.inspector_visible:
            self.panes.forget(self.inspector)
        else:
            self.panes.add(self.inspector, weight=2)
        self.inspector_visible = not self.inspector_visible
        self.inspector_button.configure(text="Hide details" if self.inspector_visible else "Show details")
        self._queue_sash_layout()

    def _rebuild_filters(self) -> None:
        chosen = self.filter_var.get()
        self.filter_list.delete(0,"end")
        for i, (name, key) in enumerate(FILTERS):
            count = self.cached_counts.get(key or "")
            self.filter_list.insert("end", f"{name}  ({count})" if count is not None else name)
            if (key or "") == chosen:
                self.filter_list.selection_set(i)
                self.filter_list.activate(i)

    def _filter_selected(self, _event: Any = None) -> None:
        sel = self.filter_list.curselection()
        if sel:
            value = FILTERS[sel[0]][1] or ""
            if value != self.filter_var.get():
                self.filter_var.set(value)
                self._refresh()

    def _clear(self) -> None:
        self.search_var.set("")
        self._do_search()
        self.search_entry.focus_set()

    def _debounce_search(self, *_: Any) -> None:
        if self.search_after is not None:
            self.root.after_cancel(self.search_after)
        self.search_after = self.root.after(260, self._do_search)

    def _do_search(self, _event: Any = None) -> str:
        if self.search_after is not None:
            self.root.after_cancel(self.search_after)
            self.search_after = None
        self._refresh()
        return "break"

    def _refresh(self) -> None:
        if self.closing:
            return
        query_text, fmt = self.search_var.get().strip(), self.filter_var.get() or None
        self.search_generation += 1
        generation = self.search_generation
        reconcile = not self.initialized
        self.status_var.set("Searching…" if query_text else "Reading local index…")
        def read() -> tuple[list[dict], dict[str, int] | None, int, str, bool]:
            from .library import Library
            with Library(self.workspace, reconcile=reconcile) as library:
                if query_text:
                    if hasattr(library, "search_with_status"):
                        response = library.search_with_status(query_text, fmt=fmt, limit=200)
                        hits = response["results"]
                        return hits, None, len(hits), query_text, response["complete"]
                    hits = library.search(query_text, fmt=fmt, limit=200)
                    return hits, None, len(hits), query_text, False
                docs = library.list_documents()
                counts: dict[str, int] = {"": len(docs)}
                for row in docs:
                    k = str(row.get("format", "")).lower().lstrip(".")
                    counts[k] = counts.get(k, 0)+1
                subset = [r for r in docs if not fmt or str(r.get("format","" )).lower().lstrip(".") == fmt]
                return subset[:1000], counts, len(subset), "", True
        self.query_worker.submit("query", generation, read)

    def _render_rows(self, payload: tuple[list[dict],dict[str,int]|None,int,str,bool]) -> None:
        docs, counts, total, query_text, complete = payload
        self.initialized = True
        if counts is not None:
            self.cached_counts = counts
            self.total_var.set(f"{counts.get('', 0):,} document records")
            self._rebuild_filters()
        previous = self.selected
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        new_sel = None
        for idx, row in enumerate(docs):
            iid = f"r{idx}"
            self.rows[iid] = row
            loc = format_locator(row.get("locator")) or one_line(row.get("label"), 100)
            if not loc:
                loc = f"{row.get('section_count', 0)} sections"
            passage = row.get("snippet",row.get("text",""))
            self.tree.insert("", "end", iid=iid, values=(one_line(row.get("name") or "Unnamed",240), format_name(row.get("format")),
                loc, one_line(passage, 500), status_name(row.get("status"), bool(row.get("stale")))))
            if previous and row.get("id") == previous.get("id") and row.get("locator") == previous.get("locator"):
                new_sel = iid
        if query_text:
            heading, detail = search_summary(total, complete)
            self.result_var.set(heading)
            self.status_var.set(detail)
        else:
            self.result_var.set(f"Library — {total:,} documents")
            self.status_var.set("Choose files or folders to build your library." if not total and not self.cached_counts.get("") else f"Showing {len(docs):,} of {total:,} records" if len(docs) < total else f"{total:,} records")
        if docs:
            sel = new_sel or "r0"
            self.tree.selection_set(sel)
            self.tree.focus(sel)
            self.tree.see(sel)
            self._selection_changed()
        else:
            self._reset_details("No results" if query_text else "No documents")

    def _set_preview(self, value: Any) -> None:
        text = readable_text(value)
        self.preview.configure(state="normal")
        self.preview.delete("1.0", "end")
        self.preview.insert("1.0", text)
        for start, end in highlight_spans(text, self.search_var.get()):
            self.preview.tag_add("match", f"1.0 + {start} chars", f"1.0 + {end} chars")
        self.preview.configure(state="disabled")
        self.preview.yview_moveto(0.0)

    def _close_geometry_dialog(self) -> None:
        if self.geometry_dialog is not None:
            self.geometry_dialog.destroy()
            self.geometry_dialog = None

    def _reset_details(self, title: str = "No selection") -> None:
        self._close_geometry_dialog()
        self._close_page_preview()
        self.detail_generation += 1
        self.selected = None
        self.current_doc = None
        self.preview_sections = []
        self.title_var.set(title)
        self.location_var.set("Choose a result to inspect its source.")
        self.path_var.set("")
        self.detail_var.set("")
        self.section_box.configure(values=(),state="disabled")
        self.section_var.set("")
        self.extracted_label.configure(text="Extracted text (not original layout)")
        self._set_preview("")
        self._update_action_states()

    def _selection_changed(self, _event: Any = None) -> None:
        selection = self.tree.selection()
        row = self.rows.get(selection[0]) if selection else None
        if row is None:
            if self.selected is not None:
                self._reset_details()
            return
        if self.selected is row:
            return
        self._close_geometry_dialog()
        self._close_page_preview()
        self.selected = row
        self.include_path_var.set(False)
        self.include_geometry_var.set(False)
        self.current_doc = None
        self.preview_sections = []
        self.section_box.configure(values=(),state="disabled")
        self.section_var.set("")
        self.title_var.set(one_line(row.get("name"),120))
        self.path_var.set(readable_text(row.get("path"), 4096))
        self.location_var.set(format_locator(row.get("locator")) or one_line(row.get("label"),150) or "Reading sections…")
        self.detail_var.set(status_name(row.get("status"),bool(row.get("stale"))))
        self.extracted_label.configure(text="Extracted text (not original layout)")
        self._set_preview(row.get("text") or "Reading indexed content…")
        self._update_action_states()
        self.detail_generation += 1
        generation = self.detail_generation
        doc_id = row.get("id")
        def read() -> Any:
            from .library import Library
            with Library(self.workspace, reconcile=False) as library:
                return library.get_document(doc_id)
        self.detail_worker.submit("detail",generation,read)

    def _render_details(self, doc: Mapping[str, Any]) -> None:
        if not isinstance(doc, Mapping) or self.selected is None:
            self.detail_var.set("This record is no longer available.")
            return
        self.current_doc = doc
        source = doc.get("source") if isinstance(doc.get("source"), Mapping) else {}
        self.title_var.set(one_line(source.get("name") or self.selected.get("name"),120))
        self.path_var.set(readable_text(source.get("path") or self.selected.get("path"),4096))
        state = status_name(doc.get("status"),bool(doc.get("stale")))
        reason = one_line(doc.get("stale_reason"),140)
        warnings = doc.get("warnings") if isinstance(doc.get("warnings"), list) else []
        sections, active, total = choose_preview(doc.get("sections"),self.selected)
        self.preview_sections = sections
        detail = f"{format_name(doc.get('format'))} · {state} · {total:,} sections"
        if total>len(sections):
            detail += f" ({len(sections):,} shown; search all)"
        if reason:
            detail += f"\n{reason}"
        if warnings:
            detail += "\n" + one_line("; ".join(str(w) for w in warnings[:3]),140)
        empty, completed = ocr_page_counts(doc)
        if empty:
            detail += f"\nOCR: {len(completed)} of {len(empty)} pages with no native text checked."
            if completed == empty and doc.get("status") == "needs_ocr":
                detail += " No text recognized; OCR was attempted."
        maps = doc.get("metadata", {}).get(MAP_KEY, [])
        if maps and not doc.get("stale"):
            detail += f"\n{len(maps)} PDF text page map(s) saved."
        self.detail_var.set(detail)
        if doc.get("stale"):
            self.preview_sections = []
            self.section_box.configure(values=(), state="disabled")
            self.section_var.set("")
            self.location_var.set("Rescan required")
            self._set_preview("The indexed source has changed or is missing. Rescan the source before reading or exporting current content.")
            self._update_action_states()
            return
        self.section_box.configure(values=tuple(section_title(s) for s in sections), state="readonly" if sections else "disabled")
        if active is not None:
            self.section_box.current(active)
            self._display_section()
        else:
            self.section_var.set("")
            self.location_var.set("No extracted sections")
            self._set_preview("No searchable text. Check the extraction status above; scanned PDFs require OCR.")
        self._update_action_states()

    def _display_section(self, _event: Any = None) -> None:
        i = self.section_box.current()
        if not 0 <= i < len(self.preview_sections):
            return
        section = self.preview_sections[i]
        self._close_page_preview()
        self.location_var.set(format_locator(section.get("locator")) or section_title(section))
        supplemental = section.get("locator", {}).get("source") == SUPPLEMENTAL_SOURCE
        self.extracted_label.configure(text=("Supplemental whole-page OCR (may repeat native text)" if supplemental else
            "OCR-generated text (may contain errors)" if ocr_text_section(section, self.current_doc) else "Extracted text (not original layout)"))
        self._set_preview(section.get("text") or "No extracted text in this section.")
        self._update_page_button()

    def _selected_page(self) -> int | None:
        i = self.section_box.current()
        locator = self.preview_sections[i].get("locator", {}) if 0 <= i < len(self.preview_sections) else None
        if 0 <= i < len(self.preview_sections) and locator is None:
            return None
        return preview_page(self.current_doc, locator)

    def _update_page_button(self) -> None:
        page = self._selected_page()
        self.page_button.configure(text=f"View PDF page {page}" if page is not None else "View original PDF page",
                                   state="normal" if page is not None and not self.ocr_busy and not self.geometry_busy and not self.closing else "disabled")
        self.supplemental_button.configure(text=f"OCR page {page} (supplemental)..." if page is not None else "OCR selected page...",
            state="normal" if eligible_supplemental_page(self.current_doc, page) and not self.scan_busy and not self.action_busy and not self.closing else "disabled")
        self.geometry_button.configure(text=f"Map PDF page {page} text..." if page is not None else "Map PDF page text...",
            state="normal" if os.name == "nt" and geometry_page_available(self.current_doc, page) and not self.scan_busy and not self.action_busy and not self.closing else "disabled")

    def _close_page_preview(self) -> None:
        if self.visual_dialog is not None:
            self.visual_dialog.close()
            self.visual_dialog = None

    def _open_page_preview(self, show_regions: bool = False) -> None:
        page = self._selected_page()
        if page is None or self.current_doc is None or self.ocr_busy or self.geometry_busy or self.closing:
            return
        self._close_page_preview()
        source = self.current_doc["source"]
        metadata = self.current_doc.get("metadata")
        count = metadata.get("page_count") if isinstance(metadata, Mapping) else None
        palette = PALETTES.get(self.theme_var.get(), PALETTES["Light"])
        self.visual_dialog = PagePreviewDialog(self.root, self.workspace, Path(source["path"]), source["sha256"], page,
            count if type(count) is int and count > 0 else None, lambda: setattr(self, "visual_dialog", None),
            palette["field"], str(source.get("name", "PDF")),
            mapped_pages=metadata.get(MAP_KEY) if isinstance(metadata, Mapping) else None,
            search_query=self.search_var.get(), foreground=palette["text"], show_regions=show_regions, font=self.body_font)

    def _document_path(self) -> str:
        if self.current_doc:
            source = self.current_doc.get("source")
            if isinstance(source, Mapping) and source.get("path"):
                return str(source["path"])
        return str(self.selected.get("path") or "") if self.selected else ""

    def _update_action_states(self) -> None:
        self._update_page_button()
        pages = eligible_ocr_pages(self.current_doc)
        self.ocr_button.configure(text=f"OCR missing text ({len(pages)})..." if pages else "OCR missing PDF text...",
                                  state="normal" if pages and not self.scan_busy and not self.action_busy and not self.closing else "disabled")
        chosen = self.selected is not None and self.current_doc is not None
        path = self._document_path()
        stale = bool(self.current_doc and self.current_doc.get("stale"))
        def set_state(widget: Any, yes: bool) -> None:
            widget.configure(state="normal" if yes else "disabled")
        # Validation of the path also occurs at the deliberate button action.
        set_state(self.open_button, chosen and not stale and Path(path).suffix.lower() in OPENABLE and not self.closing)
        set_state(self.folder_button, chosen and bool(path) and not stale and not self.closing)
        set_state(self.export_button, chosen and not stale and not self.action_busy and not self.closing)
        set_state(self.include_path, chosen and not stale and not self.action_busy and not self.closing)
        has_maps = bool(chosen and self.current_doc.get("metadata", {}).get(MAP_KEY))
        set_state(self.include_geometry, has_maps and not stale and not self.action_busy and not self.closing)
        if not has_maps or stale:
            self.include_geometry_var.set(False)
        set_state(self.remove_button, chosen and not self.action_busy and not self.scan_busy and not self.closing)

    def _open_source(self, folder: bool) -> None:
        # Source access is always explicit, and stale documents are not opened.
        if self.selected is None or self.current_doc is None or self.current_doc.get("stale"):
            return
        try:
            target = safe_open_target(self._document_path(),containing_folder=folder)
            _launch_target(target)
        except (OSError,ValueError) as exc:
            messagebox.showerror("Cannot open source",str(exc),parent=self.root)

    def _add_files(self) -> None:
        if self.scan_busy or self.ocr_busy or self.geometry_busy or self.closing:
            return
        from .extractors import SUPPORTED_EXTENSIONS
        pattern = " ".join("*"+ext for ext in sorted(SUPPORTED_EXTENSIONS))
        paths = filedialog.askopenfilenames(parent=self.root,title="Choose documents to index",filetypes=(("Supported files",pattern),("All files","*")))
        if paths:
            self._start_scan([Path(p) for p in paths])

    def _add_folder(self) -> None:
        if self.scan_busy or self.ocr_busy or self.geometry_busy or self.closing:
            return
        chosen = filedialog.askdirectory(parent=self.root,title="Choose a folder to index recursively",mustexist=True)
        if chosen:
            self._start_scan([Path(chosen)])

    def _start_scan(self, paths: list[Path]) -> None:
        if self.ocr_busy or self.geometry_busy or self.scan_busy or self.closing:
            return
        self.scan_busy = True
        self.scan_cancel.clear()
        self.scan_generation += 1
        token = self.scan_generation
        self.add_files_button.configure(state="disabled")
        self.add_folder_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.progress.configure(mode="indeterminate")
        self.progress.start(65)
        self.scan_var.set("Scanning selected sources; originals are read-only…")
        self._update_action_states()
        last_progress = 0.0
        def progress(values: dict) -> None:
            nonlocal last_progress
            now = time.monotonic()
            if now-last_progress>=0.10 or values.get("cancelled") or values.get("event") in ("done","complete","error"):
                last_progress=now
                self.output.put(("scan_progress",token,dict(values),None))
        def work() -> None:
            try:
                from .library import Library
                with Library(self.workspace) as library:
                    result=library.scan(paths,progress=progress,cancel=self.scan_cancel.is_set)
                self.output.put(("scan_done",token,result,None))
            except Exception as exc:
                self.output.put(("scan_done",token,None,str(exc)))
        threading.Thread(target=work,name="Indexary scan",daemon=True).start()

    def _cancel_scan(self) -> None:
        if getattr(self, "geometry_busy", False):
            self.geometry_cancel.set()
            self.cancel_button.configure(state="disabled")
            self.scan_var.set("Cancelling page map; waiting for local work to stop.")
            return
        if self.ocr_busy:
            self.ocr_cancel.set()
            self.cancel_button.configure(state="disabled")
            self.scan_var.set("Cancelling OCR; waiting for local work to stop.")
            return
        if self.scan_busy:
            self.scan_cancel.set()
            self.cancel_button.configure(state="disabled")
            self.scan_var.set("Stopping after current file…")

    def _choose_supplemental_ocr(self) -> None:
        page = self._selected_page()
        if eligible_supplemental_page(self.current_doc, page):
            self._choose_ocr(supplemental_page=page)

    def _choose_ocr(self, *, supplemental_page: int | None = None) -> None:
        pages = ((supplemental_page,) if eligible_supplemental_page(self.current_doc, supplemental_page) else ()) if supplemental_page is not None else eligible_ocr_pages(self.current_doc)
        if not pages or self.selected is None or self.scan_busy or self.action_busy or self.closing:
            return
        doc_id = self.selected["id"]
        try:
            from .library import ocr_revision
            approved_revision = ocr_revision(self.current_doc)
        except (ImportError, ValueError, TypeError):
            self.scan_var.set("OCR revision validation is unavailable in this build.")
            return
        scope = {"supplemental_page": supplemental_page} if supplemental_page is not None else {}
        config = choose_ocr_provider(self.root, str(self.selected.get("name", "PDF")), len(pages), **scope)
        # Pending refreshes can run during the nested modal. Do not apply a previous
        # record's confirmation to a newly selected document or revision.
        if config is None or self.selected is None or self.selected.get("id") != doc_id or self.current_doc is None or self.closing:
            return
        if (ocr_revision(self.current_doc) != approved_revision
                or (supplemental_page is not None and self._selected_page() != supplemental_page)):
            self.scan_var.set("PDF record changed during OCR setup. Choose OCR again to confirm the current record.")
            return
        self._start_ocr(config, expected_revision=approved_revision, **scope)

    def _start_ocr(self, config: tuple[Path, Path, str], *, expected_revision: str, supplemental_page: int | None = None) -> None:
        pages = ((supplemental_page,) if eligible_supplemental_page(self.current_doc, supplemental_page) else ()) if supplemental_page is not None else eligible_ocr_pages(self.current_doc)
        if not pages or self.selected is None or self.scan_busy or self.action_busy or self.closing:
            return
        from .library import ocr_revision
        if ocr_revision(self.current_doc) != expected_revision:
            self.scan_var.set("PDF record changed during OCR setup. Choose OCR again to confirm the current record.")
            return
        doc_id = self.selected["id"]
        self._close_page_preview()
        self.ocr_pending_pages = pages
        self.ocr_supplemental_page = supplemental_page
        self.ocr_cancel.clear()
        self.ocr_busy = self.action_busy = True
        self.action_generation += 1
        token = self.action_generation
        self.add_files_button.configure(state="disabled")
        self.add_folder_button.configure(state="disabled")
        self.cancel_button.configure(text="Cancel OCR", state="normal")
        self.progress.configure(mode="indeterminate")
        self.progress.start(65)
        self.scan_var.set(f"Recognizing page {supplemental_page} locally as supplemental OCR. Original unchanged."
                          if supplemental_page is not None else
                          f"Recognizing up to {min(len(pages), OCR_PASS_PAGES)} of {len(pages)} PDF pages with no native extracted text locally. Original unchanged.")
        self._update_action_states()
        def work() -> None:
            try:
                from .library import Library
                from .ocr import TesseractOCR
                provider = TesseractOCR(*config)
                with Library(self.workspace, reconcile=False) as library:
                    # Atomic approval boundary: the library checks this exact token
                    # from its own initial canonical row before provider/rendering.
                    result = library.enrich_pdf_ocr(doc_id, provider, cancel=self.ocr_cancel.is_set,
                                                    expected_revision=expected_revision,
                                                    **({"supplemental_page": supplemental_page} if supplemental_page is not None else {}))
                self.output.put(("ocr_done", token, result, None))
            except Exception as exc:
                # Display only the locally validated provider/library message, never
                # document text or raw provider stderr in logs.
                self.output.put(("ocr_done", token, None, one_line(str(exc), 280) or "OCR did not complete."))
        threading.Thread(target=work, name="Indexary OCR", daemon=True).start()

    def _finish_ocr(self, data: Mapping[str, Any] | None, error: str | None) -> None:
        self.ocr_busy = self.action_busy = False
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        self.cancel_button.configure(text="Cancel scan", state="disabled")
        self.add_files_button.configure(state="normal")
        self.add_folder_button.configure(state="normal")
        if error:
            self.scan_var.set(("OCR stopped: " if self.ocr_cancel.is_set() else "OCR not completed: ") + one_line(error, 280))
        elif data is not None:
            page = getattr(self, "ocr_supplemental_page", None)
            self.scan_var.set(supplemental_pass_summary(page, data) if page is not None else ocr_pass_summary(self.ocr_pending_pages, data))
        else:
            self.scan_var.set("OCR returned no record. Refresh the local library.")
        self.ocr_pending_pages = ()
        self.ocr_supplemental_page = None
        # Refresh FTS rows and inspector; preserve current filter/query when possible.
        if not self.closing:
            # Keep the row identity for reselection, but disable actions against
            # obsolete inspector content until the refreshed record is loaded.
            self.current_doc = None
            self.detail_generation += 1
            self._refresh()
        self._update_action_states()

    def _start_geometry(self) -> None:
        page = self._selected_page()
        if (self.selected is None or not geometry_page_available(self.current_doc, page)
                or self.scan_busy or self.action_busy or self.closing or os.name != "nt"):
            return
        from .library import ocr_revision
        doc_id = self.selected["id"]
        revision = ocr_revision(self.current_doc)
        self.geometry_target = (doc_id, page, revision)
        self.geometry_cancel.clear()
        self.geometry_busy = self.action_busy = True
        self._close_page_preview()
        self.add_files_button.configure(state="disabled")
        self.add_folder_button.configure(state="disabled")
        self.cancel_button.configure(text="Cancel page map", state="normal")
        self.progress.configure(mode="indeterminate")
        self.progress.start(65)
        self.scan_var.set(f"Mapping native text rectangles on PDF page {page} locally.")
        self.action_generation += 1
        token = self.action_generation
        self._update_action_states()
        def work():
            try:
                from .library import Library
                with Library(self.workspace, reconcile=False) as library:
                    record = library.map_pdf_geometry(doc_id, page, expected_revision=revision,
                                                      cancel=self.geometry_cancel.is_set)
                self.output.put(("geometry_done", token, record, None))
            except Exception as exc:
                self.output.put(("geometry_done", token, None, one_line(str(exc), 280) or "Page map did not complete."))
        threading.Thread(target=work, name="Indexary page map", daemon=True).start()

    def _finish_geometry(self, record, error) -> None:
        target = self.geometry_target
        self.geometry_target = None
        self.geometry_busy = self.action_busy = False
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        self.cancel_button.configure(text="Cancel scan", state="disabled")
        self.add_files_button.configure(state="normal")
        self.add_folder_button.configure(state="normal")
        if error or record is None:
            self.scan_var.set(("Page map stopped: " if self.geometry_cancel.is_set() else "Page map not completed: ")
                              + one_line(error or "No current record", 280))
            if not self.closing:
                self.current_doc = None
                self.detail_generation += 1
                self._refresh()
        elif target is not None:
            doc_id, page, revision = target
            self.scan_var.set(f"PDF page {page} text map saved. Native text and search unchanged.")
            # No modal for a stale selection if another row was chosen.
            from .library import ocr_revision
            if (not self.closing and self.selected is not None and self.selected.get("id") == doc_id
                    and self._selected_page() == page and record.get("id") == doc_id and not record.get("stale")
                    and self.current_doc is not None
                    and ocr_revision(self.current_doc) in (revision, ocr_revision(record))):
                result = next((item for item in record["metadata"].get(MAP_KEY, []) if item["page"] == page), None)
                self.detail_generation += 1
                self._render_details(record)
                # Preserve the deliberate section/page choice across refresh.
                active = next((i for i, section in enumerate(self.preview_sections)
                               if section.get("locator", {}).get("page") == page), None)
                if active is not None:
                    self.section_box.current(active)
                    self._display_section()
                if result is not None:
                    from .geometry_dialog import show_page_geometry
                    palette = PALETTES.get(self.theme_var.get(), PALETTES["Light"])
                    def open_mapped():
                        # The map operation was bound to the exact selected
                        # document/page. Never transfer it to another selection.
                        if (not self.closing and self.selected is not None and self.selected.get("id")==doc_id
                                and self._selected_page()==page and self.current_doc is not None
                                and not self.current_doc.get("stale")
                                and ocr_revision(self.current_doc)==ocr_revision(record)):
                            self._open_page_preview(show_regions=True)
                    dialog = show_page_geometry(self.root, result, palette, self.body_font,on_preview=open_mapped)
                    self.geometry_dialog = dialog
                    def closed(event):
                        if event.widget is dialog and self.geometry_dialog is dialog:
                            self.geometry_dialog = None
                    dialog.bind("<Destroy>", closed, add="+")
            elif not self.closing:
                self._refresh()
        self._update_action_states()

    def _run_action(self, kind: str, fn: Callable[[], Any]) -> None:
        if self.action_busy or self.closing:
            return
        self.action_busy = True
        self.action_generation+=1
        token=self.action_generation
        self._update_action_states()
        def work() -> None:
            try:
                from .library import Library
                with Library(self.workspace, reconcile=False) as library:
                    result=fn(library)
                self.output.put((kind,token,result,None))
            except Exception as exc:
                self.output.put((kind,token,None,str(exc)))
        threading.Thread(target=work,name="Indexary action",daemon=True).start()

    def _export(self) -> None:
        if self.selected is None or self.current_doc is None or self.current_doc.get("stale") or self.action_busy or self.closing:
            return
        doc_id=self.selected["id"]
        source=Path(self._document_path())
        suggestion=(source.stem or "document")+".indexary.json"
        target=filedialog.asksaveasfilename(parent=self.root,title="Export a JSON copy",initialdir=str(source.parent),initialfile=suggestion,defaultextension=".json",filetypes=(("JSON files","*.json"),))
        if target:
            include=self.include_path_var.get()
            geometry=self.include_geometry_var.get()
            self.status_var.set("Exporting selected record…")
            self._run_action("export_done",lambda lib:lib.export_json(doc_id,Path(target),include_path=include,
                **({"include_geometry": True} if geometry else {})))

    def _remove(self) -> None:
        if self.selected is None or self.current_doc is None or self.action_busy or self.scan_busy or self.closing:
            return
        doc_id=self.selected["id"]
        if not messagebox.askyesno("Remove indexed record",f"Remove {one_line(self.selected.get('name'),150)} from the local index?\n\nThe original file is not deleted.",parent=self.root):
            return
        self._run_action("remove_done",lambda lib:lib.remove_document(doc_id))

    def _poll(self) -> None:
        for _ in range(100):
            try:
                kind, token, data, error=self.output.get_nowait()
            except queue.Empty:
                break
            if kind=="query" and token==self.search_generation and not self.closing:
                if error:
                    self.status_var.set("Index error: "+one_line(error,300))
                    self.tree.delete(*self.tree.get_children())
                    self.rows.clear()
                    self._reset_details("Index unavailable")
                else:
                    self._render_rows(data)
            elif kind=="detail" and token==self.detail_generation and not self.closing:
                if error:
                    self.detail_var.set("Cannot read record: "+one_line(error,250))
                else:
                    self._render_details(data)
            elif kind=="scan_progress" and token==self.scan_generation and self.scan_busy:
                total=data.get("total")
                if isinstance(total,int) and total>0:
                    if str(self.progress.cget("mode"))!="determinate":
                        self.progress.stop()
                        self.progress.configure(mode="determinate")
                    done=data.get("scanned")
                    if not isinstance(done,int):
                        done=sum(v for k in ("indexed","skipped","errors","missing") if isinstance(v:=data.get(k,0),int))
                    self.progress.configure(maximum=total,value=min(total,max(0,done)))
                if not self.scan_cancel.is_set():
                    self.scan_var.set(scan_summary(data)+"  |  "+one_line(data.get("path"),170))
            elif kind=="scan_done" and token==self.scan_generation:
                self.scan_busy=False
                self.progress.stop()
                self.progress.configure(mode="determinate",value=0)
                self.cancel_button.configure(state="disabled")
                self.add_files_button.configure(state="normal")
                self.add_folder_button.configure(state="normal")
                self.scan_var.set("Scan stopped: "+one_line(error,300) if error else scan_summary(data))
                if not self.closing:
                    self._refresh()
                self._update_action_states()
            elif kind=="ocr_done" and token==self.action_generation and self.ocr_busy:
                self._finish_ocr(data,error)
            elif kind=="geometry_done" and token==self.action_generation and self.geometry_busy:
                self._finish_geometry(data,error)
            elif kind in ("export_done","remove_done") and token==self.action_generation:
                self.action_busy=False
                self._update_action_states()
                if error and not self.closing:
                    messagebox.showerror("Indexary",error,parent=self.root)
                    self.status_var.set("Operation did not complete.")
                elif kind=="export_done":
                    self.status_var.set("Exported JSON: "+one_line(data,300))
                elif not self.closing:
                    self._reset_details()
                    self._refresh()
        if self.closing and not self.scan_busy and not self.action_busy:
            self.query_worker.close()
            self.detail_worker.close()
            self.root.destroy()
        else:
            self.root.after(70,self._poll)

    def _on_close(self) -> None:
        if self.closing:
            return
        if self.scan_busy and not messagebox.askyesno("Stop scan and close?","Cancel the active scan and close when the current file finishes? Already indexed records stay saved.",parent=self.root):
            return
        if self.ocr_busy and not messagebox.askyesno("Stop OCR and close?", "Cancel the local OCR pass and close when it stops?", parent=self.root):
            return
        if self.geometry_busy and not messagebox.askyesno("Stop page map and close?", "Cancel the local page map and close when it stops?", parent=self.root):
            return
        self.closing=True
        self._close_geometry_dialog()
        self._close_page_preview()
        if self.scan_busy or self.ocr_busy or self.geometry_busy:
            self._cancel_scan()
        if not self.scan_busy and not self.action_busy:
            self.query_worker.close()
            self.detail_worker.close()
            self.root.destroy()
            return
        self.status_var.set("Finishing active work before closing…")
        self._update_action_states()


def main(workspace: Path | str | None = None) -> int:
    from .library import default_workspace
    target=Path(workspace) if workspace is not None else default_workspace()
    try:
        root=tk.Tk()
    except tk.TclError as exc:
        print(f"Indexary requires a graphical desktop to open its window: {exc}",file=sys.stderr)
        return 1
    IndexaryWindow(root,target)
    root.mainloop()
    return 0


if __name__=="__main__":
    parser=argparse.ArgumentParser(description="Indexary offline document library")
    parser.add_argument("--library",type=Path,help="App-owned index workspace (no automatic scanning)")
    sys.exit(main(parser.parse_args().library))
