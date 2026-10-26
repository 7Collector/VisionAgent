"""Draw problem boxes onto a screenshot for the audit report.

Each box gets a thick magenta outline with a thin dark keyline on both sides
(so it stays visible on light, dark and magenta-ish UIs alike) and a filled
tag carrying its number/label. Output is a JPEG downscaled so its longest
side is at most `max_dim`; boxes are given in the original image's pixel
space and scaled to match.
"""

from __future__ import annotations

import io

from PIL import Image, ImageDraw, ImageFont

from visionagent.core.models import Rect

_OUTLINE = (255, 0, 170)
_KEYLINE = (20, 20, 20)
_TAG_TEXT = (255, 255, 255)
_JPEG_QUALITY = 85
_MAX_LABEL_CHARS = 48


def _font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1 has no size= (bitmap font only)
        return ImageFont.load_default()


def annotate(image_bytes: bytes, boxes: list[tuple[Rect, str]], *, max_dim: int = 1400) -> bytes:
    """Returns JPEG bytes of `image_bytes` with every (Rect, label) drawn on
    it. Boxes are clamped to the image; a box entirely outside it is still
    numbered (so tag numbers keep matching the caller's list) but not drawn.
    An empty label draws just the box number."""
    img = Image.open(io.BytesIO(image_bytes))
    img = img.convert("RGB")
    scale = 1.0
    if max_dim > 0 and max(img.size) > max_dim:
        scale = max_dim / max(img.size)
        img = img.resize(
            (max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS
        )
    W, H = img.size
    draw = ImageDraw.Draw(img)
    # Stroke and type sized to the output, not the source, so they read the
    # same on a phone screenshot and a tablet one.
    stroke = max(3, round(max(W, H) / 350))
    font = _font(max(12, round(max(W, H) / 70)))
    pad = max(3, stroke)

    for i, (rect, label) in enumerate(boxes, start=1):
        l, r = sorted((rect.left * scale, rect.right * scale))
        t, b = sorted((rect.top * scale, rect.bottom * scale))
        l, t = max(0, round(l)), max(0, round(t))
        r, b = min(W - 1, round(r)), min(H - 1, round(b))
        if r <= l or b <= t:
            continue
        draw.rectangle((l - 1, t - 1, r + 1, b + 1), outline=_KEYLINE, width=1)
        draw.rectangle((l, t, r, b), outline=_OUTLINE, width=stroke)
        inner = (l + stroke, t + stroke, r - stroke, b - stroke)
        if inner[2] > inner[0] and inner[3] > inner[1]:
            draw.rectangle(inner, outline=_KEYLINE, width=1)

        text = str(i)
        if label:
            short = label if len(label) <= _MAX_LABEL_CHARS else label[: _MAX_LABEL_CHARS - 1] + "…"
            text = f"{i}. {short}"
        tb = draw.textbbox((0, 0), text, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        tag_w, tag_h = tw + 2 * pad, th + 2 * pad
        # Above the box if there's room, else just inside its top edge; keep
        # it horizontally on-screen.
        ty = t - tag_h if t - tag_h >= 0 else min(t, max(0, H - tag_h))
        tx = min(max(0, l), max(0, W - tag_w))
        draw.rectangle((tx, ty, tx + tag_w, ty + tag_h), fill=_OUTLINE, outline=_KEYLINE)
        draw.text((tx + pad - tb[0], ty + pad - tb[1]), text, font=font, fill=_TAG_TEXT)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=_JPEG_QUALITY)
    return buf.getvalue()
