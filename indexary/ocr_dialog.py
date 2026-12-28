"""Explicit local OCR provider configuration; never discovers/downloads tools."""
from __future__ import annotations

import os
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk

from .ocr_ui_logic import OCR_PASS_PAGES, suggested_ocr_paths, validate_ocr_selection


def choose_ocr_provider(parent: tk.Tk, document_name: str, eligible: int, *, supplemental_page: int | None = None) -> tuple[Path, Path, str] | None:
    """Prompt only on a deliberate OCR action. Nothing executes until Start OCR."""
    window = tk.Toplevel(parent)
    window.title('Recognize text from PDF pages')
    window.transient(parent)
    window.minsize(500, 360)
    window.geometry('610x490')
    window.columnconfigure(0, weight=1)
    frame = ttk.Frame(window, padding=14)
    frame.grid(row=0, column=0, sticky='nsew')
    frame.columnconfigure(0, weight=1)
    result = None
    # Literal conventional location, not a filesystem probe. Provider admits
    # and verifies the executable and model only after explicit Start OCR.
    exe_default, model_default = suggested_ocr_paths(os.name)
    exe_var = tk.StringVar(window, value=exe_default)
    model_var = tk.StringVar(window, value=model_default)
    lang_var = tk.StringVar(window, value='eng')
    error_var = tk.StringVar(window)
    scope = (f'Page {supplemental_page}: recognize the entire selected page, including any scanned image text.'
             if supplemental_page is not None else f'Up to {min(eligible,OCR_PASS_PAGES)} of {eligible} pages with no extracted native text in this pass.')
    intro = ttk.Label(frame, text=f'{document_name[:120]}\n{scope} Existing extracted text and the original PDF stay unchanged.', wraplength=560, justify='left')
    intro.grid(row=0,column=0,columnspan=2,sticky='ew',pady=(0,8))
    disclosure = ('Supplemental OCR may repeat native text already indexed on this page. It is kept separately and may contain recognition errors.'
                  if supplemental_page is not None else 'Pages with any native text are skipped. OCR text may contain recognition errors.')
    note = ttk.Label(frame, text='Confirm the suggested path or choose a trusted installed Tesseract executable and local tessdata directory. Starting OCR runs that executable locally; nothing is uploaded, downloaded or installed. ' + disclosure,wraplength=560,justify='left',style='Muted.TLabel')
    note.grid(row=1,column=0,columnspan=2,sticky='ew',pady=(0,12))
    ttk.Label(frame,text='Tesseract executable').grid(row=2,column=0,columnspan=2,sticky='w')
    exe_entry = ttk.Entry(frame,textvariable=exe_var)
    exe_entry.grid(row=3,column=0,sticky='ew',padx=(0,6),pady=(2,8))
    def browse_exe():
        selected = filedialog.askopenfilename(parent=window,title='Choose installed Tesseract executable',filetypes=(('Executable','*.exe'),))
        if selected:
            exe_var.set(selected)
    ttk.Button(frame,text='Browse...',command=browse_exe).grid(row=3,column=1,sticky='ew',pady=(2,8))
    ttk.Label(frame,text='Tessdata model folder').grid(row=4,column=0,columnspan=2,sticky='w')
    ttk.Entry(frame,textvariable=model_var).grid(row=5,column=0,sticky='ew',padx=(0,6),pady=(2,8))
    def browse_model():
        selected = filedialog.askdirectory(parent=window,title='Choose installed tessdata folder',mustexist=True)
        if selected:
            model_var.set(selected)
    ttk.Button(frame,text='Browse...',command=browse_model).grid(row=5,column=1,sticky='ew',pady=(2,8))
    ttk.Label(frame,text='Language model code (e.g. eng)').grid(row=6,column=0,columnspan=2,sticky='w')
    ttk.Entry(frame,textvariable=lang_var,width=16).grid(row=7,column=0,sticky='w',pady=(2,8))
    error = ttk.Label(frame,textvariable=error_var,wraplength=560,justify='left')
    error.grid(row=8,column=0,columnspan=2,sticky='ew')
    buttons = ttk.Frame(frame)
    buttons.grid(row=9,column=0,columnspan=2,sticky='e',pady=(8,0))
    def start():
        nonlocal result
        try:
            result = validate_ocr_selection(exe_var.get(),model_var.get(),lang_var.get())
        except ValueError as exc:
            error_var.set(str(exc)); return
        window.destroy()
    ttk.Button(buttons,text='Cancel',command=window.destroy).pack(side='left',padx=(0,6))
    ttk.Button(buttons,text='Start OCR',command=start,style='Accent.TButton').pack(side='left')
    def wrap(event):
        if event.widget is window:
            for label in (intro,note,error):
                label.configure(wraplength=max(320,event.width-36))
            # Keep every control visible at the selected large text size by growing
            # the modal's minimum requested height rather than truncating controls.
            window.after_idle(lambda: window.minsize(500,min(720,frame.winfo_reqheight()+20)) if window.winfo_exists() else None)
    window.bind('<Configure>',wrap)
    window.bind('<Escape>',lambda _:window.destroy())
    window.protocol('WM_DELETE_WINDOW',window.destroy)
    window.wait_visibility()
    window.grab_set()
    exe_entry.focus_set()
    parent.wait_window(window)
    return result
