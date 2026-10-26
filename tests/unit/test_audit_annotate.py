from __future__ import annotations

import io

from PIL import Image

from visionagent.audit.annotate import annotate
from visionagent.core.models import Rect


def png(w: int, h: int, color=(255, 255, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def is_magenta(px) -> bool:
    r, g, b = px[:3]
    return r > 200 and g < 80 and b > 120


class TestAnnotate:
    def test_downscales_to_max_dim_and_returns_jpeg(self):
        out = annotate(png(1080, 2400), [(Rect(left=100, top=500, right=400, bottom=700), "Touch target")])
        assert out[:2] == b"\xff\xd8"
        img = Image.open(io.BytesIO(out))
        assert img.format == "JPEG"
        assert max(img.size) == 1400 and img.size == (630, 1400)

    def test_small_image_not_upscaled(self):
        img = Image.open(io.BytesIO(annotate(png(400, 300), [])))
        assert img.size == (400, 300)

    def test_box_drawn_at_scaled_position(self):
        out = Image.open(io.BytesIO(annotate(png(2800, 1400), [(Rect(left=1000, top=600, right=2000, bottom=1200), "")])))
        assert out.size == (1400, 700)
        # left edge of the box lands at x=500 after the 0.5 downscale
        assert is_magenta(out.getpixel((502, 450)))
        # box interior is untouched
        assert out.getpixel((750, 450))[1] > 200

    def test_boxes_clamped_and_offscreen_ignored(self):
        boxes = [
            (Rect(left=-50, top=-50, right=200, bottom=200), "corner"),
            (Rect(left=900, top=500, right=5000, bottom=700), "past right edge"),
            (Rect(left=5000, top=5000, right=6000, bottom=6000), "nowhere"),
            (Rect(left=300, top=300, right=100, bottom=100), "inverted"),
        ]
        img = Image.open(io.BytesIO(annotate(png(1000, 1000, (30, 30, 30)), boxes)))
        assert img.size == (1000, 1000)
        assert is_magenta(img.getpixel((998, 600)))  # clamped right edge drawn

    def test_label_tag_drawn_with_fill(self):
        out = Image.open(io.BytesIO(annotate(png(1000, 1000), [(Rect(left=300, top=500, right=700, bottom=800), "A long label")])))
        # tag sits above the box: a filled magenta strip just over its top edge
        strip = [out.getpixel((x, 490)) for x in range(305, 330)]
        assert sum(is_magenta(p) for p in strip) >= 15
