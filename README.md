# Image Resizer

FastAPI + libvips (pyvips). Theme: IBM Carbon Design System, Gray 100.

## Run

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn main:app --reload
```

Open http://127.0.0.1:8000

## How quality is preserved

- Resizes from the original upload every time, never from a smaller copy.
- Lanczos3 resampling with shrink-on-load, EXIF auto-rotation and ICC conversion to sRGB.
- Never upscales: sizes larger than the original are skipped and reported.
- Optional light sharpening after downscaling; mozjpeg-style JPEG encoding; quality 100 gives lossless WebP.

## Fit modes

- **Fit inside:** keeps proportions, either dimension can be left empty.
- **Crop to fill:** exact size, centre crop.
- **Pad to fit:** exact size, white padding for JPEG and transparent padding for PNG/WebP/AVIF.

## Notes

- Results are held in memory for 30 minutes, then discarded.
- Fonts load from Google Fonts. For an offline deployment, self-host IBM Plex Sans and Mono.
- Add presets in `PRESETS` in `main.py`; the UI picks them up automatically.
