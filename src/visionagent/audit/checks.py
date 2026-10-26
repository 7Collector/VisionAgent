"""Deterministic design-rule checks on one screen: (UiTree, screenshot).

Every checker here is tuned for precision over recall -- a finding an
enterprise QA lead has to dismiss as noise costs more trust than a real issue
the checker misses. Where a measurement is ambiguous (clipped by a scroll
container, a region that looks like a photo, a button with no visible fill)
the element is skipped rather than guessed at.

Params each CheckKind understands (unknown keys are ignored, missing keys
fall back to the default; a param that can't be parsed skips that rule):

  MIN_TOUCH_TARGET  min_dp (48)
  TEXT_CONTRAST     min_ratio (4.5), large_min_ratio (3.0)
  TEXT_TRUNCATION   --
  OVERLAP           min_overlap_px (4)
  OFFSCREEN         --
  MISSING_LABEL     --
  PALETTE           colors ["#RRGGBB", ...] (required), tolerance (24), roles (["button"])
  SPACING_GRID      grid_dp (8), roles (["button", "card", "text-field", "chip"])
  MIN_TEXT_SIZE     min_dp (12)
  BUTTON_SIZE       min_height_dp, max_height_dp (at least one required), roles (["button"])
  JANK              max_jank_ratio (0.1), max_p90_ms (32), min_frames (10) -- via check_jank()

Colour measurements sample the screenshot in C (PIL getcolors on a
nearest-neighbour-subsampled crop, so exact colours survive) and cluster the
resulting colour histogram in Python, which keeps a full 1080x2400 screen
with ~80 nodes well under a second.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from PIL import Image, ImageChops

from visionagent.audit.models import CheckKind, DesignRule
from visionagent.core.diagnostics import FrameStats
from visionagent.core.models import Rect, Severity, UiNode, UiTree

log = logging.getLogger(__name__)

RGB = tuple[int, int, int]


@dataclass
class CheckContext:
    tree: UiTree
    image: Image.Image | None  # RGB, same pixel space as tree bounds
    density_dpi: int
    screen_w: int
    screen_h: int


@dataclass
class Violation:
    rule_id: str
    severity: Severity
    title: str
    detail: str
    bbox: Rect | None
    element_key: str  # f"{role}|{resource_id}|{label[:40]}"
    # Structured measurements for grouping/impact ranking (audit/grouping.py,
    # audit/impact.py). Always carries "check" (the CheckKind value) and
    # "role" when the violation is about one element; see each checker.
    metrics: dict[str, Any] = field(default_factory=dict)


BUILTIN_RULES: list[DesignRule] = [
    DesignRule(
        id="BASE-TOUCH-01",
        title="Touch targets are at least 48x48dp",
        description="Interactive elements should be at least 48x48dp so they can be tapped "
        "reliably (Android accessibility guidelines / Material).",
        severity=Severity.MEDIUM,
        check=CheckKind.MIN_TOUCH_TARGET,
        params={"min_dp": 48},
    ),
    DesignRule(
        id="BASE-CONTRAST-01",
        title="Text contrast meets WCAG AA",
        description="Text should have a contrast ratio of at least 4.5:1 against its "
        "background (3:1 for large text), per WCAG 2.x AA.",
        severity=Severity.MEDIUM,
        check=CheckKind.TEXT_CONTRAST,
        params={"min_ratio": 4.5, "large_min_ratio": 3.0},
    ),
    DesignRule(
        id="BASE-TRUNC-01",
        title="Text is not truncated",
        description="Visible text should not be cut off with an ellipsis.",
        severity=Severity.LOW,
        check=CheckKind.TEXT_TRUNCATION,
    ),
    DesignRule(
        id="BASE-OVERLAP-01",
        title="Elements do not overlap",
        description="Text and interactive elements laid out side by side should not overlap.",
        severity=Severity.HIGH,
        check=CheckKind.OVERLAP,
        params={"min_overlap_px": 4},
    ),
    DesignRule(
        id="BASE-OFFSCREEN-01",
        title="Elements fit horizontally on screen",
        description="Text and interactive elements should not extend past the left or right "
        "screen edge unless they are inside a horizontally scrolling container.",
        severity=Severity.HIGH,
        check=CheckKind.OFFSCREEN,
    ),
    DesignRule(
        id="BASE-LABEL-01",
        title="Interactive elements have an accessibility label",
        description="Clickable elements without visible text need a content description so "
        "screen-reader users know what they do.",
        severity=Severity.MEDIUM,
        check=CheckKind.MISSING_LABEL,
    ),
    DesignRule(
        id="BASE-TEXTSIZE-01",
        title="Text is at least ~11sp",
        description="Body text smaller than about 11sp is hard to read on a phone.",
        severity=Severity.LOW,
        check=CheckKind.MIN_TEXT_SIZE,
        params={"min_dp": 11},
    ),
    DesignRule(
        id="BASE-JANK-01",
        title="Transitions render smoothly",
        description="At most 10% of frames in a transition should be janky, and the 90th "
        "percentile frame time should stay under 32ms.",
        severity=Severity.MEDIUM,
        check=CheckKind.JANK,
        params={"max_jank_ratio": 0.1, "max_p90_ms": 32},
    ),
]


# -- small helpers --------------------------------------------------------------

INTERACTIVE_ROLES = frozenset(
    {"button", "image-button", "checkbox", "radio", "switch", "tab", "chip"}
)
_TEXT_ROLES_FOR_CONTRAST = frozenset(
    {"text", "button", "chip", "tab", "checkbox", "radio", "switch"}
)
_ROLE_NAMES = {
    "button": "Button",
    "image-button": "Icon button",
    "image": "Image",
    "text": "Text",
    "text-field": "Text field",
    "checkbox": "Checkbox",
    "radio": "Radio button",
    "switch": "Switch",
    "tab": "Tab",
    "chip": "Chip",
    "card": "Card",
    "list": "List",
    "select": "Dropdown",
    "slider": "Slider",
    "toolbar": "Toolbar",
}


def px_to_dp(px: float, dpi: int) -> float:
    return px * 160.0 / (dpi if dpi and dpi > 0 else 160)


def node_label(node: UiNode) -> str:
    return (node.text or node.content_desc or "").strip()


def element_key(node: UiNode) -> str:
    return f"{node.role}|{node.resource_id}|{node_label(node)[:40]}"


def describe(node: UiNode) -> str:
    """Human-readable element reference: 'Button "Sign in" (id: login_btn)'."""
    name = _ROLE_NAMES.get(node.role, node.role.capitalize() or "Element")
    label = node_label(node).replace("\n", " ")
    parts = [name]
    if label:
        parts.append(f'"{label[:40]}{"…" if len(label) > 40 else ""}"')
    rid = node.resource_id.rsplit("/", 1)[-1] if node.resource_id else ""
    if rid:
        parts.append(f"(id: {rid})")
    return " ".join(parts)


def _where(r: Rect) -> str:
    return f"at [{r.left},{r.top}]-[{r.right},{r.bottom}]px"


def _w(r: Rect) -> int:
    return r.right - r.left


def _h(r: Rect) -> int:
    return r.bottom - r.top


def _fmt(v: float) -> str:
    return f"{v:.0f}" if abs(v - round(v)) < 0.05 else f"{v:.1f}"


class TreeIndex:
    """Index over a UiTree: id lookup, ancestor chains, children."""

    def __init__(self, tree: UiTree) -> None:
        self.nodes = tree.nodes
        self.by_id = {n.element_id: n for n in tree.nodes}
        self.children: dict[int, list[UiNode]] = {}
        for n in tree.nodes:
            if n.parent_id is not None:
                self.children.setdefault(n.parent_id, []).append(n)

    def ancestors(self, node: UiNode) -> list[UiNode]:
        out: list[UiNode] = []
        seen = {node.element_id}
        pid = node.parent_id
        while pid is not None and pid not in seen and pid in self.by_id:
            seen.add(pid)
            parent = self.by_id[pid]
            out.append(parent)
            pid = parent.parent_id
        return out

    def descendants(self, node: UiNode) -> list[UiNode]:
        out: list[UiNode] = []
        stack = list(self.children.get(node.element_id, []))
        seen = {node.element_id}
        while stack:
            n = stack.pop()
            if n.element_id in seen:
                continue
            seen.add(n.element_id)
            out.append(n)
            stack.extend(self.children.get(n.element_id, []))
        return out

    def is_ancestor(self, a: UiNode, b: UiNode) -> bool:
        return any(x.element_id == a.element_id for x in self.ancestors(b))

    def scroll_container(self, node: UiNode) -> int | None:
        for a in self.ancestors(node):
            if a.scrollable:
                return a.element_id
        return None


def _on_screen(r: Rect, ctx: CheckContext) -> bool:
    return (
        _w(r) > 0
        and _h(r) > 0
        and r.right > 0
        and r.bottom > 0
        and r.left < ctx.screen_w
        and r.top < ctx.screen_h
    )


def clipped_edges(node: UiNode, idx: TreeIndex, ctx: CheckContext, slack: int = 1) -> set[str]:
    """Edges on which this node's bounds sit on the screen edge or on a
    scrolling ancestor's edge -- i.e. where uiautomator may have clipped it
    to its visible part, so its measured size isn't its real size."""
    b = node.bounds
    edges: set[str] = set()
    frames = [Rect(left=0, top=0, right=ctx.screen_w, bottom=ctx.screen_h)]
    frames += [a.bounds for a in idx.ancestors(node) if a.scrollable]
    for f in frames:
        if b.left <= f.left + slack:
            edges.add("left")
        if b.right >= f.right - slack:
            edges.add("right")
        if b.top <= f.top + slack:
            edges.add("top")
        if b.bottom >= f.bottom - slack:
            edges.add("bottom")
    return edges


def _parse_roles(params: dict, default: list[str]) -> frozenset[str]:
    roles = params.get("roles", default)
    if isinstance(roles, str):
        roles = [roles]
    if not isinstance(roles, (list, tuple)) or not all(isinstance(r, str) for r in roles):
        raise TypeError(f"roles must be a list of strings, got {roles!r}")
    return frozenset(roles)


def _num(params: dict, key: str, default: float | None) -> float | None:
    raw = params.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise TypeError(f"{key} must be a number")
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"{key} must be finite")
    return value


# -- colour measurement -------------------------------------------------------------

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
_MAX_SAMPLE_PX = 20_000


def parse_hex(s: str) -> RGB:
    m = _HEX_RE.match(s.strip()) if isinstance(s, str) else None
    if not m:
        raise ValueError(f"not a #RRGGBB colour: {s!r}")
    v = m.group(1)
    return (int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16))


def to_hex(c: RGB) -> str:
    return "#{:02X}{:02X}{:02X}".format(*c)


def color_distance(a: RGB, b: RGB) -> float:
    """'Redmean' perceptually weighted RGB distance, scaled so a neutral
    (equal per-channel) shift reads the same as plain Euclidean RGB distance
    -- so a tolerance of 24 means roughly what a designer expects."""
    rmean = (a[0] + b[0]) / 2
    dr, dg, db = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    d2 = (2 + rmean / 256) * dr * dr + 4 * dg * dg + (2 + (255 - rmean) / 256) * db * db
    return math.sqrt(d2 / 3)


def _lin(c: float) -> float:
    c /= 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def relative_luminance(c: RGB) -> float:
    return 0.2126 * _lin(c[0]) + 0.7152 * _lin(c[1]) + 0.0722 * _lin(c[2])


def contrast_ratio(a: RGB, b: RGB) -> float:
    la, lb = relative_luminance(a), relative_luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


@dataclass
class ColorCluster:
    color: RGB
    share: float  # fraction of sampled pixels


def _sample(image: Image.Image, box: tuple[int, int, int, int]) -> Image.Image | None:
    l, t, r, b = box
    l, t = max(0, l), max(0, t)
    r, b = min(image.width, r), min(image.height, b)
    if r - l < 4 or b - t < 4:
        return None
    crop = image.crop((l, t, r, b))
    if crop.mode != "RGB":
        crop = crop.convert("RGB")
    n = crop.width * crop.height
    if n > _MAX_SAMPLE_PX:
        s = math.sqrt(_MAX_SAMPLE_PX / n)
        # NEAREST = stride sampling: keeps exact colours (no blending), so
        # thin text strokes are still sampled in proportion.
        crop = crop.resize(
            (max(1, int(crop.width * s)), max(1, int(crop.height * s))), Image.NEAREST
        )
    return crop


def dominant_colors(
    image: Image.Image,
    rect: Rect,
    *,
    inset_frac: float = 0.0,
    tolerance: float = 24.0,
    max_colors: int = 600,
) -> tuple[list[ColorCluster], float] | None:
    """Clusters the colours inside `rect` (optionally inset by a fraction of
    each side) greedily by `tolerance`. Returns (clusters sorted by share
    desc, coverage) where coverage is the fraction of pixels covered by the
    `max_colors` most common exact colours -- a low coverage means a photo,
    gradient or heavy noise. None if the region is too small to measure."""
    dx = int(_w(rect) * inset_frac)
    dy = int(_h(rect) * inset_frac)
    crop = _sample(image, (rect.left + dx, rect.top + dy, rect.right - dx, rect.bottom - dy))
    if crop is None:
        return None
    total = crop.width * crop.height
    colors = crop.getcolors(total) or []
    colors.sort(key=lambda c: c[0], reverse=True)
    top = colors[:max_colors]
    covered = sum(c for c, _ in top)
    clusters = _cluster([(rgb, count) for count, rgb in top], tolerance)
    out = [
        ColorCluster(
            color=(round(cl[1] / cl[0]), round(cl[2] / cl[0]), round(cl[3] / cl[0])),
            share=cl[0] / total,
        )
        for cl in clusters
    ]
    out.sort(key=lambda c: c.share, reverse=True)
    return out, covered / total


def fill_color(image: Image.Image, rect: Rect, *, tolerance: float = 24.0) -> RGB | None:
    """The visible fill of a solid surface (button, chip, card): the dominant
    colour inside the bounds, inset 15% to stay clear of rounded corners and
    borders. None when there's no clear dominant colour (image, gradient) or
    when the 'fill' is the same as what surrounds the element (a transparent
    text/outlined button -- there's no fill to judge)."""
    res = dominant_colors(image, rect, inset_frac=0.15)
    if res is None:
        return None
    clusters, coverage = res
    if coverage < 0.85 or not clusters or clusters[0].share < 0.5:
        return None
    fill = clusters[0].color
    surround = _surround_color(image, rect)
    if surround is not None and color_distance(fill, surround) <= tolerance:
        return None
    return fill


def _surround_color(image: Image.Image, rect: Rect, margin: int = 6) -> RGB | None:
    """Dominant colour of a thin ring just outside `rect`."""
    counts: dict[RGB, int] = {}
    for box in (
        (rect.left, rect.top - margin, rect.right, rect.top),
        (rect.left, rect.bottom, rect.right, rect.bottom + margin),
        (rect.left - margin, rect.top, rect.left, rect.bottom),
        (rect.right, rect.top, rect.right + margin, rect.bottom),
    ):
        l, t = max(0, box[0]), max(0, box[1])
        r, b = min(image.width, box[2]), min(image.height, box[3])
        if r - l < 1 or b - t < 1:
            continue
        strip = image.crop((l, t, r, b))
        if strip.mode != "RGB":
            strip = strip.convert("RGB")
        for c, rgb in strip.getcolors(strip.width * strip.height) or []:
            counts[rgb] = counts.get(rgb, 0) + c
    if not counts:
        return None
    clusters = _cluster(sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:300], 24.0)
    best = max(clusters, key=lambda cl: cl[0])
    return (round(best[1] / best[0]), round(best[2] / best[0]), round(best[3] / best[0]))


def _cluster(colors: list[tuple[RGB, int]], tolerance: float) -> list[list[float]]:
    """Greedy clustering of (colour, count) pairs, most common first: each
    colour joins the first cluster whose seed is within `tolerance`.
    Returns [count, sum_r, sum_g, sum_b, seed_r, seed_g, seed_b] lists."""
    clusters: list[list[float]] = []
    for rgb, count in colors:
        for cl in clusters:
            if color_distance(rgb, (cl[4], cl[5], cl[6])) <= tolerance:
                cl[0] += count
                cl[1] += rgb[0] * count
                cl[2] += rgb[1] * count
                cl[3] += rgb[2] * count
                break
        else:
            clusters.append(
                [count, rgb[0] * count, rgb[1] * count, rgb[2] * count, rgb[0], rgb[1], rgb[2]]
            )
    return clusters


# -- the checkers ---------------------------------------------------------------------


def _check_min_touch_target(ctx: CheckContext, rule: DesignRule, idx: TreeIndex) -> list[Violation]:
    min_dp = _num(rule.params, "min_dp", 48.0)
    assert min_dp is not None
    dpi = ctx.density_dpi
    slack = 0.5  # px->dp rounding

    def is_candidate(n: UiNode) -> bool:
        return (
            n.clickable or n.long_clickable or n.checkable or n.role in INTERACTIVE_ROLES
        ) and n.enabled

    def meets(n: UiNode) -> bool:
        return (
            px_to_dp(_w(n.bounds), dpi) >= min_dp - slack
            and px_to_dp(_h(n.bounds), dpi) >= min_dp - slack
        )

    out: list[Violation] = []
    for n in idx.nodes:
        if not is_candidate(n) or not _on_screen(n.bounds, ctx):
            continue
        w_dp, h_dp = px_to_dp(_w(n.bounds), dpi), px_to_dp(_h(n.bounds), dpi)
        small_w, small_h = w_dp < min_dp - slack, h_dp < min_dp - slack
        if not (small_w or small_h):
            continue
        ancestors = idx.ancestors(n)
        # A clickable ancestor that is big enough is the real touch target
        # (small icon inside a tappable row). If an interactive ancestor is
        # itself too small, it's reported instead of this node.
        if any(is_candidate(a) for a in ancestors) or any(
            (a.clickable or a.long_clickable) and meets(a) for a in ancestors
        ):
            continue
        edges = clipped_edges(n, idx, ctx)
        if small_w and edges & {"left", "right"}:
            continue
        if small_h and edges & {"top", "bottom"}:
            continue
        min_s = _fmt(min_dp)
        out.append(
            Violation(
                rule_id=rule.id,
                severity=rule.severity,
                title=f"Touch target {w_dp:.0f}×{h_dp:.0f}dp is below {min_s}dp",
                detail=(
                    f"{describe(n)} {_where(n.bounds)} has a tappable area of "
                    f"{_fmt(w_dp)}×{_fmt(h_dp)}dp ({_w(n.bounds)}×{_h(n.bounds)}px at "
                    f"{dpi}dpi); the minimum is {min_s}×{min_s}dp. No enclosing tappable "
                    f"element is large enough to compensate."
                ),
                bbox=n.bounds,
                element_key=element_key(n),
                metrics={
                    "role": n.role,
                    "w_dp": round(w_dp, 1),
                    "h_dp": round(h_dp, 1),
                    "min_dp": min_dp,
                },
            )
        )
    return out


def _check_text_contrast(ctx: CheckContext, rule: DesignRule, idx: TreeIndex) -> list[Violation]:
    min_ratio = _num(rule.params, "min_ratio", 4.5)
    large_ratio = _num(rule.params, "large_min_ratio", 3.0)
    assert min_ratio is not None and large_ratio is not None
    if ctx.image is None:
        return []
    image = ctx.image if ctx.image.mode == "RGB" else ctx.image.convert("RGB")
    dpi = ctx.density_dpi
    out: list[Violation] = []
    for n in idx.nodes:
        if not n.text.strip() or n.role not in _TEXT_ROLES_FOR_CONTRAST or not n.enabled:
            continue
        if not _on_screen(n.bounds, ctx):
            continue
        # A container whose label lives in a child text node is measured via
        # the child, so the same text isn't reported twice.
        if any(d.text.strip() for d in idx.descendants(n)):
            continue
        if _w(n.bounds) < 8 or _h(n.bounds) < 8:
            continue
        res = dominant_colors(image, n.bounds, tolerance=20)
        if res is None:
            continue
        clusters, coverage = res
        # Photo / gradient / busy background: can't name one background colour.
        if coverage < 0.85 or clusters[0].share < 0.4:
            continue
        if sum(1 for c in clusters if c.share >= 0.05) > 4:
            continue
        bg = clusters[0].color
        # Re-measure inside the tight box around everything that isn't
        # background: text bounds are often far wider than the glyphs
        # (match_parent rows), which would drown the text colour out.
        ink = _ink_bbox(image, n.bounds, bg)
        if ink is None:
            continue
        res = dominant_colors(image, ink, tolerance=20)
        if res is None:
            continue
        ink_clusters, _ = res
        sample_px = _sample_count(ink)
        fg_candidates = [
            c
            for c in ink_clusters
            if c.share >= 0.02 and c.share * sample_px >= 12 and color_distance(c.color, bg) >= 20
        ]
        if not fg_candidates:
            continue
        # Antialiased edge pixels sit between the text colour and the
        # background, so the real text colour is the candidate with the
        # *highest* contrast -- picking it is also the lenient choice.
        fg = max(fg_candidates, key=lambda c: contrast_ratio(c.color, bg))
        ratio = contrast_ratio(fg.color, bg)
        if ratio >= min_ratio:
            continue
        ink_dp = px_to_dp(_ink_height_px(image, n.bounds, bg, fg.color), dpi)
        # WCAG "large text" is 18pt (~24 CSS px) regular. Glyph ink of an
        # 18sp line (ascender to descender) spans roughly 16-18dp, so a
        # contiguous ink run of >=16dp is treated as large. Erring towards
        # "large" uses the looser 3:1 threshold -- fewer, surer findings.
        large = ink_dp >= 16.0
        limit = large_ratio if large else min_ratio
        if ratio >= limit:
            continue
        out.append(
            Violation(
                rule_id=rule.id,
                severity=rule.severity,
                title=f"Text contrast {ratio:.1f}:1 is below {_fmt(limit)}:1",
                detail=(
                    f"{describe(n)} {_where(n.bounds)}: text colour ≈{to_hex(fg.color)} on "
                    f"background ≈{to_hex(bg)} measures {ratio:.2f}:1 (colours estimated from "
                    f"the screenshot). WCAG AA requires {_fmt(limit)}:1 for "
                    f"{'large' if large else 'normal-size'} text."
                ),
                bbox=n.bounds,
                element_key=element_key(n),
                metrics={
                    "role": n.role,
                    "ratio": round(ratio, 2),
                    "limit": limit,
                    "fg": to_hex(fg.color),
                    "bg": to_hex(bg),
                    "large": large,
                },
            )
        )
    return out


def _ink_bbox(image: Image.Image, rect: Rect, bg: RGB) -> Rect | None:
    """Tight box (in screen px) around the pixels inside `rect` that differ
    noticeably from `bg`, or None if nothing does."""
    l, t = max(0, rect.left), max(0, rect.top)
    r, b = min(image.width, rect.right), min(image.height, rect.bottom)
    if r - l < 1 or b - t < 1:
        return None
    crop = image.crop((l, t, r, b))
    diff = ImageChops.difference(crop, Image.new("RGB", crop.size, bg)).convert("L")
    box = diff.point(lambda v: 255 if v > 16 else 0).getbbox()
    if box is None:
        return None
    return Rect(left=l + box[0], top=t + box[1], right=l + box[2], bottom=t + box[3])


def _sample_count(r: Rect) -> int:
    return min(_w(r) * _h(r), _MAX_SAMPLE_PX)


def _ink_height_px(image: Image.Image, rect: Rect, bg: RGB, fg: RGB) -> int:
    """Height of the tallest contiguous run of rows containing text-coloured
    pixels -- a rough glyph height for one line of text."""
    l, t = max(0, rect.left), max(0, rect.top)
    r, b = min(image.width, rect.right), min(image.height, rect.bottom)
    if r - l < 1 or b - t < 1:
        return 0
    crop = image.crop((l, t, r, b))
    diff = ImageChops.difference(crop, Image.new("RGB", crop.size, bg)).convert("L")
    # Pixels closer to the text colour than to the background count as ink
    # (same luma weighting PIL uses for the "L" conversion above).
    d = [abs(x - y) for x, y in zip(fg, bg, strict=True)]
    thresh = max(1, int((0.299 * d[0] + 0.587 * d[1] + 0.114 * d[2]) / 2))
    mask = diff.point(lambda v: 255 if v > thresh else 0)
    best = run = 0
    for y in range(mask.height):
        if mask.crop((0, y, mask.width, y + 1)).getbbox() is not None:
            run += 1
            best = max(best, run)
        else:
            run = 0
    return best


_ELLIPSIS_RE = re.compile(r"(…|\.\.\.)\s*$")
_INTENTIONAL_ELLIPSIS_RE = re.compile(
    r"^\s*((read|see|show|view|load)\s+more|more|loading|please wait|"
    r"\w+ing(\s+\w+){0,2})\s*(…|\.\.\.)\s*$",
    re.IGNORECASE,
)


def _check_truncation(ctx: CheckContext, rule: DesignRule, idx: TreeIndex) -> list[Violation]:
    candidates: list[UiNode] = []
    for n in idx.nodes:
        text = n.text.strip()
        if not text or n.editable or n.role == "text-field" or not _on_screen(n.bounds, ctx):
            continue
        if not _ELLIPSIS_RE.search(text) or _INTENTIONAL_ELLIPSIS_RE.match(text):
            continue
        body = _ELLIPSIS_RE.sub("", text).strip()
        # A single short word + ellipsis is almost always a deliberate label
        # ("Search…", "Share…"), not a cut-off string.
        if len(body.split()) < 2 and len(body) < 12:
            continue
        candidates.append(n)
    # Three or more truncated nodes sharing a resource-id are a deliberate
    # ellipsized preview pattern (message/email list snippets), not a bug.
    per_id: dict[str, int] = {}
    for n in candidates:
        if n.resource_id:
            per_id[n.resource_id] = per_id.get(n.resource_id, 0) + 1
    out: list[Violation] = []
    for n in candidates:
        if n.resource_id and per_id[n.resource_id] >= 3:
            continue
        shown = n.text.strip().replace("\n", " ")
        out.append(
            Violation(
                rule_id=rule.id,
                severity=rule.severity,
                title="Text is truncated with an ellipsis",
                detail=(
                    f"{describe(n)} {_where(n.bounds)} is displayed as \"{shown[-60:]}\" -- "
                    f"the string is cut off and the full text is not visible."
                ),
                bbox=n.bounds,
                element_key=element_key(n),
            )
        )
    return out


def _check_overlap(ctx: CheckContext, rule: DesignRule, idx: TreeIndex) -> list[Violation]:
    min_px = _num(rule.params, "min_overlap_px", 4.0)
    assert min_px is not None
    screen_area = max(1, ctx.screen_w * ctx.screen_h)
    cands = [
        n
        for n in idx.nodes
        if (n.text.strip() or n.clickable or n.long_clickable or n.role in INTERACTIVE_ROLES)
        and not n.scrollable
        and _on_screen(n.bounds, ctx)
        and _w(n.bounds) * _h(n.bounds) < 0.6 * screen_area
    ]
    containers = {n.element_id: idx.scroll_container(n) for n in cands}
    out: list[Violation] = []
    for i, a in enumerate(cands):
        for b in cands[i + 1 :]:
            # Different layers (a FAB over a list, a list row sliding under a
            # sticky header) overlap by design.
            if containers[a.element_id] != containers[b.element_id]:
                continue
            ra, rb = a.bounds, b.bounds
            ix = min(ra.right, rb.right) - max(ra.left, rb.left)
            iy = min(ra.bottom, rb.bottom) - max(ra.top, rb.top)
            if ix < min_px or iy < min_px:
                continue
            # Full containment is deliberate layering (badge on an icon, a
            # clickable overlay on a label); collisions are partial overlaps.
            if _contains(ra, rb) or _contains(rb, ra):
                continue
            if idx.is_ancestor(a, b) or idx.is_ancestor(b, a):
                continue
            union = Rect(
                left=min(ra.left, rb.left),
                top=min(ra.top, rb.top),
                right=max(ra.right, rb.right),
                bottom=max(ra.bottom, rb.bottom),
            )
            ka, kb = sorted([element_key(a), element_key(b)])
            out.append(
                Violation(
                    rule_id=rule.id,
                    severity=rule.severity,
                    title=f"Elements overlap by {ix}×{iy}px",
                    detail=(
                        f"{describe(a)} {_where(ra)} and {describe(b)} {_where(rb)} overlap "
                        f"by {ix}×{iy}px ({_fmt(px_to_dp(ix, ctx.density_dpi))}×"
                        f"{_fmt(px_to_dp(iy, ctx.density_dpi))}dp); neither contains the "
                        f"other, so content is likely colliding."
                    ),
                    bbox=union,
                    element_key=f"{ka}+{kb}",
                )
            )
    return out


def _contains(outer: Rect, inner: Rect) -> bool:
    return (
        outer.left <= inner.left
        and outer.top <= inner.top
        and outer.right >= inner.right
        and outer.bottom >= inner.bottom
    )


_HSCROLL_CLASS_HINTS = ("Horizontal", "ViewPager", "Pager", "Carousel", "TabLayout")


def _check_offscreen(ctx: CheckContext, rule: DesignRule, idx: TreeIndex) -> list[Violation]:
    out: list[Violation] = []
    one_dp_px = max(1.0, ctx.density_dpi / 160)
    for n in idx.nodes:
        if not (n.text.strip() or n.clickable or n.long_clickable or n.role in INTERACTIVE_ROLES):
            continue
        b = n.bounds
        if _w(b) <= 0 or _h(b) <= 0:
            continue
        # Entirely off screen = a hidden pager page / drawer, not an overflow.
        if b.right <= 0 or b.left >= ctx.screen_w:
            continue
        over_left = -b.left
        over_right = b.right - ctx.screen_w
        if over_left < one_dp_px and over_right < one_dp_px:
            continue
        if any(
            a.scrollable
            and (a.content_left or a.content_right or any(h in a.class_name for h in _HSCROLL_CLASS_HINTS))
            for a in idx.ancestors(n)
        ):
            continue
        if n.scrollable:
            continue
        sides = []
        if over_left >= one_dp_px:
            sides.append(f"{over_left}px past the left edge")
        if over_right >= one_dp_px:
            sides.append(f"{over_right}px past the right edge")
        out.append(
            Violation(
                rule_id=rule.id,
                severity=rule.severity,
                title="Element extends past the screen edge",
                detail=(
                    f"{describe(n)} {_where(b)} extends {' and '.join(sides)} "
                    f"(screen is {ctx.screen_w}px wide) and is not inside a horizontally "
                    f"scrolling container, so part of it cannot be seen or reached."
                ),
                bbox=Rect(
                    left=max(0, b.left),
                    top=max(0, b.top),
                    right=min(ctx.screen_w, b.right),
                    bottom=min(ctx.screen_h, b.bottom),
                ),
                element_key=element_key(n),
            )
        )
    return out


_LABEL_EXEMPT_ROLES = frozenset({"text-field", "list", "switch", "checkbox", "radio", "slider"})


def _check_missing_label(ctx: CheckContext, rule: DesignRule, idx: TreeIndex) -> list[Violation]:
    screen_area = max(1, ctx.screen_w * ctx.screen_h)
    out: list[Violation] = []
    for n in idx.nodes:
        if not (n.clickable or n.long_clickable) or not n.enabled or n.scrollable:
            continue
        # Switches/checkboxes are normally labelled by an adjacent text
        # (labelFor); text fields by their hint -- both too noisy to judge here.
        if n.role in _LABEL_EXEMPT_ROLES or n.editable:
            continue
        if not _on_screen(n.bounds, ctx) or _w(n.bounds) * _h(n.bounds) >= 0.5 * screen_area:
            continue  # full-screen scrims / dismiss overlays
        if node_label(n) or any(node_label(d) for d in idx.descendants(n)):
            continue
        out.append(
            Violation(
                rule_id=rule.id,
                severity=rule.severity,
                title=f"{_ROLE_NAMES.get(n.role, 'Element')} has no accessibility label",
                detail=(
                    f"{describe(n)} {_where(n.bounds)} is tappable but has no text and no "
                    f"content description (on itself or any child), so a screen reader "
                    f"announces it only as \"button\"/\"unlabelled\"."
                ),
                bbox=n.bounds,
                element_key=element_key(n),
            )
        )
    return out


def _check_palette(ctx: CheckContext, rule: DesignRule, idx: TreeIndex) -> list[Violation]:
    raw_colors = rule.params.get("colors")
    if not isinstance(raw_colors, (list, tuple)) or not raw_colors:
        raise ValueError("palette rule needs a non-empty 'colors' list")
    palette = [parse_hex(c) for c in raw_colors]
    tolerance = _num(rule.params, "tolerance", 24.0)
    assert tolerance is not None
    roles = _parse_roles(rule.params, ["button"])
    if ctx.image is None:
        return []
    image = ctx.image if ctx.image.mode == "RGB" else ctx.image.convert("RGB")
    out: list[Violation] = []
    for n in idx.nodes:
        if n.role not in roles or not n.enabled or not _on_screen(n.bounds, ctx):
            continue
        fill = fill_color(image, n.bounds)
        if fill is None:
            continue
        nearest = min(palette, key=lambda p: color_distance(fill, p))
        dist = color_distance(fill, nearest)
        if dist <= tolerance:
            continue
        out.append(
            Violation(
                rule_id=rule.id,
                severity=rule.severity,
                title=f"{_ROLE_NAMES.get(n.role, n.role)} colour {to_hex(fill)} is not in the palette",
                detail=(
                    f"{describe(n)} {_where(n.bounds)} has a fill of ≈{to_hex(fill)} (estimated "
                    f"from the screenshot). The closest palette colour is {to_hex(nearest)}, "
                    f"a distance of {dist:.0f} (tolerance {_fmt(tolerance)}). Palette: "
                    f"{', '.join(to_hex(p) for p in palette)}."
                ),
                bbox=n.bounds,
                element_key=element_key(n),
            )
        )
    return out


def _check_spacing_grid(ctx: CheckContext, rule: DesignRule, idx: TreeIndex) -> list[Violation]:
    grid = _num(rule.params, "grid_dp", 8.0)
    assert grid is not None
    if grid <= 0:
        raise ValueError("grid_dp must be positive")
    roles = _parse_roles(rule.params, ["button", "card", "text-field", "chip"])
    dpi = ctx.density_dpi
    screen_w_dp = px_to_dp(ctx.screen_w, dpi)

    def off(v: float) -> float:
        r = v % grid
        return min(r, grid - r)

    offenders: list[tuple[float, UiNode, list[str]]] = []
    for n in idx.nodes:
        if n.role not in roles or not _on_screen(n.bounds, ctx):
            continue
        edges = clipped_edges(n, idx, ctx)
        b = n.bounds
        left_dp = px_to_dp(b.left, dpi)
        right_margin_dp = screen_w_dp - px_to_dp(b.right, dpi)
        # Element stretched between symmetric margins: its width is the
        # screen width minus margins, which no layout can keep on-grid --
        # judge the margin instead.
        stretched = abs(left_dp - right_margin_dp) <= 1.0 and _w(b) > ctx.screen_w * 0.5
        measures: list[tuple[str, float]] = []
        if not (edges & {"top", "bottom"}):
            measures.append(("height", px_to_dp(_h(b), dpi)))
        if not stretched and not (edges & {"left", "right"}):
            measures.append(("width", px_to_dp(_w(b), dpi)))
        if b.left > 0:
            measures.append(("left margin", left_dp))
        # `top` is deliberately not checked: it moves with scroll position
        # and the device's status-bar height, so it's noise, not a defect.
        bad = [(name, v, off(v)) for name, v in measures if off(v) > 1.0]
        if bad:
            offenders.append(
                (
                    max(d for _, _, d in bad),
                    n,
                    [f"{name} {_fmt(v)}dp" for name, v, _ in bad],
                )
            )
    if not offenders:
        return []
    offenders.sort(key=lambda o: (-o[0], o[1].element_id))
    worst = offenders[:5]
    lines = "; ".join(f"{describe(n)}: {', '.join(m)}" for _, n, m in worst)
    more = f" (+{len(offenders) - len(worst)} more)" if len(offenders) > len(worst) else ""
    first = worst[0][1]
    return [
        Violation(
            rule_id=rule.id,
            severity=rule.severity,
            title=f"{len(offenders)} element(s) off the {_fmt(grid)}dp grid",
            detail=(
                f"Sizes/margins should be multiples of {_fmt(grid)}dp (±1dp). Worst offenders: "
                f"{lines}{more}."
            ),
            bbox=first.bounds,
            element_key=f"grid|{rule.id}|screen",
        )
    ]


def _check_min_text_size(ctx: CheckContext, rule: DesignRule, idx: TreeIndex) -> list[Violation]:
    min_dp = _num(rule.params, "min_dp", 12.0)
    assert min_dp is not None
    dpi = ctx.density_dpi
    # A single line of Android text is ~1.17x its text size tall (Roboto line
    # height incl. font padding), so a line box under min*1.15 means text
    # smaller than ~min. Padding or wrapping only make the box taller (the
    # estimate errs large -> fewer findings); only clipping makes it shorter,
    # so clipped nodes are skipped.
    limit = min_dp * 1.15
    out: list[Violation] = []
    for n in idx.nodes:
        text = n.text.strip()
        if n.role != "text" or not text or "\n" in text or not _on_screen(n.bounds, ctx):
            continue
        if _h(n.bounds) <= 2:
            continue  # collapsed/hidden view, not a sizing decision
        if clipped_edges(n, idx, ctx) & {"top", "bottom"}:
            continue
        h_dp = px_to_dp(_h(n.bounds), dpi)
        if h_dp >= limit:
            continue
        approx_sp = h_dp / 1.17
        out.append(
            Violation(
                rule_id=rule.id,
                severity=rule.severity,
                title=f"Text is approx. {_fmt(approx_sp)}sp, below {_fmt(min_dp)}sp",
                detail=(
                    f"{describe(n)} {_where(n.bounds)} is a single line {_fmt(h_dp)}dp tall, "
                    f"which suggests a text size of approx. {_fmt(approx_sp)}sp (estimated from "
                    f"the line height, not read from the app); the minimum is {_fmt(min_dp)}sp."
                ),
                bbox=n.bounds,
                element_key=element_key(n),
            )
        )
    return out


def _check_button_size(ctx: CheckContext, rule: DesignRule, idx: TreeIndex) -> list[Violation]:
    lo = _num(rule.params, "min_height_dp", None)
    hi = _num(rule.params, "max_height_dp", None)
    if lo is None and hi is None:
        raise ValueError("button_size needs min_height_dp and/or max_height_dp")
    roles = _parse_roles(rule.params, ["button"])
    dpi = ctx.density_dpi
    out: list[Violation] = []
    for n in idx.nodes:
        if n.role not in roles or not _on_screen(n.bounds, ctx):
            continue
        if clipped_edges(n, idx, ctx) & {"top", "bottom"}:
            continue
        h_dp = px_to_dp(_h(n.bounds), dpi)
        too_small = lo is not None and h_dp < lo - 1.0
        too_big = hi is not None and h_dp > hi + 1.0
        if not (too_small or too_big):
            continue
        if lo is not None and hi is not None:
            expected = f"{_fmt(lo)}dp" if lo == hi else f"{_fmt(lo)}–{_fmt(hi)}dp"
        elif lo is not None:
            expected = f"at least {_fmt(lo)}dp"
        else:
            expected = f"at most {_fmt(hi)}dp"  # type: ignore[arg-type]
        name = _ROLE_NAMES.get(n.role, n.role)
        out.append(
            Violation(
                rule_id=rule.id,
                severity=rule.severity,
                title=f"{name} height {_fmt(h_dp)}dp (expected {expected})",
                detail=(
                    f"{describe(n)} {_where(n.bounds)} is {_fmt(h_dp)}dp tall; this rule expects "
                    f"{expected} (±1dp)."
                ),
                bbox=n.bounds,
                element_key=element_key(n),
            )
        )
    return out


_CHECKERS: dict[CheckKind, Callable[[CheckContext, DesignRule, TreeIndex], list[Violation]]] = {
    CheckKind.MIN_TOUCH_TARGET: _check_min_touch_target,
    CheckKind.TEXT_CONTRAST: _check_text_contrast,
    CheckKind.TEXT_TRUNCATION: _check_truncation,
    CheckKind.OVERLAP: _check_overlap,
    CheckKind.OFFSCREEN: _check_offscreen,
    CheckKind.MISSING_LABEL: _check_missing_label,
    CheckKind.PALETTE: _check_palette,
    CheckKind.SPACING_GRID: _check_spacing_grid,
    CheckKind.MIN_TEXT_SIZE: _check_min_text_size,
    CheckKind.BUTTON_SIZE: _check_button_size,
}


def run_checks(ctx: CheckContext, rules: list[DesignRule]) -> list[Violation]:
    """Runs every enabled deterministic rule (not MODEL, not JANK) against
    one screen. A rule whose params can't be used is skipped and logged --
    one misconfigured rule never takes down the rest of the audit."""
    idx = TreeIndex(ctx.tree)
    out: list[Violation] = []
    for rule in rules:
        if not rule.enabled:
            continue
        checker = _CHECKERS.get(rule.check)
        if checker is None:
            continue
        try:
            found = checker(ctx, rule, idx)
        except Exception as exc:  # noqa: BLE001 -- isolate a bad rule
            log.warning("skipping rule %s (%s): %s", rule.id, rule.check.value, exc)
            continue
        for v in found:
            v.metrics.setdefault("check", rule.check.value)
            role = v.element_key.split("|", 1)[0] if "|" in v.element_key else ""
            if role and "+" not in v.element_key:
                v.metrics.setdefault("role", role)
        out.extend(found)
    return out


def check_jank(stats: FrameStats, rule: DesignRule) -> Violation | None:
    """Judges one transition's frame stats. Needs at least `min_frames`
    rendered frames (default 10) -- a handful of frames can't establish a
    jank rate. Returns None when it passes or the params are unusable."""
    try:
        max_ratio = _num(rule.params, "max_jank_ratio", 0.1)
        max_p90 = _num(rule.params, "max_p90_ms", 32.0)
        min_frames = _num(rule.params, "min_frames", 10.0)
    except (TypeError, ValueError) as exc:
        log.warning("skipping rule %s (jank): %s", rule.id, exc)
        return None
    assert max_ratio is not None and max_p90 is not None and min_frames is not None
    if stats.total_frames < min_frames:
        return None
    problems: list[str] = []
    ratio = stats.jank_ratio
    if ratio > max_ratio:
        problems.append(
            f"{stats.janky_frames} of {stats.total_frames} frames ({ratio:.0%}) were janky "
            f"(limit {max_ratio:.0%})"
        )
    if stats.p90_ms is not None and stats.p90_ms > max_p90:
        problems.append(
            f"90th-percentile frame time was {_fmt(stats.p90_ms)}ms (limit {_fmt(max_p90)}ms; "
            f"16.7ms is one frame at 60Hz)"
        )
    if not problems:
        return None
    if ratio > max_ratio:
        title = f"Janky transition: {ratio:.0%} of {stats.total_frames} frames dropped"
    else:
        title = f"Slow frames: p90 {_fmt(stats.p90_ms or 0)}ms exceeds {_fmt(max_p90)}ms"
    return Violation(
        rule_id=rule.id,
        severity=rule.severity,
        title=title,
        detail="During this transition " + "; ".join(problems) + ".",
        bbox=None,
        element_key="jank||",
        metrics={
            "check": CheckKind.JANK.value,
            "jank_ratio": round(ratio, 4),
            "max_jank_ratio": max_ratio,
            "p90_ms": stats.p90_ms,
            "max_p90_ms": max_p90,
        },
    )
