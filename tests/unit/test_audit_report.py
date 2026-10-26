from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from PIL import Image

from visionagent.audit.evidence import EvidenceStore
from visionagent.audit.models import (
    ActionKind,
    AppMap,
    AuditConfig,
    AuditFinding,
    AuditReport,
    CheckKind,
    ConditionResult,
    DesignRule,
    ElementRef,
    FindingLocation,
    FindingSource,
    LearnedRule,
    PerfSummary,
    Screen,
    StepAction,
    Transition,
)
from visionagent.core.diagnostics import (
    CrashEvent,
    CrashKind,
    DeviceCondition,
    FrameStats,
    MemorySample,
)
from visionagent.core.models import Rect, Severity
from visionagent.reporting.audit_report import (
    THUMB_MAX_DIM,
    describe_action,
    render_audit_html,
    write_audit,
)


def _jpeg(w: int = 1080, h: int = 2400, color: tuple[int, int, int] = (30, 30, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def audit_dir(tmp_path: Path) -> Path:
    d = tmp_path / "audit-1"
    store = EvidenceStore(d)
    s1 = store.save_screen("s001", _jpeg())
    s2 = store.save_screen("s002", _jpeg(color=(200, 200, 200)))
    frames = store.save_burst(0, [_jpeg() for _ in range(3)])
    annotated = store.save_annotated("F001", _jpeg(color=(255, 0, 0)))

    tap = StepAction(kind=ActionKind.TAP, element=ElementRef(key="button|settings", label="Settings"))
    report = AuditReport(
        audit_id="audit-1",
        package="com.example",
        device={"serial": "emu-1", "platform": "android", "model": "Pixel Test", "os_version": "15",
                "screen_width": 1080, "screen_height": 2400},
        config=AuditConfig(package="com.example", judge_model="some-model"),
        started_at=1_700_000_000.0,
        finished_at=1_700_000_125.0,
        rules=[DesignRule(id="DS-BTN-01", title="Buttons are purple", description="Primary = #6E5CF6", check=CheckKind.MODEL)],
        app_map=AppMap(
            package="com.example",
            root_screen="s001",
            screens=[
                Screen(id="s001", fingerprint="a", title="Home", screenshot=s1, width=1080, height=2400),
                Screen(id="s002", fingerprint="b", title="Settings <beta>", screenshot=s2, width=1080, height=2400),
            ],
            transitions=[
                Transition(index=0, from_screen="s001", to_screen="s002", action=tap, frames=frames,
                           frame_times_ms=[0, 200, 400], settle_ms=400,
                           frame_stats=FrameStats(total_frames=30, janky_frames=9, p90_ms=40.0)),
            ],
        ),
        findings=[
            AuditFinding(
                id="F001", source=FindingSource.DETERMINISTIC, severity=Severity.CRITICAL,
                title="<script>alert(1)</script> clipped", detail="Text is cut off", rule_id="BASE-TRUNC-01",
                screen_id="s002", bbox=Rect(left=0, top=0, right=10, bottom=10), evidence=[annotated, s2],
                repro_steps=["Launch com.example", 'Tap "Settings"'], occurrences=3,
            ),
            AuditFinding(
                id="F002", source=FindingSource.PERFORMANCE, severity=Severity.MEDIUM, title="Janky transition",
                rule_id="BASE-JANK-01", screen_id="s001", transition_index=0, evidence=frames,
            ),
            AuditFinding(
                id="F003", source=FindingSource.MODEL, severity=Severity.MEDIUM, title="Weak hierarchy",
                screen_id="s001", evidence=[s1], confidence=0.7, condition=DeviceCondition.DARK_MODE,
            ),
        ],
        learned_rules=[
            LearnedRule(
                id="LRN-01", description="Buttons are 48dp tall", role="button", attribute="height_dp",
                majority_value="48", support=0.92, samples=25, outliers=2,
                suggested_rule=DesignRule(id="LRN-01", title="Buttons are 48dp tall", check=CheckKind.BUTTON_SIZE,
                                          params={"min_height_dp": 48, "max_height_dp": 48}),
            )
        ],
        crashes=[CrashEvent(kind=CrashKind.ANR, package="com.example", timestamp=1_700_000_050.0,
                            headline="ANR in com.example", log_excerpt="main thread blocked")],
        conditions=[
            ConditionResult(
                condition=DeviceCondition.DEFAULT, status="completed", screens=2, actions=9, duration_s=100.0,
                perf=PerfSummary(cold_start_ms=812, memory_growth_kb=2048, worst_transitions=[0], median_settle_ms=400,
                                 memory=[MemorySample(timestamp=1, total_pss_kb=102400),
                                         MemorySample(timestamp=2, total_pss_kb=104448)]),
            ),
            ConditionResult(condition=DeviceCondition.SLOW_NETWORK, status="skipped", reason="emulator only"),
        ],
        notes=["Model review of s009 failed: 503"],
    )
    write_audit(report, d)
    return d


class TestWriteAudit:
    def test_round_trips(self, audit_dir: Path) -> None:
        raw = json.loads((audit_dir / "audit.json").read_text())
        assert AuditReport.model_validate(raw).audit_id == "audit-1"


class TestRenderAuditHtml:
    def test_sections_and_content(self, audit_dir: Path) -> None:
        html = render_audit_html(audit_dir).read_text()
        for anchor in ('id="findings"', 'id="crashes"', 'id="performance"', 'id="learned"',
                       'id="screens"', 'id="rules"', 'id="notes"'):
            assert anchor in html
        assert "com.example" in html and "Pixel Test" in html
        assert "2m 05s" in html  # duration
        assert "slow_network" in html and "emulator only" in html  # skipped condition + reason
        assert "812ms" in html  # cold start
        assert "seen 3" in html  # occurrences
        assert "<li>Launch com.example</li>" in html  # repro steps as an ordered list
        assert "ANR in com.example" in html and "main thread blocked" in html
        assert "&#34;min_height_dp&#34;: 48" in html  # suggested rule JSON (escaped in <pre>)
        assert 'tap &#34;Settings&#34; &rarr; s002' in html  # screen map outgoing edge
        assert "DS-BTN-01" in html
        assert "Model review of s009 failed" in html
        assert "jank 30%" in html

    def test_findings_ordered_by_severity(self, audit_dir: Path) -> None:
        html = render_audit_html(audit_dir).read_text()
        assert html.index("F001") < html.index("F002")
        assert html.index("sev-critical") < html.index("sev-medium")

    def test_everything_is_escaped(self, audit_dir: Path) -> None:
        html = render_audit_html(audit_dir).read_text()
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert "Settings &lt;beta&gt;" in html

    def test_self_contained_images(self, audit_dir: Path) -> None:
        html = render_audit_html(audit_dir).read_text()
        assert html.count('src="data:image/jpeg;base64,') >= 2 + 3  # screen thumbs + frame strip
        assert "screens/s001.jpg" not in html
        assert "annotated/F001.jpg" not in html

    def test_thumbnails_are_downscaled(self, audit_dir: Path) -> None:
        html = render_audit_html(audit_dir).read_text()
        # A full-res screenshot inlined for every use would be far bigger.
        assert len(html) < 400_000
        assert THUMB_MAX_DIM < 1080

    def test_missing_evidence_does_not_break_render(self, audit_dir: Path) -> None:
        (audit_dir / "screens" / "s001.jpg").unlink()
        html = render_audit_html(audit_dir).read_text()
        assert "Home" in html


class TestGroupedFindings:
    def test_locations_verified_and_impact_render(self, audit_dir: Path) -> None:
        report = AuditReport.model_validate_json((audit_dir / "audit.json").read_text())
        f = report.findings[0]
        f.occurrences = 4
        f.locations = [
            FindingLocation(screen_id="s002", bbox=f.bbox, evidence="screens/s002.jpg", label="Units", detail="3.82:1"),
            FindingLocation(screen_id="s001", evidence="screens/s001.jpg", label="About <app>", detail="3.86:1",
                            condition=DeviceCondition.DARK_MODE, occurrences=3),
        ]
        f.impact, f.impact_reason, f.base_severity = 0.73, "medium base; on the root screen; raised to high", Severity.MEDIUM
        f.severity = Severity.HIGH
        model = report.findings[2]
        model.verified, model.verification_note = True, "The heading is visibly lighter."
        write_audit(report, audit_dir)

        html = render_audit_html(audit_dir).read_text()
        assert "4&times; on 2 screens" in html
        assert 'href="#screen-s001"' in html and "About &lt;app&gt;" in html and "3.86:1" in html
        assert "dark_mode" in html
        assert "impact 73" in html and "Why this rank: medium base; on the root screen" in html
        assert "raised from medium" in html
        assert "badge-verified" in html and "The heading is visibly lighter." in html
        # the other screen it happens on is shown as a thumbnail
        card = html[html.index('id="F001"'):html.index('id="F002"')]
        assert card.count('src="data:image/jpeg;base64,') == 2

    def test_old_reports_without_new_fields_still_render(self, audit_dir: Path) -> None:
        raw = json.loads((audit_dir / "audit.json").read_text())
        for f in raw["findings"]:
            for k in ("locations", "verified", "impact", "impact_reason", "base_severity", "group_key",
                      "element_key", "metrics", "verification_note"):
                f.pop(k, None)
        (audit_dir / "audit.json").write_text(json.dumps(raw))
        html = render_audit_html(audit_dir).read_text()
        assert "Weak hierarchy" in html and "Why this rank" not in html


def test_describe_action() -> None:
    assert describe_action(StepAction(kind=ActionKind.BACK)) == "back"
    assert describe_action(StepAction(kind=ActionKind.SCROLL, direction="down")) == "scroll down"
    assert describe_action(StepAction(kind=ActionKind.INPUT, element=ElementRef(key="k", label="Email"))) == 'type into "Email"'
