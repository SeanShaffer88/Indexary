"""On-demand local PDF page window; retains the searchable text inspector."""
from __future__ import annotations

from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import ttk
from typing import Callable

from .visual_preview import render_pdf_page, PreviewError
from .pdf_geometry import GeometryError
from .page_overlay import snapshot_maps, project_regions, filter_regions, hit_test, MAX_FIND


class PagePreviewDialog:
    def __init__(self, parent: tk.Tk, workspace: Path, path: Path, digest: str,
                 page: int, count: int | None, on_close: Callable[[], None],
                 background: str, name: str, *, mapped_pages=None, search_query: str = '', foreground: str = '#202020', show_regions: bool = False, font=None):
        self.workspace, self.path, self.digest = workspace, path, digest
        self.page, self.count, self.on_close = page, count, on_close
        self.maps = snapshot_maps(mapped_pages,digest)
        self.search_query = search_query[:MAX_FIND]
        self.regions = ()
        self.filtered_regions = ()
        self.selected_region = None
        self.plain_only = False
        self.max_edge = 1000
        self.active = False
        self.worker_thread: threading.Thread | None = None
        self.closed = False
        self.generation = 0
        self.cancel = threading.Event()
        self.pending: tuple[int, int, int, bool] | None = None
        self.results: queue.Queue = queue.Queue()
        self.image: tk.PhotoImage | None = None
        self.window = tk.Toplevel(parent)
        self.window.title(f"PDF page preview - {name[:100]}")
        self.window.geometry("760x620")
        self.window.minsize(460, 340)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _: self.close())
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(3, weight=1)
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
        map_tools = ttk.Frame(self.window, padding=(10,0,10,7))
        map_tools.grid(row=2,column=0,sticky="ew")
        self.overlay_var = tk.BooleanVar(value=show_regions)
        self.overlay_status = tk.StringVar(value="No saved native map.")
        self.overlay_toggle = ttk.Checkbutton(map_tools,text="Show mapped regions",variable=self.overlay_var,command=self.toggle_regions)
        self.overlay_toggle.grid(row=0,column=0,sticky="w")
        self.mode_button = ttk.Button(map_tools,text="Original image only",command=self.switch_preview_mode)
        self.mode_button.grid(row=0,column=1,sticky="e")
        self.overlay_note = ttk.Label(map_tools,textvariable=self.overlay_status,wraplength=650)
        self.overlay_note.grid(row=1,column=0,columnspan=2,sticky="ew")
        map_tools.columnconfigure(0,weight=1)
        display = ttk.Frame(self.window, padding=(10, 0))
        display.grid(row=3, column=0, sticky="nsew")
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
        self.context = ttk.Frame(display,padding=(8,0,0,0))
        self.context.columnconfigure(0,weight=1)
        self.context.rowconfigure(4,weight=1)
        self.context.rowconfigure(6,weight=1)
        self.context.grid(row=0,column=2,rowspan=2,sticky="nsew")
        ttk.Label(self.context,text="Find literal native rectangle text",wraplength=210).grid(row=0,column=0,columnspan=2,sticky="w")
        self.find_var = tk.StringVar(value=self.search_query)
        font_option={"font":font} if font is not None else {}
        self.find_entry = ttk.Entry(self.context,textvariable=self.find_var,width=25,**font_option)
        self.find_entry.grid(row=1,column=0,columnspan=2,sticky="ew")
        self.find_entry.bind("<Return>",lambda _:self.apply_region_filter())
        find_buttons=ttk.Frame(self.context)
        find_buttons.grid(row=2,column=0,columnspan=2,sticky="ew")
        ttk.Button(find_buttons,text="Find",command=self.apply_region_filter).pack(side="left")
        ttk.Button(find_buttons,text="Clear",command=self.clear_region_filter).pack(side="left",padx=5)
        self.region_count = tk.StringVar()
        ttk.Label(self.context,textvariable=self.region_count,wraplength=210).grid(row=3,column=0,columnspan=2,sticky="w")
        self.region_list = tk.Listbox(self.context,width=27,height=5,exportselection=False,
                                      background=background,foreground=foreground,takefocus=True,**font_option)
        self.region_list.grid(row=4,column=0,sticky="nsew")
        list_scroll=ttk.Scrollbar(self.context,orient="vertical",command=self.region_list.yview)
        list_scroll.grid(row=4,column=1,sticky="ns")
        self.region_list.configure(yscrollcommand=list_scroll.set)
        self.region_list.bind("<<ListboxSelect>>",self.region_selected)
        self.region_list.bind("<Return>",self.region_selected)
        ttk.Label(self.context,text="Native rectangle text (may include cropped text)",wraplength=210).grid(row=5,column=0,columnspan=2,sticky="w")
        self.region_text = tk.Text(self.context,width=27,height=5,wrap="word",takefocus=True,padx=5,pady=5,
                                   background=background,foreground=foreground,**font_option)
        self.region_text.grid(row=6,column=0,sticky="nsew")
        text_scroll=ttk.Scrollbar(self.context,orient="vertical",command=self.region_text.yview)
        text_scroll.grid(row=6,column=1,sticky="ns")
        self.region_text.configure(state="disabled",yscrollcommand=text_scroll.set)
        # A read-only text box must not swallow Tab. Keep normal traversal
        # for keyboard readers who want to return to the region controls.
        self.region_text.bind("<Tab>",lambda _:self._leave_text(self.region_text,False))
        self.region_text.bind("<Shift-Tab>",lambda _:self._leave_text(self.region_text,True))
        self.region_text.bind("<ISO_Left_Tab>",lambda _:self._leave_text(self.region_text,True))
        self.context.grid_remove()
        self.canvas.bind("<Button-1>",self.region_clicked)
        message = ttk.Label(self.window, textvariable=self.status, padding=(10, 8), wraplength=430)
        message.grid(row=4, column=0, sticky="ew")
        def resize(event):
            if event.widget is self.window:
                message.configure(wraplength=max(200,event.width-24))
                self.overlay_note.configure(wraplength=max(200,event.width-24))
        self.window.bind("<Configure>",resize)
        self.window.after(60, self.poll)
        self.request()

    def go(self, delta: int) -> None:
        page = self.page + delta
        if page < 1 or (self.count is not None and page > self.count):
            return
        self.page = page
        self.plain_only = False
        self.request()

    def zoom(self, edge: int) -> None:
        self.max_edge = edge
        self.request()

    def switch_preview_mode(self) -> None:
        saved=self.maps.get(self.page)
        if self.closed or not saved or saved["status"]!="ok":
            return
        self.plain_only=not self.plain_only
        if not self.plain_only:
            self.overlay_var.set(True)
        self.request()

    def request(self) -> None:
        if self.closed:
            return
        self.generation += 1
        self.cancel.set()
        self.pending = (self.generation, self.page, self.max_edge,self.plain_only)
        saved=self.maps.get(self.page)
        has_map=bool(saved and saved["status"]=="ok")
        self.mode_button.configure(text="Try mapped preview" if self.plain_only else "Original image only",
                                   state="normal" if has_map else "disabled")
        self.image = None
        self._clear_regions("Waiting for page rendering.")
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
        generation, page, edge, plain_only = self.pending
        self.pending = None
        self.cancel = threading.Event()
        cancel = self.cancel
        self.active = True
        saved=self.maps.get(page)
        has_map=bool(saved and saved["status"]=="ok")
        mapped=has_map and not plain_only
        options={"include_mapping":True} if mapped else ({"strict_local":True} if has_map and plain_only else {})
        def worker() -> None:
            try:
                value = render_pdf_page(self.path, self.digest, page, workspace=self.workspace,
                                        cancel=cancel.is_set, max_edge=edge, **options)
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
        self._clear_regions("No verified page image.")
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
                    saved=self.maps.get(self.page)
                    self._clear_regions("Mapped preview unavailable. Original image only retries with the same local file checks."
                                        if saved and saved["status"]=="ok" and not self.plain_only else "No verified page image.")
                    self.status.set(error)
                else:
                    try:
                        mapping=None
                        if isinstance(value,tuple):
                            value,mapping=value
                        self.image = tk.PhotoImage(master=self.window, data=value, format="png")
                        self.canvas.create_image(0, 0, image=self.image, anchor="nw")
                        self.canvas.configure(scrollregion=(0, 0, self.image.width(), self.image.height()))
                        self.canvas.xview_moveto(0)
                        self.canvas.yview_moveto(0)
                        self.status.set("Static PDF page (annotations/forms excluded). Scroll to inspect; searchable text remains in the main window.")
                        self._load_regions(mapping)
                    except tk.TclError:
                        self._clear_regions("No verified page image.")
                        self.status.set("Could not display the rendered page image.")
            self._start_pending()
        self.window.after(60, self.poll)

    def _clear_regions(self, note: str) -> None:
        self.regions = ()
        self.filtered_regions = ()
        self.selected_region = None
        self.overlay_toggle.configure(state="disabled")
        self.overlay_status.set(note)
        self.context.grid_remove()
        self.canvas.delete("region_overlay")
        self.region_list.delete(0,"end")
        self._set_region_text("")
        self.window.minsize(460,340)

    def _load_regions(self, mapping) -> None:
        saved=self.maps.get(self.page)
        if self.plain_only:
            self._clear_regions("Original image only. Choose Try mapped preview to verify regions again.")
            return
        if saved is None:
            self._clear_regions("No saved native map. Map this page from the main window.")
            return
        if saved["status"]!="ok":
            self._clear_regions("Saved map is incomplete or has no native text. Ordinary preview only.")
            return
        try:
            regions=project_regions(saved,mapping,self.page,self.digest,(self.image.width(),self.image.height()))
        except GeometryError:
            self._clear_regions("Map does not match this rendered page. Ordinary preview only.")
            return
        if not regions:
            self._clear_regions("No mapped rectangles intersect the visible page crop.")
            return
        self.regions=regions
        self.overlay_toggle.configure(state="normal")
        total=len(saved["regions"])
        self.overlay_status.set(f"{len(regions)} of {total} native rectangles intersect the crop. Text may include cropped or hidden glyphs. Not OCR, reading order or table cells.")
        self.toggle_regions()

    def toggle_regions(self) -> None:
        if self.overlay_var.get() and self.regions and self.image is not None:
            self.window.minsize(680,500)
            self.context.grid()
            self.apply_region_filter()
        else:
            self.context.grid_remove()
            self.canvas.delete("region_overlay")
            self.window.minsize(460,340)

    @staticmethod
    def _leave_text(widget, backwards: bool):
        target=widget.tk_focusPrev() if backwards else widget.tk_focusNext()
        if target is not None:
            target.focus_set()
        return "break"

    def _set_region_text(self, text: str) -> None:
        self.region_text.configure(state="normal")
        self.region_text.delete("1.0","end")
        self.region_text.insert("1.0",text)
        self.region_text.configure(state="disabled")
        self.region_text.yview_moveto(0)

    def clear_region_filter(self) -> None:
        self.find_var.set("")
        self.apply_region_filter()

    def apply_region_filter(self) -> None:
        if not self.overlay_var.get() or not self.regions:
            return
        try:
            self.filtered_regions=filter_regions(self.regions,self.find_var.get())
        except ValueError as exc:
            self.filtered_regions=()
            self.region_count.set(str(exc))
        else:
            self.region_count.set(f"{len(self.filtered_regions)} of {len(self.regions)} visible rectangles")
        self.selected_region=None
        self.region_list.delete(0,"end")
        self._set_region_text("")
        for region in self.filtered_regions:
            snippet=" ".join(region.text.split())[:64]
            self.region_list.insert("end",f"{region.index+1}. {snippet}")
        self.draw_regions()

    def draw_regions(self) -> None:
        self.canvas.delete("region_overlay")
        if not self.overlay_var.get() or self.image is None:
            return
        for region in self.filtered_regions:
            selected=self.selected_region==region.index
            # Contrast independent of page colors: white underlay plus
            # colored outline; selected region is additionally thicker.
            self.canvas.create_rectangle(*region.box,outline="#ffffff",width=5 if selected else 3,tags="region_overlay")
            self.canvas.create_rectangle(*region.box,outline="#b00054" if selected else "#006d85",
                                         width=3 if selected else 1,tags="region_overlay")

    def _select_region(self, position: int, *, scroll: bool) -> None:
        if not 0<=position<len(self.filtered_regions):
            return
        region=self.filtered_regions[position]
        self.selected_region=region.index
        self.region_list.selection_clear(0,"end")
        self.region_list.selection_set(position)
        self.region_list.activate(position)
        self.region_list.see(position)
        self._set_region_text(region.text)
        self.draw_regions()
        if scroll and self.image is not None:
            a,b,c,d=region.box
            x=(a+c)/2-self.canvas.winfo_width()/2
            y=(b+d)/2-self.canvas.winfo_height()/2
            self.canvas.xview_moveto(max(0,x)/self.image.width())
            self.canvas.yview_moveto(max(0,y)/self.image.height())

    def region_selected(self,event=None) -> None:
        selection=self.region_list.curselection()
        if selection:
            self._select_region(selection[0],scroll=True)

    def region_clicked(self,event) -> None:
        if not self.overlay_var.get() or self.image is None:
            return
        region=hit_test(self.filtered_regions,self.canvas.canvasx(event.x),self.canvas.canvasy(event.y))
        if region is not None:
            self._select_region(self.filtered_regions.index(region),scroll=False)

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
