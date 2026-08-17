from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from jinja2 import Template

# Tool-call summaries mirror web/frontend/src/components/ActionChip.tsx's
# summarize() so the standalone report reads as the same product as the live
# feed / finished-run view.
_ARROWS = {"up": "↑", "down": "↓", "left": "←", "right": "→"}


def _summarize_chip(tool_name: str, args: dict[str, Any]) -> str:
    if tool_name == "tap":
        if args.get("element_id") is not None:
            return f"tap · [{args['element_id']}]"
        return f"tap · ({args.get('x')}, {args.get('y')})"
    if tool_name == "input_text":
        text = str(args.get("text") or "")[:24]
        return f'type · "{text}"'
    if tool_name == "scroll":
        arrow = _ARROWS.get(str(args.get("direction")), "")
        return f"scroll {arrow}".strip()
    if tool_name == "scroll_to_end":
        arrow = _ARROWS.get(str(args.get("direction")), "")
        return f"scroll to end {arrow}".strip()
    if tool_name == "press_key":
        return f"press · {args.get('key')}"
    if tool_name == "launch_app":
        return f"launch · {args.get('package')}"
    if tool_name == "stop_app":
        return f"stop · {args.get('package')}"
    if tool_name == "restart_app":
        return f"restart · {args.get('package')}"
    if tool_name == "get_ui_hierarchy":
        return "re-read hierarchy"
    if tool_name == "update_plan":
        return "update plan"
    if tool_name == "remember":
        return "remember"
    if tool_name == "finish":
        return f"finish · {args.get('verdict')}"
    return tool_name


def _format_elapsed(timestamp: float, started_at: float) -> str:
    total_seconds = max(0, int(timestamp - started_at))
    return f"{total_seconds // 60:02d}:{total_seconds % 60:02d}"


def _group_into_turns(trace: list[dict[str, Any]], started_at: float) -> list[dict[str, Any]]:
    """Same grouping as web/frontend/src/lib/turns.ts's buildTurnsFromTrace:
    one turn per TraceEntry.step, opened by that step's first entry and
    carrying its preceding_text as the turn's prose."""
    turns_by_step: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    for entry in trace:
        step = entry.get("step", 0)
        if step not in turns_by_step:
            turns_by_step[step] = {
                "step": step,
                "elapsed": _format_elapsed(entry["timestamp"], started_at),
                "text": entry.get("preceding_text") or "",
                "action_chips": [],
                "finding_chips": [],
            }
            order.append(step)
        turn = turns_by_step[step]
        chip = {
            "index": entry["index"],
            "label": _summarize_chip(entry["tool_name"], entry["args"]),
            "args": json.dumps(entry["args"]),
            "ok": entry["result_ok"],
            "message": entry.get("result_message") or "",
            "no_visible_change": entry.get("no_visible_change", False),
            "hint": entry.get("hint") or "",
            "image_data_uri": entry.get("image_data_uri"),
        }
        if entry["tool_name"] == "report_finding":
            args = entry["args"]
            turn["finding_chips"].append(
                {
                    "severity": args.get("severity", "medium"),
                    "summary": args.get("summary", ""),
                    "detail": args.get("detail"),
                }
            )
        else:
            turn["action_chips"].append(chip)

    return [turns_by_step[step] for step in order]


_TEMPLATE = Template(r"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>VisionAgent run {{ run.run_id }}</title>
<style>
  @import url("https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600&family=Geist+Mono:wght@400;500&display=swap");
  :root {
    --canvas: #08090a; --surface-1: #0f1011; --surface-2: #141516; --surface-3: #18191a;
    --hairline: #23252a; --hairline-strong: #34343a;
    --ink: #f7f8f8; --ink-muted: #d0d6e0; --ink-subtle: #8a8f98;
    --accent-hover: #8f82ff; --accent-tint: rgba(110, 92, 246, .14);
    --success: #2fa95a; --success-tint: rgba(47, 169, 90, .14);
    --warning: #f0a92e; --warning-tint: rgba(240, 169, 46, .14);
    --danger: #e5484d; --danger-tint: rgba(229, 72, 77, .14); --danger-ink: #ff9b9d; --warning-ink: #f7c76b;
    --radius-sm: 6px; --radius-md: 8px; --radius-lg: 12px; --radius-pill: 9999px;
    --font-text: "Geist", -apple-system, system-ui, sans-serif;
    --font-mono: "Geist Mono", ui-monospace, "SF Mono", Menlo, monospace;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--canvas); color: var(--ink); font-family: var(--font-text);
    font-size: 14px; line-height: 1.5;
  }
  main { max-width: 900px; margin: 0 auto; padding: 48px 24px 96px; }
  h1 { font-size: 22px; font-weight: 500; margin: 0 0 4px; }
  .mono { font-family: var(--font-mono); }
  .meta { color: var(--ink-subtle); margin-bottom: 24px; line-height: 1.8; font-size: 13px; }
  .meta strong { color: var(--ink-muted); font-weight: 500; }
  code { font-family: var(--font-mono); background: var(--surface-2); padding: 0.1rem 0.35rem; border-radius: 4px; font-size: 12px; }

  .verdict-banner {
    display: flex; align-items: center; gap: 16px; padding: 16px 24px; border-radius: var(--radius-lg);
    border: 1px solid var(--hairline); background: var(--surface-1); flex-wrap: wrap; margin-bottom: 32px;
  }
  .verdict-label {
    font-family: var(--font-mono); font-size: 12px; letter-spacing: 0.6px; text-transform: uppercase;
    padding: 3px 9px; border-radius: var(--radius-pill); font-weight: 500;
  }
  .verdict-banner.pass .verdict-label { color: var(--success); background: var(--success-tint); }
  .verdict-banner.fail .verdict-label { color: var(--danger-ink); background: var(--danger-tint); }
  .verdict-banner.inconclusive .verdict-label { color: var(--warning-ink); background: var(--warning-tint); }
  .verdict-summary { color: var(--ink-muted); flex: 1; }
  .verdict-aborted { color: var(--ink-subtle); font-size: 12px; }

  .section-eyebrow {
    font-family: var(--font-mono); font-size: 12px; letter-spacing: 0.6px; text-transform: uppercase;
    color: var(--ink-subtle); margin: 0 0 12px;
  }

  .agent-feed { display: flex; flex-direction: column; gap: 10px; }
  .turn-card {
    background: var(--surface-1); border: 1px solid var(--hairline); border-radius: var(--radius-lg);
    padding: 14px 16px;
  }
  .turn-card-head { display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }
  .turn-card-avatar {
    width: 22px; height: 22px; border-radius: var(--radius-pill); background: var(--surface-3);
    display: flex; align-items: center; justify-content: center; flex: none; color: var(--accent-hover);
    font-size: 11px;
  }
  .turn-card-meta { font-family: var(--font-mono); font-size: 11px; color: var(--ink-subtle); }
  .turn-card-text { font-size: 14px; line-height: 1.6; color: var(--ink-muted); margin: 0 0 10px; white-space: pre-wrap; }

  .chip-row { display: flex; gap: 6px; flex-wrap: wrap; align-items: flex-start; }
  .action-chip {
    font-family: var(--font-mono); font-size: 11px; color: var(--ink-subtle); border: 1px solid var(--hairline);
    border-radius: var(--radius-pill); display: inline-block;
  }
  .action-chip > summary {
    padding: 3px 9px; cursor: pointer; list-style: none; display: inline-flex; align-items: center; gap: 5px;
  }
  .action-chip > summary::-webkit-details-marker { display: none; }
  .action-chip:hover { border-color: var(--hairline-strong); }
  .action-chip.fail { color: var(--danger-ink); border-color: rgba(229, 72, 77, .35); }
  .action-chip-details {
    margin: 0 8px 8px; padding: 8px 10px; background: var(--surface-2); border-radius: var(--radius-sm);
    font-family: var(--font-mono); font-size: 11px; color: var(--ink-subtle); white-space: pre-wrap; word-break: break-word;
  }
  .action-chip-frame { display: block; max-width: 220px; border-radius: var(--radius-sm); margin-top: 8px; border: 1px solid var(--hairline); }

  .finding-inset {
    display: flex; gap: 8px; align-items: flex-start; padding: 10px 12px; border-left: 2px solid var(--warning);
    background: var(--warning-tint); border-radius: 0 var(--radius-sm) var(--radius-sm) 0; margin-top: 10px;
  }
  .finding-inset.severity-high, .finding-inset.severity-critical { border-left-color: var(--danger); background: var(--danger-tint); }
  .finding-inset-icon { flex: none; margin-top: 1px; color: var(--warning); }
  .finding-inset.severity-high .finding-inset-icon, .finding-inset.severity-critical .finding-inset-icon { color: var(--danger); }
  .finding-inset-label { font-weight: 500; color: var(--ink); margin: 0 0 2px; font-size: 14px; }
  .finding-inset-label .sev { color: var(--ink-subtle); font-weight: 400; }
  .finding-inset-detail { font-size: 12px; color: var(--ink-subtle); margin: 0; }
</style>
</head>
<body>
<main>
  <h1>VisionAgent run <code>{{ run.run_id }}</code></h1>
  <div class="meta">
    <strong>Goal:</strong> {{ run.goal }}<br>
    <strong>Model:</strong> {{ run.model }} &middot; <strong>Device:</strong> {{ run.device.model or run.device.serial }} ({{ run.device.platform }})<br>
    <strong>Duration:</strong> {{ "%.1f"|format(run.duration_s) }}s &middot; <strong>Tool calls:</strong> {{ run.tool_calls_used }}
  </div>

  <div class="verdict-banner {{ run.outcome.verdict }}">
    <span class="verdict-label">{{ run.outcome.verdict|upper }}</span>
    <span class="verdict-summary">{{ run.outcome.summary }}</span>
    {% if run.aborted_reason %}<span class="verdict-aborted">Aborted: {{ run.aborted_reason }}</span>{% endif %}
  </div>

  <p class="section-eyebrow">Agent feed</p>
  <div class="agent-feed">
    {% for turn in turns %}
    <div class="turn-card">
      <div class="turn-card-head">
        <span class="turn-card-avatar">&#129302;</span>
        <span class="turn-card-meta">turn {{ turn.step }} &middot; {{ turn.elapsed }}</span>
      </div>
      {% if turn.text %}<p class="turn-card-text">{{ turn.text }}</p>{% endif %}
      {% if turn.action_chips %}
      <div class="chip-row">
        {% for chip in turn.action_chips %}
        <details class="action-chip {{ 'fail' if not chip.ok else '' }}">
          <summary>{{ chip.label }}{{ ' ✕' if not chip.ok else '' }}{{ ' · no change' if chip.no_visible_change else '' }}</summary>
          <div class="action-chip-details">{{ chip.args }}{% if chip.message %}
{{ chip.message }}{% endif %}{% if chip.hint %}
{{ chip.hint }}{% endif %}{% if chip.image_data_uri %}<img class="action-chip-frame" src="{{ chip.image_data_uri }}">{% endif %}</div>
        </details>
        {% endfor %}
      </div>
      {% endif %}
      {% for f in turn.finding_chips %}
      <div class="finding-inset severity-{{ f.severity }}">
        <span class="finding-inset-icon">&#9650;</span>
        <div>
          <p class="finding-inset-label">Finding <span class="sev">&middot; {{ f.severity|upper }}</span></p>
          <p class="finding-inset-detail">{{ f.summary }}</p>
          {% if f.detail %}<p class="finding-inset-detail">{{ f.detail }}</p>{% endif %}
        </div>
      </div>
      {% endfor %}
    </div>
    {% endfor %}
    {% if not turns %}<p class="turn-card-text">No steps recorded.</p>{% endif %}
  </div>
</main>
</body>
</html>
""")


def render_html(run_dir: str | Path) -> Path:
    """Reads `<run_dir>/run.json`, inlines every referenced frame as a base64
    data URI, and writes a single self-contained `<run_dir>/report.html` --
    shareable/openable with no dependency on the frames/ directory alongside it.
    """
    run_dir = Path(run_dir)
    payload = json.loads((run_dir / "run.json").read_text())

    for entry in payload["trace"]:
        frame_path = entry.get("frame")
        entry["image_data_uri"] = None
        if frame_path:
            data = (run_dir / frame_path).read_bytes()
            entry["image_data_uri"] = "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")

    turns = _group_into_turns(payload["trace"], payload["started_at"])
    html = _TEMPLATE.render(run=payload, turns=turns)
    out_path = run_dir / "report.html"
    out_path.write_text(html)
    return out_path
