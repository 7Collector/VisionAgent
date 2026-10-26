from __future__ import annotations

import io
from pathlib import Path

from PIL import Image

# Full-res screenshots are what deterministic checks and model review look
# at, so they're kept at native resolution with high JPEG quality (a PNG per
# screen would be ~1.5MB; this is ~250KB with no visible loss for review).
# Transition bursts are for watching motion, not pixel-peeping, so they're
# downscaled harder.
SCREEN_JPEG_QUALITY = 88
BURST_MAX_DIM = 960
BURST_JPEG_QUALITY = 75


def to_jpeg(image_bytes: bytes, *, max_dim: int | None = None, quality: int = SCREEN_JPEG_QUALITY) -> bytes:
    img = Image.open(io.BytesIO(image_bytes))
    if img.mode != "RGB":
        img = img.convert("RGB")
    if max_dim is not None and max(img.size) > max_dim:
        scale = max_dim / max(img.size)
        img = img.resize((round(img.width * scale), round(img.height * scale)), Image.BILINEAR)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


class EvidenceStore:
    """Owns `<audit_dir>/{screens,transitions,annotated}/`. Every method
    returns the path *relative to audit_dir*, which is what the audit models
    store, so an audit directory can be moved or zipped as a unit."""

    def __init__(self, audit_dir: str | Path) -> None:
        self.root = Path(audit_dir)

    def _write(self, rel: str, data: bytes) -> str:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return rel

    def save_screen(self, screen_id: str, image_bytes: bytes) -> str:
        return self._write(f"screens/{screen_id}.jpg", to_jpeg(image_bytes))

    def save_burst(self, transition_index: int, frames: list[bytes]) -> list[str]:
        return [
            self._write(
                f"transitions/{transition_index:04d}/{i:02d}.jpg",
                to_jpeg(frame, max_dim=BURST_MAX_DIM, quality=BURST_JPEG_QUALITY),
            )
            for i, frame in enumerate(frames)
        ]

    def save_annotated(self, finding_id: str, jpeg_bytes: bytes) -> str:
        return self._write(f"annotated/{finding_id}.jpg", jpeg_bytes)

    def read(self, rel: str) -> bytes:
        return (self.root / rel).read_bytes()
