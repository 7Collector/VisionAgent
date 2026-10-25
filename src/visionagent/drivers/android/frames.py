from __future__ import annotations

import io

from PIL import Image

from visionagent.core.frames import FrameSource
from visionagent.drivers.android.adb import AdbClient

# `adb screencap` returns full-resolution PNGs (~1.4MB on a 1080x2400 screen).
# Every consumer of a captured frame -- the LLM payload, run.json's frame
# files, report.html's inline data URIs, the web UI's post-action thumbnails --
# wants a small JPEG, and shipping raw PNGs to the model is by far the largest
# per-round-trip latency cost of a run (~1.4MB vs ~60KB). Convert once, here,
# so every downstream consumer gets consistent image/jpeg bytes.
#
# The model acts via element_id resolved against the *full-resolution*
# hierarchy bounds, not by clicking pixels, so moderate downscaling costs
# nothing in action accuracy -- and the aspect ratio is preserved, so raw x,y
# fallback estimates stay proportional.
MAX_DIM = 1600
JPEG_QUALITY = 70


def png_bytes_to_jpeg(png: bytes, max_dim: int = MAX_DIM, quality: int = JPEG_QUALITY) -> bytes:
    img = Image.open(io.BytesIO(png))
    if img.mode != "RGB":
        img = img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_dim:
        scale = max_dim / max(w, h)
        img = img.resize((round(w * scale), round(h * scale)), Image.BILINEAR)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


class AdbScreencapSource(FrameSource):
    """One still frame per call via `adb exec-out screencap`, downscaled and
    JPEG-encoded (see module docstring for why). The only implementation for
    M1 -- a continuous scrcpy-backed stream can implement FrameSource later
    without touching anything in core/ or llm/."""

    def __init__(self, adb: AdbClient) -> None:
        self._adb = adb

    def capture(self) -> bytes:
        return png_bytes_to_jpeg(self._adb.screencap())
