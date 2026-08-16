from __future__ import annotations

import base64
import json
from pathlib import Path

from jinja2 import Template

_TEMPLATE = Template(r"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>VisionAgent run {{ run.run_id }}</title>
<style>
  body { font-family: system-ui, sans-serif; margin: 0; padding: 2rem; background: #0b0d12; color: #e6e8ee; }
  h1 { font-size: 1.25rem; }
  h2 { font-size: 1rem; color: #9aa4b2; margin-top: 2rem; }
  .meta { color: #9aa4b2; margin-bottom: 1.5rem; line-height: 1.6; }
  .verdict { display: inline-block; padding: 0.2rem 0.6rem; border-radius: 4px; font-weight: 600; }
  .verdict.pass { background: #14532d; color: #86efac; }
  .verdict.fail { background: #5b1414; color: #fca5a5; }
  .verdict.inconclusive { background: #4a3a10; color: #fde68a; }
  .findings { margin: 1.5rem 0; }
  .finding { border-left: 3px solid #f59e0b; padding: 0.5rem 1rem; margin-bottom: 0.5rem; background: #16181f; }
  .finding.critical, .finding.high { border-color: #ef4444; }
  .timeline { display: flex; flex-direction: column; gap: 1rem; }
  .step { display: flex; gap: 1rem; background: #12141b; border-radius: 8px; padding: 1rem; align-items: flex-start; }
  .step img { max-width: 320px; border-radius: 6px; border: 1px solid #262a35; }
  .step .body { flex: 1; }
  .tool { font-weight: 600; }
  .ok { color: #86efac; }
  .fail { color: #fca5a5; }
  code { background: #1c1f27; padding: 0.1rem 0.35rem; border-radius: 4px; }
</style>
</head>
<body>
  <h1>VisionAgent run <code>{{ run.run_id }}</code></h1>
  <div class="meta">
    Goal: {{ run.goal }}<br>
    Model: {{ run.model }} &middot; Device: {{ run.device.model or run.device.serial }} ({{ run.device.platform }})<br>
    Duration: {{ "%.1f"|format(run.duration_s) }}s &middot; Tool calls: {{ run.tool_calls_used }}
    {% if run.aborted_reason %}<br><strong>Aborted:</strong> {{ run.aborted_reason }}{% endif %}
  </div>

  <div>
    <span class="verdict {{ run.outcome.verdict }}">{{ run.outcome.verdict|upper }}</span>
    <p>{{ run.outcome.summary }}</p>
  </div>

  {% if run.findings %}
  <div class="findings">
    <h2>Findings</h2>
    {% for f in run.findings %}
    <div class="finding {{ f.severity }}">
      <strong>[{{ f.severity|upper }}]</strong> {{ f.summary }}
      {% if f.detail %}<div>{{ f.detail }}</div>{% endif %}
    </div>
    {% endfor %}
  </div>
  {% endif %}

  <h2>Timeline</h2>
  <div class="timeline">
    {% for step in run.trace %}
    <div class="step">
      {% if step.image_data_uri %}<img src="{{ step.image_data_uri }}">{% endif %}
      <div class="body">
        <div class="tool">{{ step.index }}. {{ step.tool_name }}
          <span class="{{ 'ok' if step.result_ok else 'fail' }}">{{ 'ok' if step.result_ok else 'FAILED' }}</span>
        </div>
        <div>args: <code>{{ step.args }}</code></div>
        {% if step.result_message %}<div>{{ step.result_message }}</div>{% endif %}
      </div>
    </div>
    {% endfor %}
  </div>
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

    for step in payload["trace"]:
        frame_path = step.get("frame")
        step["image_data_uri"] = None
        if frame_path:
            data = (run_dir / frame_path).read_bytes()
            step["image_data_uri"] = "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")

    html = _TEMPLATE.render(run=payload)
    out_path = run_dir / "report.html"
    out_path.write_text(html)
    return out_path
