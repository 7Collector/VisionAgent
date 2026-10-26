from __future__ import annotations

import base64
import json
import logging
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment

from visionagent.audit.evidence import to_jpeg
from visionagent.audit.models import (
    AuditFinding,
    AuditReport,
    FindingSource,
    StepAction,
    Transition,
)
from visionagent.core.models import Severity

logger = logging.getLogger(__name__)

# audit.json is the machine-readable source of truth (a dump of AuditReport);
# audit.html is rendered from it as ONE self-contained file -- every image is
# downscaled and inlined as a base64 data URI, same approach as
# reporting/html.py, so the report can be attached to a ticket or mailed
# without the screens/ and transitions/ directories next to it.

AUDIT_JSON = "audit.json"
AUDIT_HTML = "audit.html"

EVIDENCE_MAX_DIM = 900
THUMB_MAX_DIM = 360
FRAME_MAX_DIM = 220
MAX_STRIP_FRAMES = 8
MAX_LOCATION_ROWS = 12
MAX_LOCATION_THUMBS = 3

_SEVERITY_ORDER = [Severity.CRITICAL, Severity.HIGH, Severity.MEDIUM, Severity.LOW]
_SOURCE_LABEL = {
    FindingSource.CRASH: "Crashes",
    FindingSource.DETERMINISTIC: "Design-rule checks",
    FindingSource.MODEL: "Model review",
    FindingSource.PERFORMANCE: "Performance",
    FindingSource.ANIMATION: "Animation review",
    FindingSource.CONSISTENCY: "Cross-screen consistency",
    FindingSource.LEARNED: "Learned conventions",
}


def write_audit(report: AuditReport, audit_dir: str | Path) -> Path:
    audit_dir = Path(audit_dir)
    audit_dir.mkdir(parents=True, exist_ok=True)
    path = audit_dir / AUDIT_JSON
    path.write_text(report.model_dump_json(indent=2))
    return path


class _Images:
    """Loads evidence by relative path, downscales, and returns a data URI
    (cached per path+size). Missing/broken files yield None, never raise --
    a lost frame shouldn't cost the whole report."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._cache: dict[tuple[str, int], str | None] = {}

    def uri(self, rel: str | None, max_dim: int) -> str | None:
        if not rel:
            return None
        key = (rel, max_dim)
        if key not in self._cache:
            try:
                data = to_jpeg((self.root / rel).read_bytes(), max_dim=max_dim, quality=80)
                self._cache[key] = "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
            except Exception as e:  # noqa: BLE001
                logger.warning("couldn't inline %s: %s", rel, e)
                self._cache[key] = None
        return self._cache[key]


def describe_action(action: StepAction) -> str:
    label = ""
    if action.element is not None:
        label = action.element.label or action.element.role or action.element.key
    match action.kind.value:
        case "tap":
            return f'tap "{label}"' if label else "tap"
        case "back":
            return "back"
        case "scroll":
            return f"scroll {action.direction}".strip()
        case "input":
            return f'type into "{label}"' if label else "type text"
        case "launch":
            return "launch app"
    return action.kind.value


def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60}m {seconds % 60:02d}s"


def _finding_view(f: AuditFinding, images: _Images) -> dict[str, Any]:
    is_motion = f.transition_index is not None
    main = None
    extra: list[str] = []
    strip: list[str] = []
    if is_motion:
        frames = f.evidence
        if len(frames) > MAX_STRIP_FRAMES:
            step = (len(frames) - 1) / (MAX_STRIP_FRAMES - 1)
            frames = [frames[round(i * step)] for i in range(MAX_STRIP_FRAMES)]
        strip = [u for u in (images.uri(p, FRAME_MAX_DIM) for p in frames) if u]
    elif f.evidence:
        main = images.uri(f.evidence[0], EVIDENCE_MAX_DIM)
        extra = [u for u in (images.uri(p, THUMB_MAX_DIM) for p in f.evidence[1:4]) if u]
        if f.source != FindingSource.CONSISTENCY:
            extra = []  # for screen findings evidence[1] is just the un-annotated screenshot
    # Grouped findings: the other screens it also happens on, as thumbnails
    # (screenshots are shared, so the image cache keeps this cheap).
    if f.source != FindingSource.CONSISTENCY and not is_motion:
        seen = {f.screen_id}
        for loc in f.locations[1:]:
            if len(extra) >= MAX_LOCATION_THUMBS:
                break
            if loc.screen_id in seen or not loc.evidence:
                continue
            seen.add(loc.screen_id)
            uri = images.uri(loc.evidence, THUMB_MAX_DIM)
            if uri:
                extra.append(uri)
    locations = f.locations if len(f.locations) > 1 else []
    adjusted = ""
    if f.base_severity is not None and f.base_severity != f.severity:
        order = {s: i for i, s in enumerate(_SEVERITY_ORDER)}
        verb = "raised" if order[f.severity] < order[f.base_severity] else "lowered"
        adjusted = f"{verb} from {f.base_severity.value}"
    return {
        "f": f,
        "main": main,
        "extra": extra,
        "strip": strip,
        "source_label": _SOURCE_LABEL.get(f.source, f.source.value),
        "locations": locations[:MAX_LOCATION_ROWS],
        "more_locations": max(0, len(locations) - MAX_LOCATION_ROWS),
        "screens_hit": len({loc.screen_id for loc in f.locations if loc.screen_id}),
        "adjusted": adjusted,
    }


def _transition_view(t: Transition, images: _Images) -> dict[str, Any]:
    frames = t.frames
    if len(frames) > MAX_STRIP_FRAMES:
        step = (len(frames) - 1) / (MAX_STRIP_FRAMES - 1)
        frames = [frames[round(i * step)] for i in range(MAX_STRIP_FRAMES)]
    stats = t.frame_stats
    return {
        "t": t,
        "action": describe_action(t.action),
        "jank": f"{stats.jank_ratio * 100:.0f}%" if stats and stats.total_frames else "n/a",
        "p90": f"{stats.p90_ms:.0f}ms" if stats and stats.p90_ms is not None else "n/a",
        "strip": [u for u in (images.uri(p, FRAME_MAX_DIM) for p in frames) if u],
    }


def build_context(report: AuditReport, audit_dir: Path) -> dict[str, Any]:
    images = _Images(audit_dir)
    counts = Counter(f.severity for f in report.findings)

    # Within a severity, findings stay in report order -- the judge ranks
    # them by impact, so the most harmful comes first regardless of source.
    groups = []
    for severity in _SEVERITY_ORDER:
        in_sev = [f for f in report.findings if f.severity == severity]
        if not in_sev:
            continue
        groups.append(
            {"severity": severity.value, "count": len(in_sev), "entries": [_finding_view(f, images) for f in in_sev]}
        )

    transitions_by_index = {t.index: t for t in report.app_map.transitions}
    conditions = []
    for c in report.conditions:
        worst = [
            _transition_view(transitions_by_index[i], images)
            for i in c.perf.worst_transitions
            if i in transitions_by_index
        ]
        mem = c.perf.memory
        conditions.append(
            {
                "c": c,
                "worst": worst,
                "mem_start": mem[0].total_pss_kb if mem else None,
                "mem_end": mem[-1].total_pss_kb if mem else None,
            }
        )

    outgoing: dict[str, list[dict[str, str]]] = {}
    for t in report.app_map.transitions:
        if t.from_screen == t.to_screen:
            continue
        outgoing.setdefault(t.from_screen, []).append({"action": describe_action(t.action), "to": t.to_screen})
    screens = []
    for s in report.app_map.screens:
        # Collapse repeated edges (same action, same target) across visits.
        seen: set[tuple[str, str]] = set()
        edges = []
        for e in outgoing.get(s.id, []):
            if (e["action"], e["to"]) not in seen:
                seen.add((e["action"], e["to"]))
                edges.append(e)
        screens.append({"s": s, "thumb": images.uri(s.screenshot, THUMB_MAX_DIM), "edges": edges})

    learned = [
        {"r": r, "rule_json": json.dumps(r.suggested_rule.model_dump(mode="json"), indent=2)}
        for r in report.learned_rules
    ]

    return {
        "report": report,
        "started": _fmt_ts(report.started_at),
        "duration": _fmt_duration(report.finished_at - report.started_at),
        "counts": [(s.value, counts.get(s, 0)) for s in _SEVERITY_ORDER],
        "total": len(report.findings),
        "run_conditions": [c for c in report.conditions if c.status != "skipped"],
        "skipped_conditions": [c for c in report.conditions if c.status == "skipped"],
        "groups": groups,
        "conditions": conditions,
        "screens": screens,
        "learned": learned,
        "crashes": [{"c": c, "when": _fmt_ts(c.timestamp)} for c in report.crashes],
    }


_ENV = Environment(autoescape=True, trim_blocks=True, lstrip_blocks=True)

_TEMPLATE = _ENV.from_string(r"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>VisionAgent audit {{ report.audit_id }} &middot; {{ report.package }}</title>
<style>
  :root {
    --canvas: #08090a; --surface-1: #0f1011; --surface-2: #141516; --surface-3: #18191a;
    --hairline: #23252a; --hairline-strong: #34343a;
    --ink: #f7f8f8; --ink-muted: #d0d6e0; --ink-subtle: #8a8f98;
    --accent: #6e5cf6; --accent-hover: #8f82ff; --accent-tint: rgba(110, 92, 246, .14);
    --success: #2fa95a; --success-tint: rgba(47, 169, 90, .14);
    --warning: #f0a92e; --warning-tint: rgba(240, 169, 46, .14); --warning-ink: #f7c76b;
    --danger: #e5484d; --danger-tint: rgba(229, 72, 77, .14); --danger-ink: #ff9b9d;
    --radius-sm: 6px; --radius-md: 8px; --radius-lg: 12px; --radius-pill: 9999px;
    --font-text: "Geist", -apple-system, system-ui, sans-serif;
    --font-mono: "Geist Mono", ui-monospace, "SF Mono", Menlo, monospace;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--canvas); color: var(--ink); font-family: var(--font-text); font-size: 14px; line-height: 1.5; }
  main { max-width: 1040px; margin: 0 auto; padding: 48px 24px 96px; }
  h1 { font-size: 22px; font-weight: 500; margin: 0 0 4px; }
  h2 { font-family: var(--font-mono); font-size: 12px; letter-spacing: .6px; text-transform: uppercase; color: var(--ink-subtle); font-weight: 500; margin: 40px 0 12px; }
  h3 { font-size: 15px; font-weight: 500; margin: 20px 0 8px; color: var(--ink-muted); }
  code, .mono { font-family: var(--font-mono); }
  code { background: var(--surface-2); padding: .1rem .35rem; border-radius: 4px; font-size: 12px; }
  .meta { color: var(--ink-subtle); margin-bottom: 20px; line-height: 1.8; font-size: 13px; }
  .meta strong { color: var(--ink-muted); font-weight: 500; }
  .card { background: var(--surface-1); border: 1px solid var(--hairline); border-radius: var(--radius-lg); padding: 14px 16px; margin-bottom: 10px; }
  .counts { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 16px; }
  .count { border: 1px solid var(--hairline); border-radius: var(--radius-md); background: var(--surface-1); padding: 8px 14px; min-width: 96px; }
  .count .n { font-size: 20px; font-weight: 500; }
  .count .l { font-family: var(--font-mono); font-size: 11px; text-transform: uppercase; color: var(--ink-subtle); }
  .sev { font-family: var(--font-mono); font-size: 11px; letter-spacing: .6px; text-transform: uppercase; padding: 2px 8px; border-radius: var(--radius-pill); font-weight: 500; white-space: nowrap; }
  .sev-critical { color: var(--danger-ink); background: var(--danger-tint); border: 1px solid rgba(229,72,77,.4); }
  .sev-high { color: var(--danger-ink); background: var(--danger-tint); }
  .sev-medium { color: var(--warning-ink); background: var(--warning-tint); }
  .sev-low { color: var(--ink-muted); background: var(--surface-3); }
  .finding { display: grid; grid-template-columns: 1fr 300px; gap: 16px; }
  .finding.noimg { grid-template-columns: 1fr; }
  .finding-head { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; margin-bottom: 6px; }
  .finding-id { font-family: var(--font-mono); font-size: 12px; color: var(--ink-subtle); }
  .finding-title { font-weight: 500; font-size: 15px; }
  .finding-detail { color: var(--ink-muted); white-space: pre-wrap; margin: 6px 0; }
  .tags { font-family: var(--font-mono); font-size: 11px; color: var(--ink-subtle); display: flex; gap: 12px; flex-wrap: wrap; }
  ol.repro { margin: 8px 0 0; padding-left: 20px; color: var(--ink-muted); font-size: 13px; }
  img.evidence { width: 100%; border-radius: var(--radius-sm); border: 1px solid var(--hairline); display: block; }
  .strip { display: flex; gap: 6px; overflow-x: auto; margin-top: 8px; }
  .strip img { height: 160px; border-radius: 4px; border: 1px solid var(--hairline); }
  .thumbs { display: flex; gap: 6px; margin-top: 6px; }
  .thumbs img { width: 31%; border-radius: 4px; border: 1px solid var(--hairline); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--hairline); vertical-align: top; }
  th { font-family: var(--font-mono); font-size: 11px; text-transform: uppercase; color: var(--ink-subtle); font-weight: 500; }
  pre { background: var(--surface-2); border-radius: var(--radius-sm); padding: 10px 12px; font-family: var(--font-mono); font-size: 12px; color: var(--ink-muted); white-space: pre-wrap; word-break: break-word; margin: 8px 0 0; }
  button.copy { background: var(--surface-3); color: var(--ink-muted); border: 1px solid var(--hairline-strong); border-radius: var(--radius-sm); font-family: var(--font-mono); font-size: 11px; padding: 3px 9px; cursor: pointer; margin-top: 8px; }
  button.copy:hover { color: var(--ink); }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(190px, 1fr)); gap: 12px; }
  .screen img { width: 100%; border-radius: var(--radius-sm); border: 1px solid var(--hairline); display: block; }
  .screen .sid { font-family: var(--font-mono); font-size: 11px; color: var(--ink-subtle); margin-top: 6px; }
  .screen .stitle { font-weight: 500; font-size: 13px; }
  .screen ul { margin: 6px 0 0; padding-left: 16px; font-size: 12px; color: var(--ink-subtle); }
  ul.notes { color: var(--ink-muted); }
  .muted { color: var(--ink-subtle); }
  .badge { font-family: var(--font-mono); font-size: 11px; padding: 2px 8px; border-radius: var(--radius-pill); white-space: nowrap; }
  .badge-verified { color: var(--success); background: var(--success-tint); }
  .badge-occ { color: var(--accent-hover); background: var(--accent-tint); }
  .impact { display: inline-flex; align-items: center; gap: 6px; }
  .impact-bar { width: 48px; height: 4px; border-radius: 2px; background: var(--surface-3); overflow: hidden; display: inline-block; }
  .impact-bar span { display: block; height: 100%; background: var(--accent); }
  .why { font-size: 12px; color: var(--ink-subtle); margin: 4px 0 0; }
  table.locations { margin-top: 8px; font-size: 12px; }
  table.locations td { padding: 4px 8px; }
  table.locations a { color: var(--ink-muted); }
</style>
</head>
<body>
<main>
  <h1>Audit <code>{{ report.audit_id }}</code> &middot; {{ report.package }}</h1>
  <div class="meta">
    <strong>Device:</strong> {{ report.device.get("model") or report.device.get("serial") or "unknown" }}{% if report.device.get("os_version") %} ({{ report.device.get("platform", "") }} {{ report.device.get("os_version") }}){% endif %}
    {% if report.device.get("screen_width") %}&middot; {{ report.device.get("screen_width") }}x{{ report.device.get("screen_height") }}{% endif %}<br>
    <strong>Started:</strong> {{ started }} &middot; <strong>Duration:</strong> {{ duration }}
    &middot; <strong>Screens:</strong> {{ report.app_map.screens|length }} &middot; <strong>Transitions:</strong> {{ report.app_map.transitions|length }}<br>
    <strong>Judge model:</strong> {{ report.config.judge_model or "off" }} &middot; <strong>Navigator model:</strong> {{ report.config.navigator_model or "off" }}<br>
    <strong>Conditions run:</strong> {% for c in run_conditions %}{{ c.condition.value }} ({{ c.status }}){% if not loop.last %}, {% endif %}{% else %}none{% endfor %}
    {% if skipped_conditions %}<br><strong>Skipped:</strong> {% for c in skipped_conditions %}{{ c.condition.value }} &mdash; {{ c.reason }}{% if not loop.last %}; {% endif %}{% endfor %}{% endif %}
  </div>

  <div class="counts">
    <div class="count"><div class="n">{{ total }}</div><div class="l">findings</div></div>
    {% for sev, n in counts %}<div class="count"><div class="n">{{ n }}</div><div class="l"><span class="sev sev-{{ sev }}">{{ sev }}</span></div></div>{% endfor %}
    <div class="count"><div class="n">{{ report.crashes|length }}</div><div class="l">crashes / ANRs</div></div>
  </div>

  <h2 id="findings">Findings</h2>
  {% for g in groups %}
  <h3><span class="sev sev-{{ g.severity }}">{{ g.severity }}</span> &nbsp;{{ g.count }} finding{{ "s" if g.count != 1 }}</h3>
  {% for v in g.entries %}{% set f = v.f %}
  <div class="card finding{{ ' noimg' if not v.main }}" id="{{ f.id }}">
    <div>
      <div class="finding-head">
        <span class="finding-id">{{ f.id }}</span>
        <span class="sev sev-{{ f.severity.value }}">{{ f.severity.value }}</span>
        <span class="finding-title">{{ f.title }}</span>
        {% if f.occurrences > 1 %}<span class="badge badge-occ">{{ f.occurrences }}&times;{% if v.screens_hit > 1 %} on {{ v.screens_hit }} screens{% endif %}</span>{% endif %}
        {% if f.verified %}<span class="badge badge-verified" title="{{ f.verification_note }}">verified</span>{% endif %}
      </div>
      <div class="tags">
        <span>{{ v.source_label }}</span>
        {% if f.rule_id %}<span>rule {{ f.rule_id }}</span>{% endif %}
        {% if f.screen_id %}<span>screen {{ f.screen_id }}</span>{% endif %}
        {% if f.transition_index is not none %}<span>transition #{{ f.transition_index }}</span>{% endif %}
        <span>condition {{ f.condition.value }}</span>
        {% if f.occurrences > 1 %}<span>seen {{ f.occurrences }}&times;</span>{% endif %}
        {% if f.confidence is not none %}<span>confidence {{ "%.0f"|format(f.confidence * 100) }}%</span>{% endif %}
        {% if f.impact is not none %}<span class="impact">impact {{ "%.0f"|format(f.impact * 100) }}<span class="impact-bar"><span style="width:{{ "%.0f"|format(f.impact * 100) }}%"></span></span></span>{% endif %}
        {% if v.adjusted %}<span>{{ v.adjusted }}</span>{% endif %}
      </div>
      {% if f.detail %}<p class="finding-detail">{{ f.detail }}</p>{% endif %}
      {% if f.impact_reason %}<p class="why">Why this rank: {{ f.impact_reason }}</p>{% endif %}
      {% if f.verified and f.verification_note %}<p class="why">Verified: {{ f.verification_note }}</p>{% endif %}
      {% if v.locations %}
      <table class="locations">
        <tr><th>Where</th><th>Condition</th><th>Element</th><th>Measured</th><th>Count</th></tr>
        {% for loc in v.locations %}
        <tr>
          <td class="mono">{% if loc.screen_id %}<a href="#screen-{{ loc.screen_id }}">{{ loc.screen_id }}</a>{% elif loc.transition_index is not none %}transition #{{ loc.transition_index }}{% else %}&mdash;{% endif %}{% if loc.bbox %} <span class="muted">[{{ loc.bbox.left }},{{ loc.bbox.top }}]</span>{% endif %}</td>
          <td class="mono">{{ loc.condition.value }}</td>
          <td>{{ loc.label or "" }}</td>
          <td class="mono">{{ loc.detail or "" }}</td>
          <td>{{ loc.occurrences }}</td>
        </tr>
        {% endfor %}
        {% if v.more_locations %}<tr><td colspan="5" class="muted">+{{ v.more_locations }} more</td></tr>{% endif %}
      </table>
      {% endif %}
      {% if f.repro_steps %}
      <ol class="repro">{% for step in f.repro_steps %}<li>{{ step }}</li>{% endfor %}</ol>
      {% endif %}
      {% if v.strip %}<div class="strip">{% for u in v.strip %}<img src="{{ u }}" alt="frame">{% endfor %}</div>{% endif %}
    </div>
    {% if v.main %}
    <div>
      <img class="evidence" src="{{ v.main }}" alt="{{ f.id }} evidence">
      {% if v.extra %}<div class="thumbs">{% for u in v.extra %}<img src="{{ u }}" alt="related screen">{% endfor %}</div>{% endif %}
    </div>
    {% endif %}
  </div>
  {% endfor %}
  {% else %}
  <p class="muted">No findings.</p>
  {% endfor %}

  <h2 id="crashes">Crashes &amp; ANRs</h2>
  {% for item in crashes %}
  <div class="card">
    <div class="finding-head"><span class="sev sev-{{ 'high' if item.c.kind.value == 'anr' else 'critical' }}">{{ item.c.kind.value }}</span><span class="finding-title">{{ item.c.headline }}</span></div>
    <div class="tags"><span>{{ item.when }}</span><span>{{ item.c.package }}</span></div>
    {% if item.c.log_excerpt %}<pre>{{ item.c.log_excerpt }}</pre>{% endif %}
  </div>
  {% else %}
  <p class="muted">No crashes or ANRs detected.</p>
  {% endfor %}

  <h2 id="performance">Performance</h2>
  {% if conditions %}
  <table>
    <tr><th>Condition</th><th>Status</th><th>Screens</th><th>Actions</th><th>Duration</th><th>Cold start</th><th>Memory (PSS)</th><th>Median settle</th></tr>
    {% for item in conditions %}{% set c = item.c %}
    <tr>
      <td class="mono">{{ c.condition.value }}</td>
      <td>{{ c.status }}{% if c.reason %} <span class="muted">&mdash; {{ c.reason }}</span>{% endif %}</td>
      <td>{{ c.screens }}</td><td>{{ c.actions }}</td><td>{{ "%.0f"|format(c.duration_s) }}s</td>
      <td>{{ (c.perf.cold_start_ms ~ "ms") if c.perf.cold_start_ms is not none else "n/a" }}</td>
      <td>{% if item.mem_start is not none %}{{ (item.mem_start / 1024)|round(1) }} &rarr; {{ (item.mem_end / 1024)|round(1) }} MB{% if c.perf.memory_growth_kb is not none %} ({{ "%+.1f"|format(c.perf.memory_growth_kb / 1024) }} MB){% endif %}{% else %}n/a{% endif %}</td>
      <td>{{ (c.perf.median_settle_ms ~ "ms") if c.perf.median_settle_ms is not none else "n/a" }}</td>
    </tr>
    {% endfor %}
  </table>
  {% for item in conditions %}{% if item.worst %}
  <h3>Worst transitions &middot; {{ item.c.condition.value }}</h3>
  {% for w in item.worst %}
  <div class="card">
    <div class="tags"><span>#{{ w.t.index }}</span><span>{{ w.t.from_screen }} &rarr; {{ w.t.to_screen }}</span><span>{{ w.action }}</span><span>jank {{ w.jank }}</span><span>p90 {{ w.p90 }}</span><span>settle {{ w.t.settle_ms }}ms</span></div>
    {% if w.strip %}<div class="strip">{% for u in w.strip %}<img src="{{ u }}" alt="frame">{% endfor %}</div>{% endif %}
  </div>
  {% endfor %}
  {% endif %}{% endfor %}
  {% else %}
  <p class="muted">No conditions were run.</p>
  {% endif %}

  <h2 id="learned">Learned conventions</h2>
  {% for item in learned %}{% set r = item.r %}
  <div class="card">
    <div class="finding-head"><span class="finding-id">{{ r.id }}</span><span class="finding-title">{{ r.description }}</span></div>
    <div class="tags"><span>{{ r.role }} &middot; {{ r.attribute }} = {{ r.majority_value }}</span><span>support {{ "%.0f"|format(r.support * 100) }}% of {{ r.samples }}</span><span>{{ r.outliers }} outlier{{ "s" if r.outliers != 1 }}</span></div>
    <pre class="rule-json">{{ item.rule_json }}</pre>
    <button class="copy" type="button" onclick="navigator.clipboard.writeText(this.previousElementSibling.textContent); this.textContent='copied';">copy rule JSON</button>
  </div>
  {% else %}
  <p class="muted">No conventions were inferred (too few comparable elements).</p>
  {% endfor %}

  <h2 id="screens">Screen map</h2>
  <div class="grid">
    {% for item in screens %}{% set s = item.s %}
    <div class="card screen" id="screen-{{ s.id }}">
      {% if item.thumb %}<img src="{{ item.thumb }}" alt="{{ s.id }}">{% endif %}
      <div class="sid">{{ s.id }} &middot; {{ s.condition.value }} &middot; {{ s.visits }} visit{{ "s" if s.visits != 1 }}</div>
      <div class="stitle">{{ s.title or "(untitled)" }}</div>
      {% if item.edges %}<ul>{% for e in item.edges %}<li>{{ e.action }} &rarr; {{ e.to }}</li>{% endfor %}</ul>{% endif %}
    </div>
    {% else %}
    <p class="muted">No screens were mapped.</p>
    {% endfor %}
  </div>

  <h2 id="rules">Rules evaluated</h2>
  <table>
    <tr><th>Id</th><th>Rule</th><th>Check</th><th>Severity</th><th>Enabled</th></tr>
    {% for r in report.rules %}
    <tr><td class="mono">{{ r.id }}</td><td>{{ r.title }}{% if r.description %}<br><span class="muted">{{ r.description }}</span>{% endif %}</td><td class="mono">{{ r.check.value }}</td><td><span class="sev sev-{{ r.severity.value }}">{{ r.severity.value }}</span></td><td>{{ "yes" if r.enabled else "no" }}</td></tr>
    {% endfor %}
  </table>

  {% if report.notes %}
  <h2 id="notes">Notes</h2>
  <ul class="notes">{% for n in report.notes %}<li>{{ n }}</li>{% endfor %}</ul>
  {% endif %}
</main>
</body>
</html>
""")


def render_audit_html(audit_dir: str | Path) -> Path:
    """Reads `<audit_dir>/audit.json` and writes a self-contained
    `<audit_dir>/audit.html` next to it."""
    audit_dir = Path(audit_dir)
    report = AuditReport.model_validate_json((audit_dir / AUDIT_JSON).read_text())
    html = _TEMPLATE.render(**build_context(report, audit_dir))
    out = audit_dir / AUDIT_HTML
    out.write_text(html)
    return out
