from __future__ import annotations

import time

from PIL import Image, ImageDraw, ImageFont

from visionagent.audit.checks import (
    BUILTIN_RULES,
    CheckContext,
    Violation,
    check_jank,
    contrast_ratio,
    run_checks,
)
from visionagent.audit.models import CheckKind, DesignRule
from visionagent.core.diagnostics import FrameStats
from visionagent.core.models import Rect, Severity, UiNode, UiTree

W, H = 1080, 2400


def node(eid: int, l: int, t: int, r: int, b: int, **kw) -> UiNode:
    kw.setdefault("class_name", "android.view.View")
    return UiNode(element_id=eid, bounds=Rect(left=l, top=t, right=r, bottom=b), **kw)


def ctx(nodes: list[UiNode], image: Image.Image | None = None, dpi: int = 160) -> CheckContext:
    return CheckContext(tree=UiTree(nodes=nodes), image=image, density_dpi=dpi, screen_w=W, screen_h=H)


def rule(check: CheckKind, **params) -> DesignRule:
    return DesignRule(id=f"T-{check.value}", title="t", check=check, params=params)


def run(check: CheckKind, nodes: list[UiNode], image=None, dpi=160, **params) -> list[Violation]:
    return run_checks(ctx(nodes, image, dpi), [rule(check, **params)])


def white() -> Image.Image:
    return Image.new("RGB", (W, H), (255, 255, 255))


def draw_text(img: Image.Image, xy: tuple[int, int], text: str, color, size: int = 40) -> None:
    ImageDraw.Draw(img).text(xy, text, fill=color, font=ImageFont.load_default(size=size))


# -- touch target -------------------------------------------------------------------


class TestMinTouchTarget:
    def test_flags_small_clickable(self):
        v = run(CheckKind.MIN_TOUCH_TARGET, [node(1, 100, 500, 136, 536, clickable=True, content_desc="Close")])
        assert len(v) == 1
        assert "36×36dp" in v[0].title and "48dp" in v[0].title
        assert v[0].bbox == Rect(left=100, top=500, right=136, bottom=536)
        assert v[0].element_key == "view||Close"
        assert '"Close"' in v[0].detail
        # structured measurements for grouping / impact ranking
        assert v[0].metrics == {"role": "view", "w_dp": 36.0, "h_dp": 36.0, "min_dp": 48.0,
                                "check": "min_touch_target"}

    def test_large_enough_passes(self):
        assert run(CheckKind.MIN_TOUCH_TARGET, [node(1, 100, 500, 200, 600, clickable=True)]) == []

    def test_uses_density(self):
        # 100px at 420dpi = 38dp
        v = run(CheckKind.MIN_TOUCH_TARGET, [node(1, 100, 500, 200, 600, clickable=True)], dpi=420)
        assert len(v) == 1 and "38×38dp" in v[0].title

    def test_role_counts_as_interactive(self):
        v = run(CheckKind.MIN_TOUCH_TARGET, [node(1, 100, 500, 130, 530, role="switch")])
        assert len(v) == 1

    def test_disabled_and_plain_text_skipped(self):
        nodes = [
            node(1, 100, 500, 130, 530, clickable=True, enabled=False),
            node(2, 100, 600, 130, 630, role="text", text="hi"),
        ]
        assert run(CheckKind.MIN_TOUCH_TARGET, nodes) == []

    def test_small_icon_inside_big_clickable_row_exempt(self):
        nodes = [
            node(1, 0, 500, 1080, 640, clickable=True),
            node(2, 40, 550, 72, 582, parent_id=1, clickable=True, role="image-button"),
        ]
        assert run(CheckKind.MIN_TOUCH_TARGET, nodes) == []

    def test_nested_small_reports_only_outermost(self):
        nodes = [
            node(1, 100, 500, 140, 540, clickable=True),
            node(2, 105, 505, 135, 535, parent_id=1, clickable=True),
        ]
        v = run(CheckKind.MIN_TOUCH_TARGET, nodes)
        assert [x.bbox.left for x in v] == [100]

    def test_clipped_by_scroll_container_skipped(self):
        nodes = [
            node(1, 0, 300, 1080, 2000, scrollable=True, role="list"),
            # only 20px visible at the bottom of the list
            node(2, 100, 1980, 400, 2000, parent_id=1, clickable=True, role="button", text="Buy"),
        ]
        assert run(CheckKind.MIN_TOUCH_TARGET, nodes) == []


# -- contrast ----------------------------------------------------------------------------


class TestTextContrast:
    def test_low_contrast_grey_on_white_flagged(self):
        img = white()
        draw_text(img, (110, 508), "Forgot password", (170, 170, 170), size=14)
        n = node(1, 100, 500, 500, 530, role="text", text="Forgot password")
        v = run(CheckKind.TEXT_CONTRAST, [n], img)
        assert len(v) == 1
        assert "below 4.5:1" in v[0].title
        assert "#FFFFFF" in v[0].detail
        m = v[0].metrics
        assert m["check"] == "text_contrast" and m["role"] == "text" and m["bg"] == "#FFFFFF"
        assert m["fg"].startswith("#") and m["ratio"] < m["limit"] == 4.5 and m["large"] is False

    def test_black_on_white_passes(self):
        img = white()
        draw_text(img, (110, 508), "Forgot password", (0, 0, 0), size=14)
        n = node(1, 100, 500, 500, 530, role="text", text="Forgot password")
        assert run(CheckKind.TEXT_CONTRAST, [n], img) == []

    def test_survives_jpeg_artifacts(self):
        import io

        img = white()
        draw_text(img, (110, 508), "Dark enough", (0, 0, 0), size=14)
        draw_text(img, (110, 608), "Too faint", (180, 180, 180), size=14)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=88)
        jpeg = Image.open(io.BytesIO(buf.getvalue())).convert("RGB")
        nodes = [
            node(1, 100, 500, 1080, 530, role="text", text="Dark enough"),
            node(2, 100, 600, 1080, 630, role="text", text="Too faint"),
        ]
        v = run(CheckKind.TEXT_CONTRAST, nodes, jpeg)
        assert [x.element_key for x in v] == ["text||Too faint"]

    def test_white_on_blue_button_passes(self):
        img = white()
        ImageDraw.Draw(img).rectangle((100, 500, 600, 620), fill=(26, 115, 232))
        draw_text(img, (200, 535), "Continue", (255, 255, 255))
        n = node(1, 100, 500, 600, 620, role="button", text="Continue", clickable=True)
        assert run(CheckKind.TEXT_CONTRAST, [n], img) == []

    def test_large_text_uses_looser_threshold(self):
        # ~3.5:1 grey: fails 4.5 for normal text, passes 3.0 for large text.
        grey = (128, 128, 128)
        assert 3.0 < contrast_ratio(grey, (255, 255, 255)) < 4.5
        img = white()
        draw_text(img, (110, 410), "Welcome back", grey, size=72)
        draw_text(img, (110, 910), "Small print", grey, size=14)
        big = node(1, 100, 400, 800, 500, role="text", text="Welcome back")
        small = node(2, 100, 900, 800, 940, role="text", text="Small print")
        v = run(CheckKind.TEXT_CONTRAST, [big, small], img)
        assert [x.element_key for x in v] == ["text||Small print"]

    def test_photo_like_region_skipped(self):
        import random

        rnd = random.Random(1)
        img = white()
        px = img.load()
        for y in range(500, 560):
            for x in range(100, 500):
                px[x, y] = (rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
        n = node(1, 100, 500, 500, 560, role="text", text="On a photo")
        assert run(CheckKind.TEXT_CONTRAST, [n], img) == []

    def test_no_image_no_findings(self):
        n = node(1, 100, 500, 500, 550, role="text", text="x y")
        assert run(CheckKind.TEXT_CONTRAST, [n], None) == []

    def test_parent_with_text_child_measured_once(self):
        img = white()
        draw_text(img, (110, 510), "Label", (200, 200, 200), size=28)
        nodes = [
            node(1, 100, 500, 500, 550, role="button", text="Label", clickable=True),
            node(2, 100, 500, 500, 550, role="text", text="Label", parent_id=1),
        ]
        v = run(CheckKind.TEXT_CONTRAST, nodes, img)
        assert len(v) == 1 and v[0].element_key.startswith("text|")


# -- truncation ------------------------------------------------------------------------


class TestTruncation:
    def test_flags_ellipsized_text(self):
        v = run(CheckKind.TEXT_TRUNCATION, [node(1, 0, 100, 500, 150, role="text", text="Jordan Ellis, Senior Engin…")])
        assert len(v) == 1 and "truncated" in v[0].title

    def test_three_dots_flagged(self):
        v = run(CheckKind.TEXT_TRUNCATION, [node(1, 0, 100, 500, 150, role="text", text="Your order will arrive...")])
        assert len(v) == 1

    def test_intentional_ellipses_skipped(self):
        texts = ["Loading…", "Read more...", "Search…", "Connecting to server...", "Hello world"]
        nodes = [node(i, 0, 100 * i, 500, 100 * i + 50, role="text", text=t) for i, t in enumerate(texts, 1)]
        assert run(CheckKind.TEXT_TRUNCATION, nodes) == []

    def test_text_field_hint_skipped(self):
        n = node(1, 0, 100, 500, 150, role="text-field", editable=True, text="Type a message here…")
        assert run(CheckKind.TEXT_TRUNCATION, [n]) == []

    def test_repeated_preview_pattern_skipped(self):
        nodes = [
            node(i, 0, 100 * i, 500, 100 * i + 50, role="text", resource_id="app:id/snippet", text=f"Hey there, about the thing {i}…")
            for i in range(1, 4)
        ]
        assert run(CheckKind.TEXT_TRUNCATION, nodes) == []


# -- overlap -----------------------------------------------------------------------------


class TestOverlap:
    def test_partial_overlap_flagged_once(self):
        a = node(1, 100, 100, 500, 160, role="text", text="Price")
        b = node(2, 450, 120, 800, 180, role="text", text="Discount")
        v = run(CheckKind.OVERLAP, [a, b])
        assert len(v) == 1
        assert "50×40px" in v[0].title
        assert v[0].bbox == Rect(left=100, top=100, right=800, bottom=180)

    def test_small_overlap_below_threshold(self):
        a = node(1, 100, 100, 500, 160, role="text", text="A")
        b = node(2, 498, 100, 800, 160, role="text", text="B")
        assert run(CheckKind.OVERLAP, [a, b]) == []

    def test_ancestor_and_containment_ignored(self):
        nodes = [
            node(1, 0, 100, 1080, 300, clickable=True),
            node(2, 50, 150, 400, 200, role="text", text="Row title", parent_id=1),
            node(3, 300, 150, 340, 190, role="text", text="3"),  # badge fully inside node 2
        ]
        assert run(CheckKind.OVERLAP, nodes) == []

    def test_different_layers_ignored(self):
        nodes = [
            node(1, 0, 200, 1080, 2200, scrollable=True, role="list"),
            node(2, 0, 1900, 1080, 2050, role="text", text="List item", parent_id=1),
            node(3, 880, 1950, 1040, 2110, role="button", clickable=True, content_desc="Add"),  # FAB
        ]
        assert run(CheckKind.OVERLAP, nodes) == []


# -- offscreen ---------------------------------------------------------------------------


class TestOffscreen:
    def test_flags_horizontal_overflow(self):
        v = run(CheckKind.OFFSCREEN, [node(1, 900, 100, 1200, 160, role="button", text="Next", clickable=True)])
        assert len(v) == 1 and "120px past the right edge" in v[0].detail
        assert v[0].bbox.right == W

    def test_horizontal_scroller_exempt(self):
        nodes = [
            node(1, 0, 100, 1080, 300, scrollable=True, class_name="androidx.recyclerview.widget.RecyclerView", content_right=True),
            node(2, 900, 120, 1200, 280, role="card", text="Item", parent_id=1),
        ]
        assert run(CheckKind.OFFSCREEN, nodes) == []

    def test_vertical_overflow_ignored(self):
        assert run(CheckKind.OFFSCREEN, [node(1, 0, 2300, 500, 2600, role="text", text="x")]) == []

    def test_entirely_offscreen_ignored(self):
        assert run(CheckKind.OFFSCREEN, [node(1, 1100, 100, 1500, 160, role="text", text="page 2")]) == []


# -- missing label -------------------------------------------------------------------------


class TestMissingLabel:
    def test_unlabelled_icon_button_flagged(self):
        v = run(CheckKind.MISSING_LABEL, [node(1, 950, 80, 1050, 180, role="image-button", clickable=True, resource_id="app:id/menu")])
        assert len(v) == 1 and "(id: menu)" in v[0].detail

    def test_content_desc_passes(self):
        n = node(1, 950, 80, 1050, 180, role="image-button", clickable=True, content_desc="Menu")
        assert run(CheckKind.MISSING_LABEL, [n]) == []

    def test_child_text_labels_parent(self):
        nodes = [
            node(1, 0, 100, 1080, 250, clickable=True),
            node(2, 50, 120, 300, 200, parent_id=1, role="image"),
            node(3, 320, 120, 900, 200, parent_id=1, role="text", text="Profile"),
        ]
        assert run(CheckKind.MISSING_LABEL, nodes) == []

    def test_switch_and_fullscreen_scrim_exempt(self):
        nodes = [
            node(1, 900, 100, 1000, 160, role="switch", clickable=True, checkable=True),
            node(2, 0, 0, 1080, 2400, clickable=True),
        ]
        assert run(CheckKind.MISSING_LABEL, nodes) == []


# -- palette --------------------------------------------------------------------------------


class TestPalette:
    def _img(self, color):
        img = white()
        ImageDraw.Draw(img).rounded_rectangle((100, 500, 600, 620), radius=40, fill=color)
        draw_text(img, (250, 535), "Go", (255, 255, 255))
        return img

    def test_on_palette_passes(self):
        n = node(1, 100, 500, 600, 620, role="button", text="Go")
        assert run(CheckKind.PALETTE, [n], self._img((26, 115, 232)), colors=["#1A73E8"]) == []

    def test_off_palette_flagged(self):
        n = node(1, 100, 500, 600, 620, role="button", text="Go")
        v = run(CheckKind.PALETTE, [n], self._img((230, 30, 30)), colors=["#1A73E8", "#000000"])
        assert len(v) == 1
        assert "#1A73E8" in v[0].detail and "not in the palette" in v[0].title

    def test_transparent_text_button_skipped(self):
        img = white()
        draw_text(img, (250, 535), "Cancel", (26, 115, 232))
        n = node(1, 100, 500, 600, 620, role="button", text="Cancel")
        assert run(CheckKind.PALETTE, [n], img, colors=["#1A73E8"]) == []


# -- spacing grid ----------------------------------------------------------------------------


class TestSpacingGrid:
    def test_aggregates_into_one_violation(self):
        nodes = [
            node(1, 16, 100, 216, 148, role="button"),  # on grid (left 16, w 200, h 48)
            node(2, 19, 300, 222, 345, role="button", text="Off A"),  # left 19, w 203, h 45
            node(3, 16, 500, 213, 548, role="button", text="Off B"),  # w 197
            node(4, 16, 700, 216, 742, role="button", text="Off C"),  # h 42
        ]
        v = run(CheckKind.SPACING_GRID, nodes, grid_dp=8)
        assert len(v) == 1
        assert v[0].title.startswith("3 element(s)")
        assert v[0].bbox == nodes[1].bounds  # worst offender first (h 45 is 3dp off)
        assert "Off B" in v[0].detail and "Off C" in v[0].detail

    def test_stretched_element_width_not_judged(self):
        # At 420dpi the screen is 411.4dp wide, so a card with 16dp (42px)
        # margins is 379.4dp wide -- off-grid, but only because of the screen.
        n = node(1, 42, 300, 1038, 426, role="card")
        assert run(CheckKind.SPACING_GRID, [n], dpi=420) == []

    def test_all_on_grid_passes(self):
        assert run(CheckKind.SPACING_GRID, [node(1, 24, 100, 224, 156, role="button")]) == []


# -- min text size --------------------------------------------------------------------------


class TestMinTextSize:
    def test_small_line_flagged(self):
        v = run(CheckKind.MIN_TEXT_SIZE, [node(1, 100, 500, 400, 512, role="text", text="Terms apply")])
        assert len(v) == 1 and "approx." in v[0].detail

    def test_normal_line_passes(self):
        assert run(CheckKind.MIN_TEXT_SIZE, [node(1, 100, 500, 400, 519, role="text", text="Body")]) == []

    def test_clipped_and_collapsed_skipped(self):
        nodes = [
            node(1, 0, 300, 1080, 2000, scrollable=True, role="list"),
            node(2, 100, 1990, 400, 2000, role="text", text="cut", parent_id=1),
            node(3, 100, 500, 400, 501, role="text", text="hidden"),
        ]
        assert run(CheckKind.MIN_TEXT_SIZE, nodes) == []


# -- button size ----------------------------------------------------------------------------


class TestButtonSize:
    def test_out_of_range_flagged(self):
        nodes = [
            node(1, 100, 100, 500, 148, role="button", text="ok"),
            node(2, 100, 300, 500, 340, role="button", text="short"),
            node(3, 100, 500, 500, 570, role="button", text="tall"),
        ]
        v = run(CheckKind.BUTTON_SIZE, nodes, min_height_dp=48, max_height_dp=56)
        assert sorted(x.element_key for x in v) == ["button||short", "button||tall"]
        assert any("40dp" in x.title for x in v)

    def test_missing_params_skips_rule(self):
        assert run(CheckKind.BUTTON_SIZE, [node(1, 100, 100, 500, 110, role="button")]) == []


# -- robustness ----------------------------------------------------------------------------


class TestRunChecks:
    def test_bad_params_skip_only_that_rule(self):
        n = node(1, 100, 500, 130, 530, clickable=True)
        rules = [
            rule(CheckKind.MIN_TOUCH_TARGET, min_dp="lots"),
            rule(CheckKind.PALETTE, colors="red"),
            rule(CheckKind.SPACING_GRID, grid_dp=0),
            rule(CheckKind.BUTTON_SIZE, min_height_dp=[1]),
            rule(CheckKind.OVERLAP, min_overlap_px=None),
            DesignRule(id="OK", title="t", check=CheckKind.MISSING_LABEL),
        ]
        v = run_checks(ctx([n], white()), rules)
        assert [x.rule_id for x in v] == ["OK"]

    def test_unknown_params_ignored(self):
        n = node(1, 100, 500, 130, 530, clickable=True)
        assert len(run(CheckKind.MIN_TOUCH_TARGET, [n], foo="bar")) == 1

    def test_model_jank_and_disabled_rules_not_run(self):
        n = node(1, 100, 500, 130, 530, clickable=True)
        rules = [
            DesignRule(id="M", title="t", check=CheckKind.MODEL),
            DesignRule(id="J", title="t", check=CheckKind.JANK),
            DesignRule(id="D", title="t", check=CheckKind.MIN_TOUCH_TARGET, enabled=False),
        ]
        assert run_checks(ctx([n]), rules) == []

    def test_builtin_rules_shape(self):
        ids = [r.id for r in BUILTIN_RULES]
        assert all(i.startswith("BASE-") for i in ids) and len(set(ids)) == len(ids)
        kinds = {r.check for r in BUILTIN_RULES}
        assert {CheckKind.MIN_TOUCH_TARGET, CheckKind.TEXT_CONTRAST, CheckKind.JANK} <= kinds

    def test_builtin_rules_run_clean_on_good_screen(self):
        img = white()
        draw_text(img, (60, 210), "Settings", (20, 20, 20))
        nodes = [
            node(1, 48, 200, 600, 264, role="text", text="Settings"),
            node(2, 48, 400, 1032, 520, role="button", text="Save", clickable=True),
        ]
        ImageDraw.Draw(img).rectangle((48, 400, 1032, 520), fill=(26, 115, 232))
        draw_text(img, (480, 440), "Save", (255, 255, 255))
        assert run_checks(ctx(nodes, img), BUILTIN_RULES) == []

    def test_performance_full_screen(self):
        img = white()
        d = ImageDraw.Draw(img)
        nodes = []
        for i in range(80):
            top = 40 + i * 29
            d.rectangle((0, top, W, top + 28), fill=(240, 240, 240) if i % 2 else (255, 255, 255))
            draw_text(img, (20, top + 2), f"Row number {i} with some text", (170, 170, 170), size=20)
            nodes.append(node(i + 1, 0, top, W, top + 28, role="text", text=f"Row number {i} with some text", clickable=True))
        c = ctx(nodes, img, dpi=420)
        start = time.perf_counter()
        v = run_checks(c, BUILTIN_RULES)
        assert time.perf_counter() - start < 1.0
        assert sum(x.rule_id == "BASE-CONTRAST-01" for x in v) == 80  # exercised the slow path


# -- jank ------------------------------------------------------------------------------------


class TestJank:
    R = DesignRule(id="J", title="t", check=CheckKind.JANK, severity=Severity.HIGH, params={"max_jank_ratio": 0.1, "max_p90_ms": 32})

    def test_janky(self):
        v = check_jank(FrameStats(total_frames=60, janky_frames=15, p90_ms=20), self.R)
        assert v is not None and v.severity == Severity.HIGH and "25%" in v.title and v.bbox is None

    def test_slow_p90(self):
        v = check_jank(FrameStats(total_frames=60, janky_frames=1, p90_ms=48), self.R)
        assert v is not None and "48ms" in v.title

    def test_smooth(self):
        assert check_jank(FrameStats(total_frames=60, janky_frames=2, p90_ms=14), self.R) is None

    def test_too_few_frames(self):
        assert check_jank(FrameStats(total_frames=4, janky_frames=4, p90_ms=90), self.R) is None

    def test_bad_params(self):
        bad = DesignRule(id="J", title="t", check=CheckKind.JANK, params={"max_jank_ratio": "x"})
        assert check_jank(FrameStats(total_frames=60, janky_frames=60), bad) is None
