"""Read-only native PDF text region inspection. No inferred reading order."""
import tkinter as tk
from tkinter import ttk


def show_page_geometry(parent, result, palette, font, on_preview=None):
    window = tk.Toplevel(parent)
    window.title(f"PDF page {result['page']} — native text regions")
    window.transient(parent)
    window.geometry("720x560")
    window.minsize(460, 340)
    window.columnconfigure(0, weight=1)
    window.rowconfigure(1, weight=1)
    reported = result["regions_reported"]
    summary = (f"Page {result['page']} · {len(result['regions'])} rectangles of "
               f"{reported if reported is not None else 'unavailable'} · {result['status']}")
    if result["reason"]:
        summary += " (" + result["reason"].replace("_", " ") + ")"
    note = ttk.Label(window, text=summary + "\nPDFium native canvas coordinates: left, bottom, right, top. "
                     "Text rectangles are not reading order or table cells. Overlaps may repeat text.",
                     wraplength=680, justify="left", padding=12)
    note.grid(row=0, column=0, sticky="ew")
    frame = ttk.Frame(window, padding=(12, 0, 12, 8))
    frame.grid(row=1, column=0, sticky="nsew")
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    body = tk.Text(frame, wrap="word", font=font, background=palette["field"],
                   foreground=palette["text"], padx=8, pady=8)
    body.grid(row=0, column=0, sticky="nsew")
    scroll = ttk.Scrollbar(frame, orient="vertical", command=body.yview)
    scroll.grid(row=0, column=1, sticky="ns")
    body.configure(yscrollcommand=scroll.set)
    body.insert("end", "Page bounds: " + ", ".join(f"{x:.3f}" for x in result["page_bbox"])
                + f"  Rotation: {result['rotation']}°\n\n")
    for region in result["regions"]:
        body.insert("end", f"Region {region['index'] + 1}: " + ", ".join(f"{x:.3f}" for x in region["bbox"])
                    + "\n" + region["text"] + "\n\n")
    if not result["regions"]:
        body.insert("end", "No native text rectangles returned. An image may still contain text; use explicit OCR if appropriate.")
    body.configure(state="disabled")
    def leave_text(backwards):
        target=body.tk_focusPrev() if backwards else body.tk_focusNext()
        if target is not None:
            target.focus_set()
        return "break"
    body.bind("<Tab>",lambda _:leave_text(False))
    body.bind("<Shift-Tab>",lambda _:leave_text(True))
    body.bind("<ISO_Left_Tab>",lambda _:leave_text(True))
    actions = ttk.Frame(window,padding=(12,0,12,12))
    actions.grid(row=2,column=0,sticky="ew")
    if on_preview is not None and result["status"]=="ok":
        def view_mapped():
            # Destroy first to release the modal grab. Caller rechecks the
            # current selected page before opening the verified image.
            window.destroy()
            on_preview()
        ttk.Button(actions,text="View mapped page",command=view_mapped).pack(side="left")
    ttk.Button(actions,text="Close",command=window.destroy).pack(side="right")
    window.bind("<Escape>", lambda _: window.destroy())
    window.bind("<Configure>", lambda event: note.configure(wraplength=max(400,event.width-32)) if event.widget is window else None)
    window.wait_visibility()
    window.grab_set()
    body.focus_set()
    return window
