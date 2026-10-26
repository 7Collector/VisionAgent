from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from PIL import Image

from visionagent.audit import judge as judge_mod
from visionagent.audit import orchestrator
from visionagent.audit.models import (
    ActionKind,
    AuditConfig,
    CheckKind,
    DesignRule,
    FindingSource,
    StepAction,
)
from visionagent.audit.orchestrator import merge_rules, run_audit
from visionagent.core.diagnostics import (
    ConditionUnsupported,
    CrashEvent,
    CrashKind,
    DeviceCondition,
    FrameStats,
    MemorySample,
)
from visionagent.core.models import ActionResult, DeviceInfo, Rect, Severity, UiNode, UiTree


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (100, 200), (250, 250, 250)).save(buf, format="PNG")
    return buf.getvalue()


def _tree() -> UiTree:
    return UiTree(nodes=[UiNode(element_id=1, class_name="Button", text="Go", bounds=Rect(left=0, top=0, right=50, bottom=50))])


class FakeDriver:
    platform = "android"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def info(self) -> DeviceInfo:
        return DeviceInfo(serial="emu-1", platform="android", model="Pixel Test", screen_width=100, screen_height=200)

    def stop_app(self, package: str) -> ActionResult:
        self.calls.append(("stop", package))
        return ActionResult(ok=True)

    def launch_app(self, package: str) -> ActionResult:
        self.calls.append(("launch", package))
        return ActionResult(ok=True)


class FakeDiagnostics:
    def __init__(self, unsupported: set[DeviceCondition] | None = None) -> None:
        self.unsupported = unsupported or set()
        self.applied: list[DeviceCondition] = []
        self.restores = 0
        self.order: list[str] = []

    def drain_crashes(self, package: str) -> list[CrashEvent]:
        self.order.append("drain")
        return []

    def density_dpi(self) -> int:
        return 320

    def cold_start_ms(self, package: str) -> int | None:
        self.order.append("cold_start")
        return 850

    def apply_condition(self, condition: DeviceCondition, package: str) -> None:
        if condition in self.unsupported:
            raise ConditionUnsupported(f"{condition.value} needs an emulator")
        self.applied.append(condition)

    def restore_conditions(self, package: str) -> None:
        self.restores += 1


class FakeExplorer:
    """Stands in for audit.explorer.Explorer: registers one screen + one
    transition in the (real) AppMapBuilder per run and fires the callbacks
    the way the real one does."""

    instances: ClassVar[list[FakeExplorer]] = []
    crash_headline = "java.lang.IllegalStateException: boom"
    behaviour: ClassVar[dict[DeviceCondition, Any]] = {}

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        FakeExplorer.instances.append(self)

    async def run(self) -> Any:
        k = self.kwargs
        condition: DeviceCondition = k["condition"]
        exc = FakeExplorer.behaviour.get(condition)
        if exc is not None:
            raise exc
        app_map = k["app_map"]
        evidence = k["evidence"]
        n = len(app_map.map.screens) + 1
        shot = evidence.save_screen(f"s{n:03d}", _png())
        screen = app_map.add_screen(
            fingerprint=f"fp{n}", title=f"Home {n}", activity="Main", screenshot=shot,
            width=100, height=200, condition=condition, tree=_tree(),
        )
        k["on_screen"](screen, _tree(), _png())
        frames = evidence.save_burst(len(app_map.map.transitions), [_png()] * 3)
        t = app_map.add_transition(
            from_screen=screen.id, to_screen=screen.id, action=StepAction(kind=ActionKind.BACK),
            frames=frames, frame_times_ms=[0, 300, 600], settle_ms=600,
            frame_stats=FrameStats(total_frames=40, janky_frames=10), condition=condition,
        )
        k["on_transition"](t, [_png()] * 3)
        k["on_crash"](
            CrashEvent(kind=CrashKind.CRASH, package="com.example", timestamp=1.0, headline=FakeExplorer.crash_headline),
            screen.id,
        )
        await asyncio.sleep(0)
        return SimpleNamespace(
            status="completed", reason="", actions=7, screens=[screen.id], duration_s=12.0,
            memory=[MemorySample(timestamp=1, total_pss_kb=100_000), MemorySample(timestamp=2, total_pss_kb=130_000)],
        )


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeExplorer.instances = []
    FakeExplorer.behaviour = {}
    FakeExplorer.crash_headline = "java.lang.IllegalStateException: boom"
    monkeypatch.setattr(orchestrator, "_make_explorer", lambda **kw: FakeExplorer(**kw))
    monkeypatch.setattr(orchestrator, "POST_LAUNCH_WAIT_S", 0)
    monkeypatch.setattr(
        orchestrator,
        "_builtin_rules",
        lambda: [
            DesignRule(id="BASE-TOUCH-01", title="builtin touch", check=CheckKind.MIN_TOUCH_TARGET),
            DesignRule(id="BASE-JANK-01", title="builtin jank", check=CheckKind.JANK),
        ],
    )
    # Keep the judge's sibling seams deterministic; the judge itself is real.
    monkeypatch.setattr(judge_mod, "_run_checks", lambda *a: [])
    monkeypatch.setattr(judge_mod, "_check_jank", lambda stats, rule: None)
    monkeypatch.setattr(judge_mod, "_learn_conventions", lambda samples, dpi: ([], []))


async def _audit(tmp_path: Path, **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "driver": FakeDriver(),
        "diagnostics": FakeDiagnostics(),
        "config": AuditConfig(package="com.example"),
        "rules": [],
        "audit_dir": tmp_path / "a1",
        "audit_id": "a1",
    }
    kwargs.update(overrides)
    return await run_audit(**kwargs)


class TestMergeRules:
    def test_later_lists_override_by_id(self) -> None:
        base = [DesignRule(id="A", title="a"), DesignRule(id="B", title="b")]
        merged = merge_rules(base, [DesignRule(id="B", title="team b"), DesignRule(id="C", title="c")])
        assert [(r.id, r.title) for r in merged] == [("A", "a"), ("B", "team b"), ("C", "c")]


class TestRunAudit:
    async def test_condition_matrix(self, tmp_path: Path) -> None:
        diag = FakeDiagnostics(unsupported={DeviceCondition.DARK_MODE})
        progress: list[str] = []
        config = AuditConfig(
            package="com.example",
            conditions=[DeviceCondition.DEFAULT, DeviceCondition.DARK_MODE, DeviceCondition.FONT_LARGE],
        )
        team = [DesignRule(id="BASE-TOUCH-01", title="team touch", check=CheckKind.MIN_TOUCH_TARGET, params={"min_dp": 44})]
        report = await _audit(tmp_path, diagnostics=diag, config=config, rules=team, on_progress=progress.append)

        assert [(c.condition, c.status) for c in report.conditions] == [
            (DeviceCondition.DEFAULT, "completed"),
            (DeviceCondition.DARK_MODE, "skipped"),
            (DeviceCondition.FONT_LARGE, "completed"),
        ]
        assert "emulator" in report.conditions[1].reason
        assert diag.applied == [DeviceCondition.FONT_LARGE]  # DEFAULT isn't "applied"
        assert diag.restores == 3  # always restored, even for the skipped one
        assert [i.kwargs["condition"] for i in FakeExplorer.instances] == [DeviceCondition.DEFAULT, DeviceCondition.FONT_LARGE]
        # one app map + one judge shared across conditions
        assert len({id(i.kwargs["app_map"]) for i in FakeExplorer.instances}) == 1
        assert [s.id for s in report.app_map.screens] == ["s001", "s002"]

        default = report.conditions[0]
        assert default.screens == 1 and default.actions == 7
        assert default.perf.cold_start_ms == 850
        assert default.perf.memory_growth_kb == 30_000
        assert default.perf.worst_transitions == [0]
        assert default.perf.median_settle_ms == 600
        assert report.conditions[2].perf.worst_transitions == [1]

        rules = {r.id: r for r in report.rules}
        assert rules["BASE-TOUCH-01"].title == "team touch"
        assert "BASE-JANK-01" in rules

        assert len(report.crashes) == 2
        crash_findings = [f for f in report.findings if f.source == FindingSource.CRASH]
        # the same crash under two conditions is one root cause, seen twice
        [crash] = crash_findings
        assert crash.severity == Severity.CRITICAL and crash.occurrences == 2
        assert len({loc.condition for loc in crash.locations}) == 2
        assert report.findings[0].id == "F001"

        audit_dir = tmp_path / "a1"
        on_disk = json.loads((audit_dir / "audit.json").read_text())
        assert on_disk["audit_id"] == "a1"
        assert (audit_dir / "audit.html").is_file()
        assert report.device["model"] == "Pixel Test"
        assert any("model review was off" in n.lower() for n in report.notes)
        assert any("s001" in p for p in progress)

    async def test_explorer_failure_aborts_only_that_condition(self, tmp_path: Path) -> None:
        FakeExplorer.behaviour = {DeviceCondition.DEFAULT: RuntimeError("device went away")}
        config = AuditConfig(package="com.example", conditions=[DeviceCondition.DEFAULT, DeviceCondition.RTL])
        diag = FakeDiagnostics()
        report = await _audit(tmp_path, diagnostics=diag, config=config)
        assert [c.status for c in report.conditions] == ["aborted", "completed"]
        assert "device went away" in report.conditions[0].reason
        assert diag.restores == 2

    async def test_interrupt_while_judging_still_writes_partial_report(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def interrupted_finalize(self: Any, **kwargs: Any) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(orchestrator.Judge, "finalize", interrupted_finalize)
        with pytest.raises(asyncio.CancelledError):
            await _audit(tmp_path)
        on_disk = json.loads((tmp_path / "a1" / "audit.json").read_text())
        assert on_disk["conditions"][0]["condition"] == "default"
        assert any("interrupted while judging" in n for n in on_disk["notes"])
        assert [f["id"] for f in on_disk["findings"]] == [f"F{i:03d}" for i in range(1, len(on_disk["findings"]) + 1)]
        assert on_disk["findings"]  # the crash/jank found before the interrupt survive

    async def test_crash_baseline_taken_before_first_cold_start(self, tmp_path: Path) -> None:
        # drain_crashes' first call is a baseline; if the explorer made it,
        # a crash during the cold start would be absorbed, never reported.
        diag = FakeDiagnostics()
        await _audit(tmp_path, diagnostics=diag)
        assert diag.order[:2] == ["drain", "cold_start"]

    async def test_without_diagnostics(self, tmp_path: Path) -> None:
        driver = FakeDriver()
        config = AuditConfig(package="com.example", conditions=[DeviceCondition.DEFAULT, DeviceCondition.DARK_MODE])
        report = await _audit(tmp_path, driver=driver, diagnostics=None, config=config)
        assert driver.calls == [("stop", "com.example"), ("launch", "com.example")]
        assert [c.status for c in report.conditions] == ["completed", "skipped"]
        assert report.conditions[0].perf.cold_start_ms is None
        assert any("420dpi" in n for n in report.notes)

    async def test_cancellation_restores_and_writes_partial_report(self, tmp_path: Path) -> None:
        FakeExplorer.behaviour = {DeviceCondition.FONT_HUGE: asyncio.CancelledError()}
        diag = FakeDiagnostics()
        config = AuditConfig(package="com.example", conditions=[DeviceCondition.DEFAULT, DeviceCondition.FONT_HUGE])
        with pytest.raises(asyncio.CancelledError):
            await _audit(tmp_path, diagnostics=diag, config=config)
        assert diag.restores == 2
        on_disk = json.loads((tmp_path / "a1" / "audit.json").read_text())
        assert [c["condition"] for c in on_disk["conditions"]] == ["default"]
        assert any("partial report" in n for n in on_disk["notes"])
        assert (tmp_path / "a1" / "audit.html").is_file()

    async def test_credentials_never_reach_disk(self, tmp_path: Path) -> None:
        FakeExplorer.crash_headline = "LoginException: bad password hunter2-secret"
        report = await _audit(tmp_path, credentials={"password": "hunter2-secret"})
        raw = (tmp_path / "a1" / "audit.json").read_text() + (tmp_path / "a1" / "audit.html").read_text()
        assert "hunter2-secret" not in raw
        assert "<password>" in report.crashes[0].headline

    async def test_navigator_built_only_with_a_model(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        built: list[Any] = []
        monkeypatch.setattr(orchestrator, "_make_navigator", lambda vision: built.append(vision) or "NAV")
        await _audit(tmp_path)
        assert FakeExplorer.instances[-1].kwargs["navigator"] is None
        vision = SimpleNamespace(model="m")
        await _audit(tmp_path, navigator_vision=vision, audit_dir=tmp_path / "a2", credentials={"pin": "1234"})
        assert built == [vision]
        assert FakeExplorer.instances[-1].kwargs["navigator"] == "NAV"
        assert FakeExplorer.instances[-1].kwargs["credentials"] == {"pin": "1234"}
