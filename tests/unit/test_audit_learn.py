from __future__ import annotations

from PIL import Image, ImageDraw

from visionagent.audit.checks import CheckContext, run_checks
from visionagent.audit.learn import learn_conventions
from visionagent.audit.models import CheckKind
from visionagent.core.models import Rect, UiNode, UiTree

W, H = 1080, 2400
BLUE = (26, 115, 232)
RED = (220, 40, 40)


def button(eid: int, label: str, top: int, height: int, *, left: int = 100, width: int = 400) -> UiNode:
    return UiNode(
        element_id=eid,
        class_name="android.widget.Button",
        role="button",
        clickable=True,
        text=label,
        bounds=Rect(left=left, top=top, right=left + width, bottom=top + height),
    )


def screen(specs: list[tuple[str, int, tuple[int, int, int]]]) -> tuple[UiTree, Image.Image]:
    """specs: (label, height_px, fill) -- one button per row."""
    img = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(img)
    nodes = []
    for i, (label, h, fill) in enumerate(specs):
        top = 200 + i * 150
        n = button(i + 1, label, top, h)
        d.rectangle((n.bounds.left, n.bounds.top, n.bounds.right - 1, n.bounds.bottom - 1), fill=fill)
        nodes.append(n)
    return UiTree(nodes=nodes), img


def app(n_screens: int, per_screen: int, odd: dict[tuple[int, int], tuple[int, tuple[int, int, int]]] | None = None):
    odd = odd or {}
    samples = []
    for s in range(n_screens):
        specs = []
        for b in range(per_screen):
            h, fill = odd.get((s, b), (48, BLUE))
            specs.append((f"Action {s}-{b}", h, fill))
        tree, img = screen(specs)
        samples.append((f"s{s:03d}", tree, img))
    return samples


class TestLearnConventions:
    def test_height_and_color_conventions_with_outliers(self):
        samples = app(5, 5, {(1, 2): (40, BLUE), (3, 0): (48, RED), (4, 4): (40, RED)})
        rules, outliers = learn_conventions(samples, 160)
        by_attr = {r.attribute: r for r in rules}
        assert [r.id for r in rules] == ["LRN-01", "LRN-02"]
        assert [r.attribute for r in rules] == ["height_dp", "fill_color"]

        h = by_attr["height_dp"]
        assert h.role == "button" and h.majority_value == "48dp"
        assert h.samples == 25 and h.outliers == 2 and h.support == 0.92
        assert h.suggested_rule.id == "LRN-01"
        assert h.suggested_rule.check == CheckKind.BUTTON_SIZE
        assert h.suggested_rule.params["min_height_dp"] == 48

        c = by_attr["fill_color"]
        assert c.majority_value == "#1A73E8" and c.outliers == 2
        assert c.suggested_rule.check == CheckKind.PALETTE
        assert c.suggested_rule.params["colors"] == ["#1A73E8"]

        h_out = [o for o in outliers if o.learned_rule_id == "LRN-01"]
        assert sorted(o.screen_id for o in h_out) == ["s001", "s004"]
        assert "40dp tall; 23 of 25 buttons in this app are 48dp" in h_out[0].detail
        assert h_out[0].element_key.startswith("button|")
        c_out = [o for o in outliers if o.learned_rule_id == "LRN-02"]
        assert {o.screen_id for o in c_out} == {"s003", "s004"}
        assert "#DC2828" in c_out[0].detail and "#1A73E8" in c_out[0].detail

    def test_unanimous_convention_has_no_outliers(self):
        rules, outliers = learn_conventions(app(2, 4), 160)
        assert {r.attribute for r in rules} == {"height_dp", "fill_color"}
        assert all(r.support == 1.0 and r.outliers == 0 for r in rules)
        assert outliers == []

    def test_min_samples_cutoff(self):
        rules, outliers = learn_conventions(app(1, 5), 160, min_samples=6)
        assert rules == [] and outliers == []

    def test_split_heights_no_rule_but_two_colour_palette(self):
        odd = {(0, b): (64, RED) for b in range(4)}
        rules, outliers = learn_conventions(app(2, 5, odd), 160)  # 6/10 vs 4/10
        assert [r.attribute for r in rules] == ["fill_color"]  # no height majority
        assert rules[0].majority_value == "#1A73E8,#DC2828"
        assert rules[0].suggested_rule.params["colors"] == ["#1A73E8", "#DC2828"]
        assert outliers == []

    def test_dedupes_same_element_per_screen(self):
        tree, img = screen([("Same", 48, BLUE)] * 8)
        rules, _ = learn_conventions([("s000", tree, img)], 160)
        assert rules == []  # 8 copies of one element are 1 sample
        rules, _ = learn_conventions([(f"s{i}", tree, img) for i in range(6)], 160)
        assert rules and rules[0].samples == 6

    def test_without_images_learns_only_geometry(self):
        samples = [(sid, tree, None) for sid, tree, _ in app(2, 4)]
        rules, _ = learn_conventions(samples, 160)
        assert [r.attribute for r in rules] == ["height_dp"]

    def test_density_conversion_and_tolerance(self):
        # 126px at 420dpi = 48dp; 130px = 49.5dp -> still within ±2dp
        samples = []
        for s in range(4):
            tree, img = screen([(f"b{s}-{i}", 130 if i == 0 else 126, BLUE) for i in range(2)])
            samples.append((f"s{s}", tree, img))
        rules, _ = learn_conventions(samples, 420)
        h = next(r for r in rules if r.attribute == "height_dp")
        assert h.majority_value == "48dp" and h.outliers == 0

    def test_margin_convention_for_wide_elements(self):
        samples = []
        for s in range(6):
            n = button(1, f"Wide {s}", 400, 48, left=16, width=W - 32)
            if s == 5:
                n = button(1, "Wide odd", 400, 48, left=40, width=W - 80)
            samples.append((f"s{s}", UiTree(nodes=[n]), Image.new("RGB", (W, H), (255, 255, 255))))
        rules, outliers = learn_conventions(samples, 160, min_support=0.8)
        m = next(r for r in rules if r.attribute == "h_margin_dp")
        assert m.majority_value == "16dp" and m.outliers == 1
        assert m.suggested_rule.check == CheckKind.MODEL
        assert any("40dp side margins" in o.detail for o in outliers)

    def test_suggested_rules_are_runnable(self):
        samples = app(5, 5, {(3, 0): (40, RED)})
        rules, _ = learn_conventions(samples, 160)
        tree, img = screen([("Odd one", 40, RED), ("Normal", 48, BLUE)])
        v = run_checks(
            CheckContext(tree=tree, image=img, density_dpi=160, screen_w=W, screen_h=H),
            [r.suggested_rule for r in rules],
        )
        assert sorted(x.rule_id for x in v) == ["LRN-01", "LRN-02"]
        assert all(x.element_key == "button||Odd one" for x in v)

    def test_deterministic(self):
        samples = app(5, 5, {(1, 2): (40, BLUE), (3, 0): (48, RED)})
        a = learn_conventions(samples, 160)
        b = learn_conventions(list(reversed(samples)), 160)
        assert [r.model_dump() for r in a[0]] == [r.model_dump() for r in b[0]]
