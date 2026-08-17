from __future__ import annotations

import json

from visionagent.core.models import DeviceInfo, Finding, RunOutcome, Severity, TraceEntry, Verdict
from visionagent.core.session import SessionResult
from visionagent.reporting.html import render_html
from visionagent.reporting.trace import TraceWriter


def make_result() -> SessionResult:
    trace = [
        TraceEntry(
            index=0,
            tool_name="tap",
            args={"element_id": 1},
            result_ok=True,
            result_message="",
            ui_hierarchy_digest="abc123",
            timestamp=1.0,
        ),
        TraceEntry(
            index=1,
            tool_name="report_finding",
            args={"severity": "high", "summary": "found a bug", "detail": "details here"},
            result_ok=True,
            result_message="",
            ui_hierarchy_digest="abc123",
            timestamp=1.5,
        ),
        TraceEntry(
            index=2,
            tool_name="finish",
            args={"verdict": "pass", "summary": "worked"},
            result_ok=True,
            result_message="run finished",
            ui_hierarchy_digest="abc123",
            timestamp=2.0,
        ),
    ]
    frames = [b"\xff\xd8fake-jpeg-bytes", None, None]
    return SessionResult(
        outcome=RunOutcome(verdict=Verdict.PASS, summary="worked"),
        findings=[Finding(severity=Severity.HIGH, summary="found a bug", detail="details here")],
        trace=trace,
        frames=frames,
        tool_calls_used=2,
        aborted_reason=None,
    )


def test_trace_writer_writes_run_json_and_frame(tmp_path) -> None:
    writer = TraceWriter(tmp_path)
    device = DeviceInfo(serial="emulator-5554", platform="android", screen_width=1080, screen_height=2400)

    run_dir = writer.write(
        goal="sign in and check the profile screen",
        model="gemini-3.1-flash-live-preview",
        device=device,
        result=make_result(),
        started_at=100.0,
        finished_at=105.0,
        run_id="test-run",
    )

    assert run_dir == tmp_path / "test-run"
    payload = json.loads((run_dir / "run.json").read_text())

    assert payload["outcome"]["verdict"] == "pass"
    assert payload["duration_s"] == 5.0
    assert len(payload["findings"]) == 1
    assert payload["trace"][0]["frame"] == "frames/0000_tap.jpg"
    assert payload["trace"][1]["frame"] is None
    assert (run_dir / "frames" / "0000_tap.jpg").read_bytes() == b"\xff\xd8fake-jpeg-bytes"
    assert not (run_dir / "frames" / "0002_finish.jpg").exists()


def test_render_html_embeds_frames_as_base64_and_is_self_contained(tmp_path) -> None:
    writer = TraceWriter(tmp_path)
    device = DeviceInfo(serial="emulator-5554", platform="android", screen_width=1080, screen_height=2400)
    run_dir = writer.write(
        goal="sign in and check the profile screen",
        model="gemini-3.1-flash-live-preview",
        device=device,
        result=make_result(),
        started_at=100.0,
        finished_at=105.0,
        run_id="test-run",
    )

    report_path = render_html(run_dir)
    html = report_path.read_text()

    assert "sign in and check the profile screen" in html
    assert "PASS" in html
    assert "found a bug" in html
    assert "data:image/jpeg;base64," in html
    # self-contained: no reference back to the frames/ directory as a src path
    assert "frames/0000_tap.jpg" not in html
