"""Root-cause grouping of audit findings.

The judge emits one finding per (rule, element, screen layout, condition),
which on a real app means the same mistake reported over and over: one grey
secondary-text style failing contrast on six rows of a settings screen, the
same undersized button on every screen that shows it, the same learned
convention broken on two near-identical home screens. A report like that
buries the three things worth fixing under twenty copies.

`group_findings()` collapses findings that share a root cause into ONE
finding whose `occurrences` is the total count and whose `locations` list
every place it happens (primary -- the worst occurrence -- first; the
finding's own evidence/bbox/screen are the primary's). What counts as "the
same root cause":

  contrast       same rule, and text + background colours within
                 COLOR_TOLERANCE of each other (it's one text style), on any
                 screen or condition
  other checks   same rule on the same element identity: role + resource-id,
                 else role + normalised label, else (unlabelled, no id) the
                 same screen layout + position
  learned        same as other checks (same convention, same element)
  model          same rule and the same normalised title; or the same
                 identified element with an overlapping box and a similar
                 title (two screens with the same layout produce two
                 differently-worded reports of one problem)
  animation /
  consistency    same normalised title
  crash / perf   the judge's dedupe key without its condition

Afterwards an exact-duplicate pass guarantees no two findings share source,
rule, title and detail. Pure and deterministic: the same findings in any
order produce the same groups (input is stably sorted first).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping

from visionagent.audit.models import AuditFinding, FindingLocation, FindingSource, Screen
from visionagent.core.models import Rect, Severity

COLOR_TOLERANCE = 24.0  # Euclidean RGB distance; same as the checker's colour clustering
MODEL_MIN_IOU = 0.7
MODEL_MIN_TITLE_SIMILARITY = 0.3
MAX_SUMMARY_PLACES = 6

_SEVERITY_RANK = {Severity.CRITICAL: 0, Severity.HIGH: 1, Severity.MEDIUM: 2, Severity.LOW: 3}
_HEX = re.compile(r"#([0-9a-fA-F]{6})")
_CONTRAST_DETAIL = re.compile(
    r"text colou?r\s*≈?\s*#([0-9a-fA-F]{6}) on background\s*≈?\s*#([0-9a-fA-F]{6}) measures ([\d.]+):1"
)
_CONTRAST_LIMIT = re.compile(r"requires ([\d.]+):1")
_TOUCH_DETAIL = re.compile(r"tappable area of ([\d.]+)×([\d.]+)dp")
_STOPWORDS = frozenset(
    {
        "a", "an", "the", "of", "on", "in", "at", "to", "is", "are", "be", "and", "or",
        "for", "with", "without", "from", "by", "its", "it", "this", "that",
    }
)


# -- small parsing helpers (also used by audit/impact.py) ------------------------


def parse_element_key(f: AuditFinding) -> tuple[str, str, str]:
    """(role, short resource-id, label) of the finding's element, or empty
    strings. Uses `element_key`, falling back to the judge's screen dedupe
    key ("rule|fingerprint|role|rid|label|condition") for findings written
    before `element_key` existed."""
    key = f.element_key
    if not key and f.dedupe_key.count("|") >= 5 and f.transition_index is None:
        parts = f.dedupe_key.split("|")
        key = "|".join(parts[2:-1])
    if "|" not in key or "+" in key:
        return "", "", ""
    parts = key.split("|")
    role = parts[0]
    rid = parts[1].rsplit("/", 1)[-1] if len(parts) > 1 else ""
    label = "|".join(parts[2:]) if len(parts) > 2 else ""
    if rid.startswith("@"):  # appmap's quantised-position key for unlabelled elements
        rid = ""
    return role, rid, label


def _norm_label(label: str) -> str:
    return re.sub(r"\d+", "#", " ".join(label.lower().split()))


def _norm_title(title: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", title.lower()).split())


def _title_tokens(title: str) -> set[str]:
    return {t for t in _norm_title(title).split() if t not in _STOPWORDS}


def title_similarity(a: str, b: str) -> float:
    ta, tb = _title_tokens(a), _title_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _parse_hex(s: str) -> tuple[int, int, int] | None:
    m = _HEX.search(s or "")
    if not m:
        return None
    v = m.group(1)
    return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)


def _color_distance(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    return sum((x - y) ** 2 for x, y in zip(a, b, strict=True)) ** 0.5


def contrast_metrics(f: AuditFinding) -> dict[str, object] | None:
    """{"fg", "bg", "ratio", "limit"} for a text-contrast finding, from
    `metrics` or (older reports) parsed out of the detail text."""
    m = f.metrics
    if m.get("fg") and m.get("bg") and m.get("ratio") is not None:
        return {"fg": m["fg"], "bg": m["bg"], "ratio": float(m["ratio"]), "limit": float(m.get("limit") or 4.5)}
    if f.source != FindingSource.DETERMINISTIC:
        return None
    hit = _CONTRAST_DETAIL.search(f.detail)
    if not hit:
        return None
    limit = _CONTRAST_LIMIT.search(f.detail)
    return {
        "fg": "#" + hit.group(1).upper(),
        "bg": "#" + hit.group(2).upper(),
        "ratio": float(hit.group(3)),
        "limit": float(limit.group(1)) if limit else 4.5,
    }


def touch_metrics(f: AuditFinding) -> dict[str, float] | None:
    m = f.metrics
    if m.get("w_dp") is not None and m.get("h_dp") is not None:
        return {"w_dp": float(m["w_dp"]), "h_dp": float(m["h_dp"]), "min_dp": float(m.get("min_dp") or 48)}
    if f.source != FindingSource.DETERMINISTIC:
        return None
    hit = _TOUCH_DETAIL.search(f.detail)
    if not hit:
        return None
    return {"w_dp": float(hit.group(1)), "h_dp": float(hit.group(2)), "min_dp": 48.0}


def _area(r: Rect) -> int:
    return max(0, r.right - r.left) * max(0, r.bottom - r.top)


def iou(a: Rect | None, b: Rect | None) -> float:
    if a is None or b is None:
        return 0.0
    w = min(a.right, b.right) - max(a.left, b.left)
    h = min(a.bottom, b.bottom) - max(a.top, b.top)
    if w <= 0 or h <= 0:
        return 0.0
    inter = w * h
    union = _area(a) + _area(b) - inter
    return inter / union if union > 0 else 0.0


# -- locations -------------------------------------------------------------------


def _location_detail(f: AuditFinding) -> str:
    c = contrast_metrics(f)
    if c is not None:
        return f"{c['ratio']:.2f}:1"
    t = touch_metrics(f)
    if t is not None:
        return f"{t['w_dp']:.0f}×{t['h_dp']:.0f}dp"
    return ""


def location_of(f: AuditFinding) -> FindingLocation:
    """The single place `f` describes (its primary location)."""
    if f.locations:
        return f.locations[0]
    _, _, label = parse_element_key(f)
    if f.source not in (FindingSource.DETERMINISTIC, FindingSource.LEARNED):
        label = ""  # model elements carry appmap's normalised label ("northeast#.#"), not the text
    return FindingLocation(
        screen_id=f.screen_id,
        transition_index=f.transition_index,
        bbox=f.bbox,
        evidence=f.evidence[0] if f.evidence else "",
        condition=f.condition,
        label=label[:80],
        detail=_location_detail(f),
        occurrences=f.occurrences,
    )


def ensure_locations(f: AuditFinding) -> None:
    if not f.locations:
        f.locations = [location_of(f)]


def _same_place(a: FindingLocation, b: FindingLocation) -> bool:
    return (
        a.screen_id == b.screen_id
        and a.transition_index == b.transition_index
        and a.condition == b.condition
        and a.bbox == b.bbox
    )


def _add_location(target: list[FindingLocation], loc: FindingLocation) -> None:
    for existing in target:
        if _same_place(existing, loc):
            existing.occurrences += loc.occurrences
            return
    target.append(loc.model_copy())


def absorb(primary: AuditFinding, other: AuditFinding) -> None:
    """Folds `other` into `primary` in place (primary keeps its evidence,
    title, detail and bbox). Used by the judge's exact-place dedupe too."""
    ensure_locations(primary)
    others = other.locations or [location_of(other)]
    for loc in others:
        _add_location(primary.locations, loc)
    primary.occurrences = sum(loc.occurrences for loc in primary.locations)
    if _SEVERITY_RANK[other.severity] < _SEVERITY_RANK[primary.severity]:
        primary.severity = other.severity
    if other.confidence is not None:
        primary.confidence = max(primary.confidence or 0.0, other.confidence)


# -- root-cause keys -----------------------------------------------------------------


def _element_identity(f: AuditFinding, screens: Mapping[str, Screen]) -> str:
    role, rid, label = parse_element_key(f)
    if rid:
        return f"{role}|id:{rid}"
    if label:
        return f"{role}|label:{_norm_label(label)}"
    if "+" in f.element_key:  # overlap pairs: the pair is the identity
        return f"pair:{f.element_key}"
    screen = screens.get(f.screen_id or "")
    layout = screen.fingerprint if screen else (f.screen_id or "-")
    box = f.bbox
    q = "-" if box is None else f"{box.left // 24},{box.top // 24},{box.right // 24},{box.bottom // 24}"
    return f"{role}|@{layout}|{q}"


def _strip_condition(f: AuditFinding) -> str:
    key = f.dedupe_key or f.title.lower()
    suffix = "|" + f.condition.value
    return key.removesuffix(suffix)


def _bucket(f: AuditFinding, screens: Mapping[str, Screen]) -> str:
    rule = f.rule_id or ""
    match f.source:
        case FindingSource.DETERMINISTIC:
            if contrast_metrics(f) is not None:
                return f"contrast|{rule}"
            return f"det|{rule}|{_element_identity(f, screens)}"
        case FindingSource.LEARNED:
            return f"lrn|{rule}|{_element_identity(f, screens)}"
        case FindingSource.MODEL:
            return f"model|{rule}"
        case FindingSource.ANIMATION | FindingSource.CONSISTENCY:
            return f"{f.source.value}|{_norm_title(f.title)}"
        case _:
            return f"{f.source.value}|{_strip_condition(f)}"


def _similar_fn(bucket: str) -> Callable[[AuditFinding, AuditFinding], bool]:
    if bucket.startswith("contrast|"):
        return _same_text_style
    if bucket.startswith("model|"):
        return _same_model_problem
    return lambda a, b: True


def _same_text_style(a: AuditFinding, b: AuditFinding) -> bool:
    ca, cb = contrast_metrics(a), contrast_metrics(b)
    if ca is None or cb is None:
        return False
    fa, ba, fb, bb = (_parse_hex(str(x)) for x in (ca["fg"], ca["bg"], cb["fg"], cb["bg"]))
    if None in (fa, ba, fb, bb):
        return False
    return _color_distance(fa, fb) <= COLOR_TOLERANCE and _color_distance(ba, bb) <= COLOR_TOLERANCE  # type: ignore[arg-type]


def _same_model_problem(a: AuditFinding, b: AuditFinding) -> bool:
    if _norm_title(a.title) == _norm_title(b.title):
        return True
    ra, ia, _ = parse_element_key(a)
    rb, ib, _ = parse_element_key(b)
    if not ia or (ra, ia) != (rb, ib):
        return False
    return iou(a.bbox, b.bbox) >= MODEL_MIN_IOU and title_similarity(a.title, b.title) >= MODEL_MIN_TITLE_SIMILARITY


# -- grouping ----------------------------------------------------------------------


def _stable_key(f: AuditFinding) -> tuple:
    b = f.bbox
    return (
        f.source.value,
        f.rule_id or "",
        f.screen_id or "~",
        f.transition_index if f.transition_index is not None else -1,
        f.condition.value,
        (b.top, b.left, b.bottom, b.right) if b else (-1, -1, -1, -1),
        f.title,
        f.detail,
        f.element_key,
        f.dedupe_key,
        f.occurrences,
    )


def _badness(f: AuditFinding) -> tuple:
    """Lower sorts first = worse = becomes the group's primary."""
    measure = 0.0
    c = contrast_metrics(f)
    t = touch_metrics(f)
    if c is not None:
        measure = float(c["ratio"])  # type: ignore[arg-type]
    elif t is not None:
        measure = min(t["w_dp"], t["h_dp"])
    return (_SEVERITY_RANK[f.severity], measure, -(f.confidence or 0.0))


def _summary(group: AuditFinding, members: int) -> str:
    screens = sorted({loc.screen_id for loc in group.locations if loc.screen_id})
    conditions = sorted({loc.condition.value for loc in group.locations})
    c = contrast_metrics(group)
    lead = (
        f"The same text style (≈{c['fg']} on ≈{c['bg']}) fails"
        if c is not None
        else "The same problem occurs"
    )
    where = f"{group.occurrences} place{'s' if group.occurrences != 1 else ''}"
    if screens:
        where += f" on {len(screens)} screen{'s' if len(screens) != 1 else ''} ({', '.join(screens)})"
    if len(conditions) > 1:
        where += f" under {', '.join(conditions)}"
    places = []
    for loc in group.locations[:MAX_SUMMARY_PLACES]:
        bits = [loc.screen_id or (f"transition #{loc.transition_index}" if loc.transition_index is not None else "")]
        if loc.label:
            bits.append(f'"{loc.label[:40]}"')
        if loc.detail:
            bits.append(loc.detail)
        places.append(" ".join(b for b in bits if b))
    more = len(group.locations) - MAX_SUMMARY_PLACES
    listing = "; ".join(p for p in places if p) + (f"; +{more} more" if more > 0 else "")
    return f"{lead} in {where}" + (f": {listing}." if listing else ".")


def _merge(members: list[AuditFinding], key: str) -> AuditFinding:
    members = sorted(members, key=lambda f: (_badness(f), _stable_key(f)))
    primary = members[0].model_copy(deep=True)
    ensure_locations(primary)
    for other in members[1:]:
        absorb(primary, other)
    primary.group_key = key
    if len(primary.locations) > 1:
        primary.detail = (primary.detail.rstrip() + "\n\n" if primary.detail.strip() else "") + _summary(
            primary, len(members)
        )
    return primary


def group_findings(
    findings: list[AuditFinding], screens: Mapping[str, Screen] | None = None
) -> list[AuditFinding]:
    """Returns new, grouped findings (inputs are not mutated). Ids are left
    as they were -- assign them after grouping and ranking. `screens` (id ->
    Screen) lets unlabelled elements be matched by screen layout."""
    screens = screens or {}
    ordered = _merge_same_key(sorted(findings, key=_stable_key))
    buckets: dict[str, list[list[AuditFinding]]] = {}
    order: list[tuple[str, int]] = []
    for f in ordered:
        bucket = _bucket(f, screens)
        similar = _similar_fn(bucket)
        clusters = buckets.setdefault(bucket, [])
        for i, cluster in enumerate(clusters):
            if similar(cluster[0], f):
                cluster.append(f)
                break
        else:
            clusters.append([f])
            order.append((bucket, len(clusters) - 1))

    grouped: list[AuditFinding] = []
    for bucket, i in order:
        cluster = buckets[bucket][i]
        key = bucket if len(buckets[bucket]) == 1 else f"{bucket}#{i + 1}"
        grouped.append(_merge(cluster, key))
    return _drop_exact_duplicates(grouped)


def _merge_same_key(ordered: list[AuditFinding]) -> list[AuditFinding]:
    """Exact repeats -- the judge's dedupe_key: same rule, same element,
    same screen layout, same condition -- folded into one finding first."""
    by_key: dict[str, list[AuditFinding]] = {}
    out: list[AuditFinding] = []
    for f in ordered:
        if not f.dedupe_key:
            out.append(f)
            continue
        if f.dedupe_key not in by_key:
            by_key[f.dedupe_key] = []
            out.append(f)  # placeholder, replaced below
        by_key[f.dedupe_key].append(f)
    merged: dict[str, AuditFinding] = {}
    for key, members in by_key.items():
        members = sorted(members, key=lambda f: (_badness(f), _stable_key(f)))
        primary = members[0].model_copy(deep=True)
        for other in members[1:]:
            absorb(primary, other)
        merged[key] = primary
    return [merged[f.dedupe_key] if f.dedupe_key else f for f in out]


def _drop_exact_duplicates(findings: list[AuditFinding]) -> list[AuditFinding]:
    """Belt and braces: never two findings with the same source, rule,
    title and detail (e.g. one learned outlier reported on two screens whose
    elements had no stable identity)."""
    seen: dict[tuple, AuditFinding] = {}
    out: list[AuditFinding] = []
    for f in findings:
        detail = " ".join(f.detail.split())
        # A blank detail says nothing about *where*; then the place must match too.
        where = "" if detail else (f.screen_id, f.transition_index, f.bbox and f.bbox.model_dump_json())
        key = (f.source, f.rule_id, _norm_title(f.title), detail, where)
        if key in seen:
            absorb(seen[key], f)
            continue
        seen[key] = f
        out.append(f)
    return out
