"""Image Resizer: FastAPI + libvips (pyvips).

Run:  uvicorn main:app --reload
"""
import io
import json
import re
import secrets
import time
import zipfile
from pathlib import Path
from typing import List

import pyvips
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response

BASE = Path(__file__).parent
MAX_FILES = 50
MAX_BYTES = 30 * 1024 * 1024      # per uploaded file
MAX_PIXELS = 100_000_000          # guards against decompression bombs
MAX_DIM = 10_000
JOB_TTL = 30 * 60                 # seconds results stay downloadable
FITS = {"inside", "cover", "contain"}
FORMATS = {"jpeg": ("jpg", "image/jpeg"), "png": ("png", "image/png"),
           "webp": ("webp", "image/webp"), "avif": ("avif", "image/avif")}

PRESETS = [
    {"id": "thumbnail", "name": "Thumbnail", "width": 150, "height": 150, "fit": "cover"},
    {"id": "small", "name": "Small", "width": 320, "height": 0, "fit": "inside"},
    {"id": "medium", "name": "Medium", "width": 640, "height": 0, "fit": "inside"},
    {"id": "large", "name": "Large", "width": 1024, "height": 0, "fit": "inside"},
    {"id": "hd", "name": "HD", "width": 1920, "height": 0, "fit": "inside"},
    {"id": "og-image", "name": "Open Graph image", "width": 1200, "height": 630, "fit": "cover"},
    {"id": "square", "name": "Square post", "width": 1080, "height": 1080, "fit": "cover"},
]

JOBS: dict = {}
app = FastAPI(title="Image Resizer")


def purge() -> None:
    now = time.time()
    for k in [k for k, v in JOBS.items() if now - v["t"] > JOB_TTL]:
        JOBS.pop(k, None)


def slug(s: str, default: str = "image") -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", s).strip("-")[:60] or default


def parse_sizes(raw: str) -> list:
    try:
        items = json.loads(raw)
        out = []
        for i in items[:30]:
            w, h, fit = int(i.get("width") or 0), int(i.get("height") or 0), i.get("fit", "inside")
            ok = fit in FITS and 0 <= w <= MAX_DIM and 0 <= h <= MAX_DIM and (w or h)
            if not ok or (fit != "inside" and not (w and h)):
                raise ValueError
            label = slug(str(i.get("name") or "")) if i.get("name") else f"{w or 'auto'}x{h or 'auto'}"
            out.append({"label": label, "width": w, "height": h, "fit": fit})
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(400, "Invalid sizes. Cover and pad fits need both width and height.")
    if not out:
        raise HTTPException(400, "Select at least one size.")
    return out


def detect_format(img: "pyvips.Image") -> str:
    loader = (img.get("vips-loader") if img.get_typeof("vips-loader") else "")
    for name in ("png", "webp"):
        if loader.startswith(name):
            return name
    return "jpeg"


def encode(img: "pyvips.Image", fmt: str, q: int, strip: bool) -> bytes:
    if fmt == "jpeg":
        if img.hasalpha():
            img = img.flatten(background=[255, 255, 255])
        return img.jpegsave_buffer(Q=q, optimize_coding=True, interlace=True, strip=strip,
                                   trellis_quant=True, overshoot_deringing=True, optimize_scans=True)
    if fmt == "png":
        return img.pngsave_buffer(compression=9, strip=strip)
    if fmt == "webp":
        return img.webpsave_buffer(Q=q, strip=strip, smart_subsample=True, effort=4, lossless=q >= 100)
    return img.heifsave_buffer(Q=q, compression="av1", effort=4, strip=strip)


def resize_one(data: bytes, sw: int, sh: int, spec: dict, fmt: str, q: int, sharpen: bool, strip: bool):
    """Returns (bytes, width, height) or (None, reason, None) when the size is skipped."""
    w, h, fit = spec["width"], spec["height"], spec["fit"]
    if fit == "cover":
        if sw < w or sh < h:
            return None, "original is smaller than this size", None
    else:
        scale = min((w or 10**7) / sw, (h or 10**7) / sh)
        if scale >= 1:
            return None, "original is not larger than this size", None

    # thumbnail_buffer: shrink-on-load, EXIF auto-rotate, Lanczos3, ICC -> sRGB
    kw = dict(height=h or 10**7, size="down", export_profile="srgb")
    if fit == "cover":
        kw["crop"] = "centre"
    img = pyvips.Image.thumbnail_buffer(data, w or 10**7, **kw)
    if img.bands < 3:
        img = img.colourspace("srgb")

    if fit == "contain":
        if fmt == "jpeg":
            if img.hasalpha():
                img = img.flatten(background=[255, 255, 255])
            bg = [255, 255, 255]
        else:
            img = img if img.hasalpha() else img.addalpha()
            bg = [0, 0, 0, 0]
        img = img.embed((w - img.width) // 2, (h - img.height) // 2, w, h,
                        extend="background", background=bg)
    if sharpen:
        img = img.sharpen(sigma=0.5)
    return encode(img, fmt, q, strip), img.width, img.height


@app.get("/")
def index():
    return FileResponse(BASE / "index.html")


@app.get("/api/presets")
def presets():
    return PRESETS


@app.post("/api/resize")
def resize(files: List[UploadFile] = File(...), sizes: str = Form(...),
           fmt: str = Form("original", alias="format"), quality: int = Form(85),
           sharpen: bool = Form(True), strip: bool = Form(True)):
    purge()
    if len(files) > MAX_FILES:
        raise HTTPException(400, f"Upload at most {MAX_FILES} images at a time.")
    specs = parse_sizes(sizes)
    q = max(1, min(100, quality))
    job_id, stored, used, results = secrets.token_urlsafe(8), {}, set(), []

    for f in files:
        name = f.filename or "image"
        entry = {"source": name, "outputs": [], "skipped": []}
        results.append(entry)
        data = f.file.read(MAX_BYTES + 1)
        entry["bytes"] = len(data)
        if len(data) > MAX_BYTES:
            entry["error"] = "File is larger than 30 MB."
            continue
        try:
            probe = pyvips.Image.new_from_buffer(data, "")
            if probe.width * probe.height > MAX_PIXELS:
                entry["error"] = "Image has more than 100 megapixels."
                continue
            out_fmt = fmt if fmt in FORMATS else detect_format(probe)
            rot = probe.autorot()
            sw, sh = rot.width, rot.height
            entry["width"], entry["height"] = sw, sh
            ext, mime = FORMATS[out_fmt]
            for spec in specs:
                out, a, b = resize_one(data, sw, sh, spec, out_fmt, q, sharpen, strip)
                if out is None:
                    entry["skipped"].append({"label": spec["label"], "reason": a})
                    continue
                fname = f"{slug(Path(name).stem)}_{spec['label']}_{a}x{b}.{ext}"
                n = 2
                while fname in used:
                    fname = f"{slug(Path(name).stem)}_{spec['label']}_{a}x{b}-{n}.{ext}"
                    n += 1
                used.add(fname)
                fid = f"f{len(stored)}"
                stored[fid] = (fname, mime, out)
                entry["outputs"].append({"id": fid, "filename": fname, "label": spec["label"],
                                         "width": a, "height": b, "bytes": len(out)})
        except pyvips.Error:
            entry["error"] = "This file is not a supported image."

    JOBS[job_id] = {"t": time.time(), "files": stored}
    return {"job_id": job_id, "results": results}


def get_job(job_id: str) -> dict:
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Results expired. Resize the images again.")
    return job


@app.get("/api/jobs/{job_id}/files/{fid}")
def get_file(job_id: str, fid: str, download: int = 0):
    item = get_job(job_id)["files"].get(fid)
    if not item:
        raise HTTPException(404, "File not found.")
    name, mime, data = item
    headers = {"Content-Disposition": f'attachment; filename="{name}"'} if download else {}
    return Response(data, media_type=mime, headers=headers)


@app.get("/api/jobs/{job_id}/zip")
def get_zip(job_id: str):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for name, _, data in get_job(job_id)["files"].values():
            z.writestr(name, data)
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="resized-images.zip"'})
