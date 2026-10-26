"""Infer an app's own design conventions from every screen it showed, and
flag the elements that break them.

Rather than judging an app against a generic rulebook, this asks "what does
this app usually do?" -- e.g. 23 of 25 buttons are 48dp tall -- and reports
the 2 that aren't. Each convention found becomes a LearnedRule carrying a
ready-to-adopt DesignRule, so a team can turn an observed habit into an
enforced rule with one click.

Attributes learned per role:

  height_dp    bucketed to the nearest 2dp; an element follows the
               convention when within ±2dp of the majority bucket. Not
               learned for cards (their height follows content).
  fill_color   the visible fill (see checks.fill_color: transparent/outlined
               elements and photo-like fills are excluded). A role may have
               up to three convention colours (primary/secondary/...), each
               covering >=15% of samples, together >= min_support.
  h_margin_dp  left/right margin of wide (>=70% of screen), horizontally
               centred elements, bucketed to 2dp; ±2dp tolerance. Needs the
               screenshot (for the true screen width).

Corner radius is deliberately not learned: estimating it from a JPEG of a
button with antialiased edges and shadows proved too unreliable to cite in a
finding.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from PIL import Image

from visionagent.audit.checks import (
    RGB,
    TreeIndex,
    clipped_edges,
    color_distance,
    describe,
    element_key,
    fill_color,
    px_to_dp,
    to_hex,
)
from visionagent.audit.checks import CheckContext as _Ctx
from visionagent.audit.models import CheckKind, DesignRule, LearnedRule
from visionagent.core.models import Rect, Severity, UiNode, UiTree

# Deterministic output order: roles, then attributes.
LEARN_ROLES = ("button", "image-button", "text-field", "chip", "tab", "card")
_HEIGHT_ROLES = frozenset({"button", "image-button", "text-field", "chip", "tab"})
_COLOR_ROLES = frozenset({"button", "chip", "card", "tab"})
_MARGIN_ROLES = frozenset({"button", "text-field", "card"})
_ATTRS = ("height_dp", "fill_color", "h_margin_dp")

_PLURAL = {
    "button": "buttons",
    "image-button": "icon buttons",
    "text-field": "text fields",
    "chip": "chips",
    "tab": "tabs",
    "card": "cards",
}
_SINGULAR = {
    "button": "Button",
    "image-button": "Icon button",
    "text-field": "Text field",
    "chip": "Chip",
    "tab": "Tab",
    "card": "Card",
}

_SIZE_TOLERANCE_DP = 2.0
_COLOR_TOLERANCE = 24.0
_MIN_COLOR_SHARE = 0.15
_MAX_CONVENTION_COLORS = 3


@dataclass
class LearnedOutlier:
    learned_rule_id: str
    screen_id: str
    bbox: Rect
    element_key: str
    detail: str  # "Button is 40dp tall; 23 of 25 buttons in this app are 48dp"


@dataclass
class _Sample:
    screen_id: str
    node: UiNode
    key: str
    value: float | RGB


@dataclass
class _Pending:
    role: str
    attribute: str
    description: str
    majority_value: str
    support: float
    samples: int
    outliers: list[tuple[_Sample, str]] = field(default_factory=list)  # (sample, detail)
    suggested: dict = field(default_factory=dict)  # DesignRule kwargs minus id


def _bucket2(v: float) -> int:
    return int(v / 2 + 0.5) * 2


def _collect(
    samples: list[tuple[str, UiTree, Image.Image | None]], density_dpi: int
) -> dict[tuple[str, str], list[_Sample]]:
    out: dict[tuple[str, str], list[_Sample]] = {}
    seen: set[tuple[str, str, str]] = set()
    for screen_id, tree, image in samples:
        if image is not None and image.mode != "RGB":
            image = image.convert("RGB")
        w = image.width if image is not None else max((n.bounds.right for n in tree.nodes), default=0)
        h = image.height if image is not None else max((n.bounds.bottom for n in tree.nodes), default=0)
        if w <= 0 or h <= 0:
            continue
        ctx = _Ctx(tree=tree, image=image, density_dpi=density_dpi, screen_w=w, screen_h=h)
        idx = TreeIndex(tree)
        for n in tree.nodes:
            if n.role not in LEARN_ROLES or not n.enabled:
                continue
            b = n.bounds
            if b.right - b.left <= 0 or b.bottom - b.top <= 0:
                continue
            if b.right <= 0 or b.bottom <= 0 or b.left >= w or b.top >= h:
                continue
            key = element_key(n)
            # The same element seen on the same screen many times counts once.
            if (screen_id, key, n.role) in seen:
                continue
            seen.add((screen_id, key, n.role))
            edges = clipped_edges(n, idx, ctx)
            if n.role in _HEIGHT_ROLES and not edges & {"top", "bottom"}:
                out.setdefault((n.role, "height_dp"), []).append(
                    _Sample(screen_id, n, key, px_to_dp(b.bottom - b.top, density_dpi))
                )
            if n.role in _COLOR_ROLES and image is not None:
                fill = fill_color(image, b)
                if fill is not None:
                    out.setdefault((n.role, "fill_color"), []).append(
                        _Sample(screen_id, n, key, fill)
                    )
            # Margins need the true screen width, which only the screenshot gives.
            if n.role in _MARGIN_ROLES and image is not None and (b.right - b.left) >= 0.7 * w:
                left = px_to_dp(max(0, b.left), density_dpi)
                right = px_to_dp(max(0, w - b.right), density_dpi)
                if abs(left - right) <= _SIZE_TOLERANCE_DP:
                    out.setdefault((n.role, "h_margin_dp"), []).append(
                        _Sample(screen_id, n, key, (left + right) / 2)
                    )
    return out


def _learn_numeric(
    role: str, attribute: str, ss: list[_Sample], min_support: float
) -> _Pending | None:
    values = [float(s.value) for s in ss]  # type: ignore[arg-type]
    buckets = Counter(_bucket2(v) for v in values)

    def window(b: int) -> int:
        return sum(1 for v in values if abs(v - b) <= _SIZE_TOLERANCE_DP)

    majority = min(buckets, key=lambda b: (-buckets[b], -window(b), b))
    followers = [s for s in ss if abs(float(s.value) - majority) <= _SIZE_TOLERANCE_DP]  # type: ignore[arg-type]
    support = len(followers) / len(ss)
    if support < min_support:
        return None
    n, k = len(ss), len(followers)
    plural, single = _PLURAL[role], _SINGULAR[role]
    if attribute == "height_dp":
        desc = f"{k} of {n} {plural} are {majority}dp tall"
        suggested = {
            "title": f"{single} height is {majority}dp",
            "description": f"Learned from the app: {desc}.",
            "severity": Severity.LOW,
            "check": CheckKind.BUTTON_SIZE,
            "params": {"min_height_dp": majority, "max_height_dp": majority, "roles": [role]},
        }

        def detail(s: _Sample) -> str:
            return (
                f"{describe(s.node)} is {float(s.value):.0f}dp tall; {k} of {n} {plural} in "  # type: ignore[arg-type]
                f"this app are {majority}dp."
            )
    else:
        desc = f"{k} of {n} wide {plural} have {majority}dp side margins"
        suggested = {
            "title": f"Wide {plural} have {majority}dp side margins",
            "description": (
                f"Learned from the app: {desc}. Full-width {plural} should be inset "
                f"{majority}dp from both screen edges."
            ),
            "severity": Severity.LOW,
            "check": CheckKind.MODEL,
            "params": {"margin_dp": majority, "roles": [role]},
        }

        def detail(s: _Sample) -> str:
            return (
                f"{describe(s.node)} has {float(s.value):.0f}dp side margins; {k} of {n} wide "  # type: ignore[arg-type]
                f"{plural} in this app use {majority}dp."
            )

    pending = _Pending(
        role=role,
        attribute=attribute,
        description=desc,
        majority_value=f"{majority}dp",
        support=support,
        samples=n,
        suggested=suggested,
    )
    follower_ids = {id(s) for s in followers}
    pending.outliers = [(s, detail(s)) for s in ss if id(s) not in follower_ids]
    return pending


def _learn_color(role: str, ss: list[_Sample], min_support: float) -> _Pending | None:
    # Greedy clustering, most common exact colours first, so cluster seeds
    # are real colours the app actually uses.
    counts = Counter(s.value for s in ss)  # type: ignore[misc]
    clusters: list[dict] = []
    for color, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        for cl in clusters:
            if color_distance(color, cl["seed"]) <= _COLOR_TOLERANCE:
                break
        else:
            clusters.append({"seed": color, "members": []})
    for s in ss:
        best = min(clusters, key=lambda cl: color_distance(s.value, cl["seed"]))  # type: ignore[arg-type]
        best["members"].append(s)
    for cl in clusters:
        ms = cl["members"]
        cl["mean"] = tuple(round(sum(m.value[i] for m in ms) / len(ms)) for i in range(3))
    clusters.sort(key=lambda cl: (-len(cl["members"]), cl["seed"]))
    n = len(ss)
    chosen = [cl for cl in clusters if len(cl["members"]) / n >= _MIN_COLOR_SHARE]
    chosen = chosen[:_MAX_CONVENTION_COLORS]
    covered = sum(len(cl["members"]) for cl in chosen)
    support = covered / n
    if not chosen or support < min_support:
        return None
    hexes = [to_hex(cl["mean"]) for cl in chosen]
    plural, single = _PLURAL[role], _SINGULAR[role]
    if len(chosen) == 1:
        desc = f"{covered} of {n} {plural} use the fill colour {hexes[0]}"
        uses = hexes[0]
    else:
        parts = ", ".join(f"{h} ({len(cl['members'])})" for h, cl in zip(hexes, chosen, strict=True))
        desc = f"{covered} of {n} {plural} use one of {len(chosen)} fill colours: {parts}"
        uses = " or ".join(hexes)
    pending = _Pending(
        role=role,
        attribute="fill_color",
        description=desc,
        majority_value=",".join(hexes),
        support=support,
        samples=n,
        suggested={
            "title": f"{single} fill colours: {', '.join(hexes)}",
            "description": f"Learned from the app: {desc}.",
            "severity": Severity.LOW,
            "check": CheckKind.PALETTE,
            "params": {"colors": hexes, "tolerance": _COLOR_TOLERANCE, "roles": [role]},
        },
    )
    chosen_ids = {id(cl) for cl in chosen}
    for cl in clusters:
        if id(cl) in chosen_ids:
            continue
        for s in cl["members"]:
            detail = (
                f"{describe(s.node)} has fill colour {to_hex(s.value)}; "  # type: ignore[arg-type]
                f"{covered} of {n} {plural} in this app use {uses}."
            )
            pending.outliers.append((s, detail))
    return pending


def learn_conventions(
    samples: list[tuple[str, UiTree, Image.Image | None]],
    density_dpi: int,
    *,
    min_support: float = 0.8,
    min_samples: int = 6,
) -> tuple[list[LearnedRule], list[LearnedOutlier]]:
    """Learns per-role conventions across all screens. A convention needs
    at least `min_samples` distinct elements (deduped by (screen_id,
    element_key)) and a majority covering >= `min_support` of them. Rules are
    numbered LRN-01, LRN-02, ... in (role, attribute) order, so the same
    input always yields the same ids."""
    collected = _collect(samples, density_dpi)
    rules: list[LearnedRule] = []
    outliers: list[LearnedOutlier] = []
    for role in LEARN_ROLES:
        for attribute in _ATTRS:
            ss = collected.get((role, attribute), [])
            if len(ss) < max(1, min_samples):
                continue
            if attribute == "fill_color":
                pending = _learn_color(role, ss, min_support)
            else:
                pending = _learn_numeric(role, attribute, ss, min_support)
            if pending is None:
                continue
            rule_id = f"LRN-{len(rules) + 1:02d}"
            rules.append(
                LearnedRule(
                    id=rule_id,
                    description=pending.description,
                    role=role,
                    attribute=attribute,
                    majority_value=pending.majority_value,
                    support=round(pending.support, 4),
                    samples=pending.samples,
                    outliers=len(pending.outliers),
                    suggested_rule=DesignRule(id=rule_id, **pending.suggested),
                )
            )
            for s, detail in pending.outliers:
                outliers.append(
                    LearnedOutlier(
                        learned_rule_id=rule_id,
                        screen_id=s.screen_id,
                        bbox=s.node.bounds,
                        element_key=s.key,
                        detail=detail,
                    )
                )
    return rules, outliers
