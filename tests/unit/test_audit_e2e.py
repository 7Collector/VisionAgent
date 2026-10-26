from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests.unit.test_audit_explorer import PKG, FakeApp, FakeAppDriver, FakeClock, FakeDiagnostics
from visionagent.audit.models import AuditConfig, FindingSource
from visionagent.audit.orchestrator import run_audit
from visionagent.core.diagnostics import DeviceCondition
from visionagent.reporting.audit_report import render_audit_html

# The other audit tests each fake their neighbours; this one wires the real
# Explorer + AppMapBuilder + Judge + checks + learn + annotate + report
# together through run_audit, faking only the device and the model boundary
# -- the same "fake the transport, not the logic" rule as the rest of the suite.


class ScriptedVision:
    """Flags one problem on every screen review; returns nothing for
    animation/consistency prompts. Records every prompt it was sent."""

    model = "fake-vision"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, images: list[bytes], *, system: str = "") -> dict[str, Any]:
        self.prompts.append(prompt)
        if "UI HIERARCHY" in prompt.upper():
            return {
                "findings": [
                    {
                        "title": "Header is visually weaker than body text",
                        "detail": "The screen title has less emphasis than list content.",
                        "severity": "low",
                        "rule_id": None,
                        "element_ids": [1],
                        "box_2d": None,
                        "confidence": 0.9,
                    }
                ]
            }
        return {"findings": []}


async def test_full_audit_pipeline_produces_report(tmp_path: Path) -> None:
    app = FakeApp()
    driver = FakeAppDriver(app, FakeClock())
    diag = FakeDiagnostics(app)
    vision = ScriptedVision()
    audit_dir = tmp_path / "audit"

    report = await run_audit(
        driver=driver,
        diagnostics=diag,
        config=AuditConfig(
            package=PKG,
            conditions=[DeviceCondition.DEFAULT, DeviceCondition.DARK_MODE],
            max_actions=40,
        ),
        rules=[],
        audit_dir=audit_dir,
        audit_id="e2e",
        judge_vision=vision,
    )

    assert not app.forbidden_taps
    assert [c.condition for c in report.conditions] == [DeviceCondition.DEFAULT, DeviceCondition.DARK_MODE]
    assert all(c.status != "skipped" for c in report.conditions)
    assert len(report.app_map.screens) >= 4
    assert report.app_map.transitions

    sources = {f.source for f in report.findings}
    assert FindingSource.MODEL in sources
    # Every finding is citeable: an id, and a screenshot for screen-level ones.
    assert [f.id for f in report.findings] == [f"F{i:03d}" for i in range(1, len(report.findings) + 1)]
    for f in report.findings:
        if f.screen_id and f.source in (FindingSource.MODEL, FindingSource.DETERMINISTIC):
            assert f.evidence and (audit_dir / f.evidence[0]).is_file()
            assert f.repro_steps and f.repro_steps[0].startswith("Launch")

    saved = json.loads((audit_dir / "audit.json").read_text())
    assert saved["audit_id"] == "e2e"
    html_path = render_audit_html(audit_dir)
    html = html_path.read_text()
    assert "Header is visually weaker than body text" in html
    assert "data:image/jpeg;base64," in html
