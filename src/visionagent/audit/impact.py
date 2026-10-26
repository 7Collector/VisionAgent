"""Impact scoring: which findings matter most to users.

Every finding gets `impact` in 0..1 and a one-line `impact_reason`, built
from four explainable factors:

  severity    the rule's / model's severity (the starting point)
  prominence  what the element is (a button / text field / heading is
              prominent, a caption or summary line is not) and how much of
              the screen it covers
  shortfall   how far a measurable check misses its threshold -- contrast
              2.3:1 against 4.5:1 is far worse than 4.3:1; a 22dp touch
              target is far worse than 46dp
  reach       how many places it occurs, on how many screens, and whether
              those screens are the root / frequently visited ones

Model-judged findings are discounted by their confidence. The score then
nudges severity by at most ONE level within LOW..HIGH (raised at
impact >= RAISE_AT; lowered below LOWER_BELOW or when a measurable check
is only marginally missed in one or two places) -- never to or from
CRITICAL, which stays a deliberate signal (the CLI's CI gate) -- with the
original kept in `base_severity`. Crashes are never adjusted.

`rank_key()` orders findings: severity first, then impact, so F001 is the
most impactful of the most severe.
"""

from __future__ import annotations

import math
from collections.abc import Mapping

from visionagent.audit.grouping import contrast_metrics, parse_element_key, touch_metrics
from visionagent.audit.models import AuditFinding, FindingSource, Screen
from visionagent.core.models import Severity

_SEVERITY_WEIGHT = {Severity.CRITICAL: 1.0, Severity.HIGH: 0.75, Severity.MEDIUM: 0.5, Severity.LOW: 0.25}
_SEVERITY_RANK = {Severity.CRITICAL: 0, Severity.HIGH: 1, Severity.MEDIUM: 2, Severity.LOW: 3}
_ADJUSTABLE = [Severity.LOW, Severity.MEDIUM, Severity.HIGH]

# Role -> how prominent / consequential the element usually is.
_ROLE_WEIGHT = {
    "button": 0.85,
    "image-button": 0.75,
    "text-field": 0.85,
    "tab": 0.75,
    "switch": 0.65,
    "checkbox": 0.65,
    "radio": 0.6,
    "chip": 0.6,
    "select": 0.65,
    "toolbar": 0.7,
    "text": 0.5,
    "image": 0.4,
    "card": 0.55,
    "list": 0.5,
}
_SUBTLE_IDS = ("summary", "subtitle", "sub_desc", "caption", "hint", "desc", "secondary", "footnote")
_HEADING_IDS = ("title", "heading", "header", "headline")

W_SEVERITY, W_PROMINENCE, W_SHORTFALL, W_REACH = 0.30, 0.20, 0.25, 0.25
RAISE_AT = 0.62
LOWER_BELOW = 0.3
# A measurable check missed by less than this fraction of its range (e.g.
# 4.3:1 against 4.5:1, 46dp against 48dp) in at most two places is lowered a
# level: real, but marginal -- it shouldn't sit beside 2:1 text.
MARGINAL_SHORTFALL = 0.12


def _clamp(v: float) -> float:
    return max(0.0, min(1.0, v))


def _prominence(f: AuditFinding, screens: Mapping[str, Screen]) -> tuple[float | None, str]:
    role, rid, _ = parse_element_key(f)
    role = str(f.metrics.get("role") or role)
    if not role and f.bbox is None:
        return None, ""
    weight = _ROLE_WEIGHT.get(role, 0.5)
    kind = role or "area"
    lowered = rid.lower()
    if role == "text":
        if any(s in lowered for s in _SUBTLE_IDS):
            weight, kind = 0.3, "secondary text"
        elif any(s in lowered for s in _HEADING_IDS) or f.metrics.get("large"):
            weight, kind = 0.7, "heading/title text"
    area_term = 0.0
    screen = screens.get(f.screen_id or "")
    if f.bbox is not None and screen is not None and screen.width and screen.height:
        b = f.bbox
        frac = max(0, b.right - b.left) * max(0, b.bottom - b.top) / (screen.width * screen.height)
        # sqrt: a 4% element is already clearly visible; 25%+ dominates the screen.
        area_term = _clamp(math.sqrt(frac) * 2)
        kind += f", {frac * 100:.0f}% of screen" if frac >= 0.01 else ", small"
    return _clamp(0.7 * weight + 0.3 * area_term), kind


def _shortfall(f: AuditFinding) -> tuple[float | None, str]:
    c = contrast_metrics(f)
    if c is not None:
        ratio, limit = float(c["ratio"]), float(c["limit"])  # type: ignore[arg-type]
        gap = _clamp((limit - ratio) / max(0.1, limit - 1.0))
        word = "far below" if gap >= 0.4 else ("just below" if gap < 0.12 else "below")
        return gap, f"contrast {ratio:.1f}:1 {word} {limit:g}:1"
    t = touch_metrics(f)
    if t is not None:
        smallest = min(t["w_dp"], t["h_dp"])
        gap = _clamp(1 - smallest / max(1.0, t["min_dp"]))
        word = "far below" if gap >= 0.4 else ("just below" if gap < 0.12 else "below")
        return gap, f"{smallest:.0f}dp {word} {t['min_dp']:g}dp"
    if f.metrics.get("jank_ratio") is not None and f.metrics.get("max_jank_ratio"):
        over = float(f.metrics["jank_ratio"]) / max(1e-6, float(f.metrics["max_jank_ratio"]))
        return _clamp((over - 1) / 2), f"{float(f.metrics['jank_ratio']):.0%} janky frames"
    return None, ""


def _reach(
    f: AuditFinding, screens: Mapping[str, Screen], root_screen: str | None
) -> tuple[float, str]:
    locations = f.locations or []
    screen_ids = {loc.screen_id for loc in locations if loc.screen_id} or ({f.screen_id} if f.screen_id else set())
    occurrences = max(1, f.occurrences)
    max_visits = max((s.visits for s in screens.values()), default=1) or 1
    visits = max((screens[s].visits for s in screen_ids if s in screens), default=0)
    on_root = bool(root_screen) and root_screen in screen_ids
    visit_term = 1.0 if on_root else _clamp(visits / max_visits)
    occ_term = _clamp(math.log2(1 + occurrences) / math.log2(1 + 10))
    spread_term = _clamp(len(screen_ids) / max(1, min(len(screens), 5))) if screens else 0.0
    reach = 0.5 * visit_term + 0.25 * occ_term + 0.25 * spread_term
    bits = []
    if occurrences > 1:
        bits.append(f"{occurrences} places on {len(screen_ids)} screen{'s' if len(screen_ids) != 1 else ''}")
    if on_root:
        bits.append("on the root screen")
    elif visits and visits >= max(2, max_visits // 2):
        bits.append(f"frequently visited screen ({visits} visits)")
    return _clamp(reach), ", ".join(bits)


def score(
    f: AuditFinding, screens: Mapping[str, Screen], root_screen: str | None = None
) -> tuple[float, list[str], float | None]:
    """(impact, reasons, measurable shortfall or None)."""
    sev = _SEVERITY_WEIGHT[f.base_severity or f.severity]
    parts: list[tuple[float, float]] = [(W_SEVERITY, sev)]
    reasons: list[str] = [f"{(f.base_severity or f.severity).value} base"]
    prom, prom_why = _prominence(f, screens)
    if prom is not None:
        parts.append((W_PROMINENCE, prom))
        if prom_why:
            reasons.append(prom_why)
    short, short_why = _shortfall(f)
    if short is not None:
        parts.append((W_SHORTFALL, short))
        reasons.append(short_why)
    reach, reach_why = _reach(f, screens, root_screen)
    parts.append((W_REACH, reach))
    if reach_why:
        reasons.append(reach_why)
    # Re-normalise over the factors that apply, so a finding without a
    # measurable shortfall isn't penalised for it.
    value = sum(w * v for w, v in parts) / sum(w for w, _ in parts)
    if f.source in (FindingSource.MODEL, FindingSource.ANIMATION, FindingSource.CONSISTENCY):
        conf = f.confidence if f.confidence is not None else 0.6
        if f.verified:
            conf = max(conf, 0.8)
        value *= 0.6 + 0.4 * conf
        reasons.append(f"confidence {conf:.0%}" + (" (verified)" if f.verified else ""))
    if f.source == FindingSource.CRASH:
        value = max(value, 0.95)
    return round(_clamp(value), 3), reasons, short


def apply_impact(
    findings: list[AuditFinding], screens: Mapping[str, Screen], root_screen: str | None = None
) -> None:
    """Scores every finding in place and adjusts severity by at most one
    level (see module docstring)."""
    for f in findings:
        value, reasons, short = score(f, screens, root_screen)
        marginal = short is not None and short < MARGINAL_SHORTFALL and f.occurrences <= 2
        f.impact = value
        base = f.base_severity or f.severity
        new = base
        if f.source != FindingSource.CRASH and base in _ADJUSTABLE:
            i = _ADJUSTABLE.index(base)
            if value >= RAISE_AT and i < len(_ADJUSTABLE) - 1:
                new = _ADJUSTABLE[i + 1]
            elif (value < LOWER_BELOW or marginal) and i > 0:
                new = _ADJUSTABLE[i - 1]
        if new != base:
            f.base_severity = base
            f.severity = new
            reasons.append(f"{'raised' if _SEVERITY_RANK[new] < _SEVERITY_RANK[base] else 'lowered'} to {new.value}")
        else:
            f.base_severity = None
            f.severity = base
        f.impact_reason = "; ".join(r for r in reasons if r)


def rank_key(f: AuditFinding) -> tuple:
    return (
        _SEVERITY_RANK[f.severity],
        -(f.impact or 0.0),
        f.screen_id or "~",
        f.transition_index if f.transition_index is not None else -1,
    )
