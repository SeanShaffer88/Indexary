"""On-demand local PDF page window; retains the searchable text inspector."""
from __future__ import annotations

from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import ttk
from typing import Callable

from .visual_preview import render_pdf_page, PreviewError


class PagePreviewDialog:
    def __init__(self, parent: tk.Tk, workspace: Path, path: Path, digest: str,
                 page: int, count: int | None, on_close: Callable[[], None],
                 background: str, name: str):
        self.workspace, self.path, self.digest = workspace, path, digest
        self.page, self.count, self.on_close = page, count, on_close
        self.max_edge = 1000
        self.active = False
        self.worker_thread: threading.Thread | None = None
        self.closed = False
        self.generation = 0
        self.cancel = threading.Event()
        self.pending: tuple[int, int, int] | None = None
        self.results: queue.Queue = queue.Queue()
        self.image: tk.PhotoImage | None = None
        self.window = tk.Toplevel(parent)
        self.window.title(f"PDF page preview - {name[:100]}")
        self.window.geometry("760x620")
        self.window.minsize(460, 340)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _: self.close())
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(2, weight=1)
        self.label = tk.StringVar(value="")
        self.status = tk.StringVar(value="")
        bar = ttk.Frame(self.window, padding=(10, 7))
        bar.grid(row=0, column=0, sticky="ew")
        self.prev = ttk.Button(bar, text="Previous", command=lambda: self.go(-1))
        bar.columnconfigure(2, weight=1)
        self.prev.grid(row=0, column=0, sticky="w")
        self.next = ttk.Button(bar, text="Next", command=lambda: self.go(1))
        self.next.grid(row=0, column=1, padx=(5, 8), sticky="w")
        ttk.Button(bar, text="Close", command=self.close).grid(row=0, column=3, sticky="e")
        ttk.Label(bar, textvariable=self.label).grid(row=1, column=0, columnspan=4, sticky="w", pady=(5, 0))
        tools = ttk.Frame(self.window, padding=(10, 0, 10, 7))
        tools.grid(row=1, column=0, sticky="ew")
        ttk.Button(tools, text="Normal size", command=lambda: self.zoom(1000)).pack(side="left")
        ttk.Button(tools, text="Larger page", command=lambda: self.zoom(2200)).pack(side="left", padx=5)
        self.stop = ttk.Button(tools, text="Cancel", command=self.stop_render)
        self.stop.pack(side="left")
        display = ttk.Frame(self.window, padding=(10, 0))
        display.grid(row=2, column=0, sticky="nsew")
        display.columnconfigure(0, weight=1)
        display.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(display, borderwidth=0, background=background, takefocus=True,
                                highlightthickness=1, xscrollincrement=20, yscrollincrement=20)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        ys = ttk.Scrollbar(display, orient="vertical", command=self.canvas.yview)
        xs = ttk.Scrollbar(display, orient="horizontal", command=self.canvas.xview)
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        self.canvas.configure(xscrollcommand=xs.set, yscrollcommand=ys.set)
        for key, axis, units, step in (("Up", "y", "units", -1), ("Down", "y", "units", 1),
                                      ("Left", "x", "units", -1), ("Right", "x", "units", 1),
                                      ("Prior", "y", "pages", -1), ("Next", "y", "pages", 1)):
            self.canvas.bind(f"<{key}>", lambda _, a=axis, u=units, s=step: getattr(self.canvas, a+"view_scroll")(s, u))
        self.canvas.bind("<MouseWheel>", lambda e: self.canvas.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        message = ttk.Label(self.window, textvariable=self.status, padding=(10, 8), wraplength=430)
        message.grid(row=3, column=0, sticky="ew")
        self.window.bind("<Configure>", lambda e: message.configure(wraplength=max(200, e.width-24)) if e.widget is self.window else None)
        self.window.after(60, self.poll)
        self.request()

    def go(self, delta: int) -> None:
        page = self.page + delta
        if page < 1 or (self.count is not None and page > self.count):
            return
        self.page = page
        self.request()

    def zoom(self, edge: int) -> None:
        self.max_edge = edge
        self.request()

    def request(self) -> None:
        if self.closed:
            return
        self.generation += 1
        self.cancel.set()
        self.pending = (self.generation, self.page, self.max_edge)
        self.image = None
        self.canvas.delete("all")
        self.canvas.configure(scrollregion=(0, 0, 0, 0))
        self.label.set(f"Page {self.page}" + (f" of {self.count}" if self.count is not None else ""))
        self.prev.configure(state="normal" if self.page > 1 else "disabled")
        self.next.configure(state="normal" if self.count is not None and self.page < self.count else "disabled")
        self.stop.configure(state="normal")
        self.status.set("Reading verified source and rendering page locally...")
        self._start_pending()

    def _start_pending(self) -> None:
        if self.closed or self.active or self.pending is None:
            return
        generation, page, edge = self.pending
        self.pending = None
        self.cancel = threading.Event()
        cancel = self.cancel
        self.active = True
        def worker() -> None:
            try:
                value = render_pdf_page(self.path, self.digest, page, workspace=self.workspace,
                                        cancel=cancel.is_set, max_edge=edge)
                self.results.put((generation, value, None))
            except PreviewError as exc:
                self.results.put((generation, None, str(exc)))
            except Exception:
                self.results.put((generation, None, "Could not render this page; extracted text remains available."))
        self.worker_thread = threading.Thread(target=worker, name="Indexary visual PDF preview", daemon=False)
        self.worker_thread.start()

    def stop_render(self) -> None:
        self.generation += 1
        self.pending = None
        self.cancel.set()
        self.stop.configure(state="disabled")
        self.status.set("Page rendering cancelled. Choose a size or another page to retry.")

    def poll(self) -> None:
        if self.closed:
            return
        try:
            token, value, error = self.results.get_nowait()
        except queue.Empty:
            pass
        else:
            self.active = False
            if token == self.generation:
                self.stop.configure(state="disabled")
                if error:
                    self.status.set(error)
                else:
                    try:
                        self.image = tk.PhotoImage(master=self.window, data=value, format="png")
                        self.canvas.create_image(0, 0, image=self.image, anchor="nw")
                        self.canvas.configure(scrollregion=(0, 0, self.image.width(), self.image.height()))
                        self.canvas.xview_moveto(0)
                        self.canvas.yview_moveto(0)
                        self.status.set("Static PDF page (annotations/forms excluded). Scroll to inspect; searchable text remains in the main window.")
                    except tk.TclError:
                        self.status.set("Could not display the rendered page image.")
            self._start_pending()
        self.window.after(60, self.poll)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.pending = None
        self.cancel.set()
        if self.worker_thread is not None:
            self.worker_thread.join(timeout=0.35)
        self.image = None
        self.window.destroy()
        self.on_close()
