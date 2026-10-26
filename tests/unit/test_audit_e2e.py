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
    """Flags the same two problems on every screen review -- one real, one
    a false positive the verification pass must reject -- and returns
    nothing for animation/consistency prompts. Records every prompt."""

    model = "fake-vision"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, images: list[bytes], *, system: str = "") -> dict[str, Any]:
        self.prompts.append(prompt)
        if prompt.startswith("Verify this reported"):
            if "Gesture bar" in prompt:
                return {"verdict": "rejected", "reason": "That is the system navigation bar.", "confidence": 0.9}
            return {"verdict": "confirmed", "reason": "The title is visibly lighter.", "confidence": 0.8}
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
                    },
                    {
                        "title": "Gesture bar overlaps the content",
                        "detail": "A bar covers the bottom of the screen.",
                        "severity": "medium",
                        "rule_id": None,
                        "element_ids": [],
                        "box_2d": [950, 0, 1000, 1000],
                        "confidence": 0.8,
                    },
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

    # Grouping: the same model complaint on every screen is ONE finding,
    # listing every place it was seen.
    header = [f for f in report.findings if f.title == "Header is visually weaker than body text"]
    assert len(header) == 1
    [header_f] = header
    assert header_f.occurrences >= 2 and len(header_f.locations) >= 2
    assert header_f.locations[0].screen_id == header_f.screen_id
    # Verification: confirmed findings are marked, rejected ones dropped and counted.
    assert header_f.verified is True and header_f.verification_note
    assert not any("Gesture bar" in f.title for f in report.findings)
    assert any("1 of 2 model/animation findings were rejected" in n for n in report.notes)
    # No exact duplicates, ever.
    keys = [(f.source, f.rule_id, f.title, f.detail) for f in report.findings]
    assert len(keys) == len(set(keys))
    # Impact: every finding is scored and explained; order is severity, then impact.
    rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    assert all(f.impact is not None and f.impact_reason for f in report.findings)
    order = [(rank[f.severity.value], -(f.impact or 0)) for f in report.findings]
    assert order == sorted(order)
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
    assert "verified" in html and "Why this rank" in html
    assert "data:image/jpeg;base64," in html
