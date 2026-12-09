#!/usr/bin/env python3
"""
PDF Compressor - shrink a PDF to a target file size.

Install:  pip install pymupdf pillow
GUI:      python pdf_compressor.py
CLI:      python pdf_compressor.py input.pdf -s 500KB [-o out.pdf] [--rasterize]

How it works (least destructive first):
  1. Lossless pass  - garbage-collect, deflate streams, subset fonts.
  2. Image pass     - downscale + re-encode images as JPEG; binary-search the
                      strength so the result is the *highest quality* that
                      still fits the target.
  3. Raster pass    - (optional, --rasterize) last resort: turn each page into
                      a JPEG. Text is no longer selectable, but it can hit very
                      small targets.
"""
import argparse
import functools
import io
import os
import queue
import re
import sys
import tempfile
import threading
import traceback

import pymupdf
from PIL import Image

UNITS = {"b": 1, "kb": 1024, "mb": 1024 ** 2, "gb": 1024 ** 3}
DEFAULT_MAX_INPUT = 500 * 1024 ** 2  # whole PDF is processed in memory


class PdfCompressorError(Exception):
    """User-facing error: bad input, unsafe paths, failed validation..."""


# ----------------------------------------------------------------- helpers
def parse_size(text: str) -> int:
    m = re.fullmatch(r"\s*([\d.]+)\s*(b|kb|mb|gb)?\s*", text.lower())
    if not m:
        raise ValueError(f"Invalid size: {text!r} (try 500KB or 2MB)")
    return int(float(m.group(1)) * UNITS[m.group(2) or "b"])


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024


def save_bytes(doc: pymupdf.Document, issues=None) -> bytes:
    try:
        doc.subset_fonts()  # optional; needs `pip install fonttools`
    except Exception as e:
        if issues is not None:
            issues.setdefault("fonts", f"subsetting skipped ({e})")
    return doc.tobytes(garbage=4, deflate=True, deflate_images=True,
                       deflate_fonts=True, clean=True)


def open_pdf(data: bytes) -> pymupdf.Document:
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as e:
        raise PdfCompressorError(f"Not a readable PDF: {e}") from e
    if doc.needs_pass:
        raise PdfCompressorError("PDF is password-protected; decrypt it first.")
    return doc


def validate_pdf(data: bytes, expected_pages: int) -> None:
    """Reopen `data` and confirm it is a complete, renderable PDF."""
    doc = open_pdf(data)
    if doc.page_count != expected_pages:
        raise PdfCompressorError(
            f"page count changed ({expected_pages} -> {doc.page_count})")
    for i, page in enumerate(doc):
        try:
            page.get_pixmap(dpi=10)  # forces content + image decoding
        except Exception as e:
            raise PdfCompressorError(f"page {i + 1} failed to render: {e}") from e


# --------------------------------------------------------- compression steps
def recompress_images(doc: pymupdf.Document, max_dpi: float, quality: int,
                      issues=None) -> None:
    """Downscale images above max_dpi and re-encode them as JPEG."""
    seen = set()
    for page in doc:
        for img in page.get_images(full=True):
            xref, smask = img[0], img[1]
            if xref in seen:
                continue
            seen.add(xref)
            if smask:  # keep images with transparency untouched
                continue
            try:
                info = doc.extract_image(xref)
                if not info or info.get("bpc") == 1:  # skip stencil masks
                    continue
                im = Image.open(io.BytesIO(info["image"]))
                if im.mode not in ("L", "RGB"):
                    im = im.convert("RGB")

                rects = page.get_image_rects(xref)
                if rects:
                    width_in = max(r.width for r in rects) / 72
                    dpi = im.width / width_in if width_in > 0 else 0
                    if dpi > max_dpi:
                        scale = max_dpi / dpi
                        im = im.resize((max(1, int(im.width * scale)),
                                        max(1, int(im.height * scale))),
                                       Image.LANCZOS)

                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=quality, optimize=True)
                if buf.tell() < len(info["image"]):  # only keep if smaller
                    page.replace_image(xref, stream=buf.getvalue())
            except Exception as e:  # one bad image mustn't kill the run, but report it
                if issues is not None:
                    issues[f"image {xref}"] = f"left unchanged ({type(e).__name__}: {e})"


def image_trial(src: bytes, t: float, issues=None) -> bytes:
    """t in [0,1]: 0 = gentle (220 dpi, q85), 1 = aggressive (50 dpi, q25)."""
    doc = open_pdf(src)
    recompress_images(doc, max_dpi=220 - 170 * t, quality=int(85 - 60 * t),
                      issues=issues)
    return save_bytes(doc, issues)


def raster_trial(src: bytes, t: float) -> bytes:
    """t in [0,1]: 0 = 150 dpi q70, 1 = 40 dpi q20. Pages become JPEGs."""
    dpi, quality = int(150 - 110 * t), int(70 - 50 * t)
    doc, out = open_pdf(src), pymupdf.open()
    for page in doc:
        pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB)
        new = out.new_page(width=page.rect.width, height=page.rect.height)
        new.insert_image(new.rect, stream=pix.tobytes("jpg", jpg_quality=quality))
    return out.tobytes(garbage=4, deflate=True)


def search(trial, src, target, log, label, steps=7):
    """Binary-search the gentlest strength whose output fits `target`.
    Returns (best_bytes, fits)."""
    out = trial(src, 1.0)
    log(f"{label}: max strength -> {human(len(out))}")
    if len(out) > target:
        return out, False
    best, lo, hi = out, 0.0, 1.0
    for _ in range(steps):
        mid = (lo + hi) / 2
        out = trial(src, mid)
        log(f"{label}: strength {mid:.2f} -> {human(len(out))}")
        if len(out) <= target:
            best, hi = out, mid
        else:
            lo = mid
    return best, True


def compress(src: bytes, target: int, allow_raster: bool = False, log=print):
    """Return (compressed_bytes, met_target).

    The output is always reopened and validated (page count, renderability);
    PdfCompressorError is raised if that fails, so bad data is never returned.
    """
    pages = open_pdf(src).page_count  # also rejects invalid/encrypted input
    if pages == 0:
        raise PdfCompressorError("PDF has no pages.")
    issues = {}
    data, ok = _compress(src, target, allow_raster, log, issues)
    for n, (what, msg) in enumerate(issues.items()):
        if n == 10:
            log(f"Warning: ...and {len(issues) - 10} more issue(s)")
            break
        log(f"Warning: {what}: {msg}")
    if data is not src:
        try:
            validate_pdf(data, pages)
        except PdfCompressorError as e:
            raise PdfCompressorError(
                f"Compressed output failed validation ({e}); original untouched."
            ) from e
        log("Validation passed: output reopens cleanly with all pages.")
    return data, ok


def _compress(src, target, allow_raster, log, issues):
    """Core search; returns (bytes, met_target) without validating."""
    log(f"Original: {human(len(src))}   Target: {human(target)}")
    if len(src) <= target:
        log("Already under target - nothing to do.")
        return src, True

    base = save_bytes(open_pdf(src), issues)
    log(f"Lossless pass -> {human(len(base))}")
    if len(base) <= target:
        return base, True

    best, fits = search(functools.partial(image_trial, issues=issues),
                        base, target, log, "Images")
    best = min(best, base, key=len)
    if fits:
        return best, True

    if allow_raster:
        log("Images alone aren't enough - rasterizing pages (text becomes images)...")
        r_best, fits = search(raster_trial, src, target, log, "Raster")
        return min(r_best, best, key=len), fits

    log("Couldn't reach the target without rasterizing pages.")
    return best, False


# ---------------------------------------------------------------------- CLI
def check_paths(inp: str, out: str, overwrite: bool = False) -> None:
    """Refuse unsafe input/output combinations. The original is only ever
    replaced when `overwrite` is explicitly True."""
    if not os.path.isfile(inp):
        raise PdfCompressorError(f"Input file not found: {inp}")
    if os.path.isdir(out):
        raise PdfCompressorError(f"Output path is a directory: {out}")
    if not os.path.isdir(os.path.dirname(os.path.abspath(out))):
        raise PdfCompressorError(f"Output folder does not exist: {out}")
    if os.path.exists(out) and not overwrite:
        # samefile() also catches ./x.pdf vs x.pdf, symlinks, case-insensitive FS
        if os.path.samefile(inp, out):
            raise PdfCompressorError(
                "Output is the same file as the input. The original is preserved "
                "unless you explicitly allow overwriting.")
        raise PdfCompressorError(
            f"Output already exists: {out} (allow overwriting to replace it).")


def atomic_write(path: str, data: bytes) -> None:
    """Write via a temp file + rename so a failure never corrupts `path`."""
    fd, tmp = tempfile.mkstemp(suffix=".tmp", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def compress_file(input_path, output_path, target, allow_raster=False,
                  overwrite=False, max_input=DEFAULT_MAX_INPUT, log=print):
    """Safe end-to-end entry point used by both CLI and GUI.
    Returns (output_size, met_target)."""
    check_paths(input_path, output_path, overwrite)
    if target <= 0:
        raise PdfCompressorError("Target size must be greater than zero.")
    size = os.path.getsize(input_path)
    if size > max_input:
        raise PdfCompressorError(
            f"Input is {human(size)}, over the {human(max_input)} limit.")
    with open(input_path, "rb") as f:
        src = f.read()
    data, ok = compress(src, target, allow_raster, log)
    atomic_write(output_path, data)
    return len(data), ok


def run_cli(args) -> int:
    out = args.output or os.path.splitext(args.input)[0] + "_compressed.pdf"
    try:
        size, ok = compress_file(args.input, out, parse_size(args.size),
                                 args.rasterize, args.overwrite,
                                 int(args.max_input_mb * 1024 ** 2))
    except (PdfCompressorError, ValueError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    print(f"{'Done' if ok else 'Best effort (target not met)'}: "
          f"{human(size)} -> {out}")
    return 0 if ok else 1


# ---------------------------------------------------------------------- GUI
def run_gui() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("PDF Compressor")
    root.geometry("620x440")
    q: "queue.Queue[str]" = queue.Queue()

    in_var, out_var = tk.StringVar(), tk.StringVar()
    size_var, unit_var = tk.StringVar(value="500"), tk.StringVar(value="KB")
    raster_var = tk.BooleanVar(value=False)
    overwrite_var = tk.BooleanVar(value=False)
    cur_var, warn_var = tk.StringVar(), tk.StringVar()

    frm = ttk.Frame(root, padding=12)
    frm.pack(fill="both", expand=True)
    frm.columnconfigure(1, weight=1)

    def browse_in():
        p = filedialog.askopenfilename(filetypes=[("PDF files", "*.pdf")])
        if p:
            in_var.set(p)
            out_var.set(os.path.splitext(p)[0] + "_compressed.pdf")

    def browse_out():
        p = filedialog.asksaveasfilename(defaultextension=".pdf",
                                         filetypes=[("PDF files", "*.pdf")])
        if p:
            out_var.set(p)

    ttk.Label(frm, text="Input PDF").grid(row=0, column=0, sticky="w", pady=4)
    ttk.Entry(frm, textvariable=in_var).grid(row=0, column=1, sticky="ew", padx=6)
    ttk.Button(frm, text="Browse", command=browse_in).grid(row=0, column=2)

    ttk.Label(frm, text="Save as").grid(row=1, column=0, sticky="w", pady=4)
    ttk.Entry(frm, textvariable=out_var).grid(row=1, column=1, sticky="ew", padx=6)
    ttk.Button(frm, text="Browse", command=browse_out).grid(row=1, column=2)

    ttk.Label(frm, text="Size").grid(row=2, column=0, sticky="w", pady=4)
    sz = ttk.Frame(frm)
    sz.grid(row=2, column=1, sticky="w", padx=6)
    # packed first so it sits under the size boxes without shifting the layout
    ttk.Label(sz, textvariable=warn_var, foreground="red").pack(side="bottom", anchor="w")
    ttk.Label(sz, text="Current").pack(side="left")
    ttk.Entry(sz, textvariable=cur_var, width=12,
              state="readonly").pack(side="left", padx=(4, 12))
    ttk.Label(sz, text="Target").pack(side="left")
    ttk.Entry(sz, textvariable=size_var, width=10).pack(side="left", padx=4)
    ttk.Combobox(sz, textvariable=unit_var, values=["KB", "MB"], width=5,
                 state="readonly").pack(side="left", padx=6)

    def refresh(*_) -> bool:
        """Update the current-size box and warning. Compares real byte counts
        (target converted from KB/MB), never the bare numbers. True if invalid."""
        path = in_var.get()
        cur = os.path.getsize(path) if os.path.isfile(path) else None
        cur_var.set(human(cur) if cur is not None else "")
        try:
            target = parse_size(size_var.get() + unit_var.get())
        except ValueError:
            target = None
        too_big = cur is not None and target is not None and target > cur
        warn_var.set("\u26a0 Target size can not be greater than current size"
                     if too_big else "")
        return too_big

    for v in (in_var, size_var, unit_var):
        v.trace_add("write", refresh)

    ttk.Checkbutton(frm, variable=overwrite_var, text="Allow overwrite"
                    ).grid(row=2, column=2, sticky="w")
    ttk.Checkbutton(frm, variable=raster_var,
                    text="Allow rasterizing pages if needed (text becomes non-selectable)"
                    ).grid(row=3, column=0, columnspan=3, sticky="w", pady=4)

    btn = ttk.Button(frm, text="Compress")
    btn.grid(row=4, column=0, columnspan=3, pady=8)

    log_box = tk.Text(frm, height=12, state="disabled", wrap="word")
    log_box.grid(row=5, column=0, columnspan=3, sticky="nsew")
    frm.rowconfigure(5, weight=1)

    def log(msg: str):
        q.put(msg)

    def pump():
        while not q.empty():
            msg = q.get()
            if msg == "\0DONE":
                btn.config(state="normal")
                continue
            log_box.config(state="normal")
            log_box.insert("end", msg + "\n")
            log_box.see("end")
            log_box.config(state="disabled")
        root.after(100, pump)

    def worker(path, out_path, target, raster, overwrite):
        try:
            size, ok = compress_file(path, out_path, target, raster,
                                     overwrite, log=log)
            log(f"\n{'Done' if ok else 'Best effort (target not met)'}: "
                f"{human(size)} saved to {out_path}")
        except (PdfCompressorError, OSError) as e:
            log(f"Error: {e}")
        except Exception:
            log("Unexpected error:\n" + traceback.format_exc())
        finally:
            q.put("\0DONE")

    def start():
        if not os.path.isfile(in_var.get()):
            return messagebox.showerror("Error", "Choose a valid input PDF.")
        if not out_var.get():
            return messagebox.showerror("Error", "Choose an output path.")
        try:
            target = parse_size(size_var.get() + unit_var.get())
        except ValueError as e:
            return messagebox.showerror("Error", str(e))
        if refresh():
            return  # red warning is already showing
        btn.config(state="disabled")
        log_box.config(state="normal")
        log_box.delete("1.0", "end")
        log_box.config(state="disabled")
        threading.Thread(target=worker, daemon=True,
                         args=(in_var.get(), out_var.get(), target,
                               raster_var.get(), overwrite_var.get())).start()

    btn.config(command=start)
    pump()
    root.mainloop()


def main() -> None:
    if len(sys.argv) == 1:
        return run_gui()
    ap = argparse.ArgumentParser(description="Compress a PDF to a target size.")
    ap.add_argument("input")
    ap.add_argument("-s", "--size", required=True, help="e.g. 500KB, 2MB")
    ap.add_argument("-o", "--output")
    ap.add_argument("--rasterize", action="store_true",
                    help="allow converting pages to images as a last resort")
    ap.add_argument("--overwrite", action="store_true",
                    help="allow replacing an existing output file (incl. the input)")
    ap.add_argument("--max-input-mb", type=float,
                    default=DEFAULT_MAX_INPUT / 1024 ** 2,
                    help="refuse inputs larger than this (default: %(default).0f)")
    sys.exit(run_cli(ap.parse_args()))


if __name__ == "__main__":
    main()
