"""Screenshot encoding: JPEG by default, PNG on request (`--png`).

Owner 2026-12-15: reports were ~40 MB each, 99.5% of it full-res PNG at ~3 MB per shot, and the
disk filled. Default is now JPEG quality 85 at FULL resolution. `--png` keeps a lossless PNG for
pixel-exact needs. Pillow does the encoding; when it is missing every path falls back to PNG and
says so, rather than failing a capture.
"""

from __future__ import annotations

import os
from typing import Any

JPEG_QUALITY = 85
JPEG_EXTS = (".jpg", ".jpeg")
IMAGE_EXTS = (".png",) + JPEG_EXTS

# Set per CLI call by the screenshot verbs when --png is passed (one process = one call).
PNG_MODE = False


def set_png_mode(on: bool) -> None:
    global PNG_MODE
    PNG_MODE = bool(on)


def available() -> bool:
    try:
        import PIL  # noqa: F401
        return True
    except ImportError:
        return False


def is_jpeg_path(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in JPEG_EXTS


def resolve_target(file: str, png: bool = False) -> str:
    """The path an image is finally written to. `shot.png` -> `shot.jpg` unless `png`; an
    explicit .jpg/.jpeg is kept; with `png` a .jpg request becomes .png (never PNG bytes in a
    .jpg). No Pillow -> PNG (cannot encode)."""
    stem, ext = os.path.splitext(file)
    low = ext.lower()
    if png or not available():
        return file if low == ".png" else stem + ".png" if low in ("",) + JPEG_EXTS else file
    if low in JPEG_EXTS:
        return file
    if low in ("", ".png"):
        return stem + ".jpg"
    return file


def raw_png_path(final: str) -> str:
    """Scratch PNG the engine writes before it is encoded to `final` (a .jpg)."""
    return os.path.splitext(final)[0] + ".raw.png"


def png_file_to_jpeg(png_path: str, jpg_path: str, quality: int = JPEG_QUALITY) -> None:
    from PIL import Image
    with Image.open(png_path) as im:
        im.convert("RGB").save(jpg_path, "JPEG", quality=quality)


def bgra_to_jpeg(width: int, height: int, bgra: bytes, jpg_path: str,
                 quality: int = JPEG_QUALITY) -> None:
    from PIL import Image
    im = Image.frombuffer("RGBA", (width, height), bgra, "raw", "BGRA", 0, 1)
    im.convert("RGB").save(jpg_path, "JPEG", quality=quality)


def finish_jpeg(body: dict[str, Any], raw: str, final: str) -> dict[str, Any]:
    """Encode the engine's PNG `raw` to `final` (.jpg), drop the PNG, repoint `body`."""
    try:
        png_file_to_jpeg(raw, final)
    except Exception as exc:  # keep the capture: the PNG is still a screenshot
        body["warning_jpeg"] = f"JPEG encode failed ({exc}); the PNG was kept at {raw}"
        body["path"] = raw
        return body
    png_bytes = os.path.getsize(raw)
    try:
        os.remove(raw)
    except OSError:
        pass
    body["path"] = final
    body["format"] = "jpeg"
    body["bytes"] = os.path.getsize(final)
    body["png_bytes"] = png_bytes
    return body
