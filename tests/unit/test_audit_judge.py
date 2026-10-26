from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from visionagent.audit import judge as judge_mod
from visionagent.audit.evidence import EvidenceStore
from visionagent.audit.judge import Judge
from visionagent.audit.models import (
    ActionKind,
    CheckKind,
    DesignRule,
    ElementRef,
    FindingSource,
    LearnedRule,
    Screen,
    StepAction,
    Transition,
)
from visionagent.core.diagnostics import CrashEvent, CrashKind, DeviceCondition, FrameStats
from visionagent.core.models import Rect, Severity, UiNode, UiTree
from visionagent.llm.vision import VisionModelError

W, H = 100, 200


@dataclass
class FakeViolation:
    rule_id: str
    severity: Severity
    title: str
    detail: str
    bbox: Rect | None
    element_key: str


@dataclass
class FakeOutlier:
    learned_rule_id: str
    screen_id: str
    bbox: Rect
    element_key: str
    detail: str


class FakeAppMap:
    def __init__(self) -> None:
        self.map = SimpleNamespace(screens=[], transitions=[])

    def repro_steps(self, screen_id: str, extra: StepAction | None = None) -> list[str]:
        steps = ["Launch com.example", f"Navigate to {screen_id}"]
        if extra is not None:
            steps.append(f"{extra.kind.value}")
        return steps


class FakeVision:
    """Routes on prompt content so screen / animation / consistency calls
    can be scripted independently. A value that's an Exception is raised."""

    model = "fake-vision"

    def __init__(self, *, screen: Any = None, animation: Any = None, consistency: Any = None) -> None:
        self.replies = {"screen": screen, "animation": animation, "consistency": consistency}
        self.calls: list[tuple[str, str, int]] = []

    async def generate_json(self, prompt: str, images: list[bytes], *, system: str = "") -> dict[str, Any]:
        if prompt.startswith("Review this screen"):
            kind = "screen"
        elif "frames captured" in prompt:
            kind = "animation"
        else:
            kind = "consistency"
        self.calls.append((kind, prompt, len(images)))
        reply = self.replies[kind]
        if isinstance(reply, BaseException):
            raise reply
        return reply if reply is not None else {"findings": []}


def _png(color: tuple[int, int, int] = (240, 240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (W, H), color).save(buf, format="PNG")
    return buf.getvalue()


def _tree() -> UiTree:
    return UiTree(
        nodes=[
            UiNode(element_id=1, class_name="android.widget.Button", text="OK", bounds=Rect(left=10, top=10, right=50, bottom=30)),
            UiNode(element_id=2, class_name="android.widget.TextView", text="Hi", bounds=Rect(left=60, top=100, right=90, bottom=140)),
        ]
    )


def _screen(sid: str, fp: str = "", condition: DeviceCondition = DeviceCondition.DEFAULT, title: str = "") -> Screen:
    return Screen(id=sid, fingerprint=fp or f"fp-{sid}", title=title or sid.upper(), width=W, height=H, condition=condition)


RULES = [
    DesignRule(id="BASE-TOUCH-01", title="Touch", check=CheckKind.MIN_TOUCH_TARGET),
    DesignRule(id="DS-1", title="Primary buttons are purple", description="...", check=CheckKind.MODEL),
    DesignRule(id="JANK-1", title="Smooth transitions", check=CheckKind.JANK, severity=Severity.MEDIUM),
]


@pytest.fixture
def evidence(tmp_path: Path) -> EvidenceStore:
    return EvidenceStore(tmp_path)


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(violations=[], jank=None, learned=([], []), learn_calls=[], annotate_calls=[])

    def fake_run_checks(tree, image, dpi, w, h, rules):
        return list(state.violations)

    def fake_check_jank(stats, rule):
        return state.jank

    def fake_learn(samples, dpi):
        state.learn_calls.append([s[0] for s in samples])
        return state.learned

    def fake_annotate(image_bytes, boxes):
        state.annotate_calls.append(boxes)
        return b"\xff\xd8annotated"

    monkeypatch.setattr(judge_mod, "_run_checks", fake_run_checks)
    monkeypatch.setattr(judge_mod, "_check_jank", fake_check_jank)
    monkeypatch.setattr(judge_mod, "_learn_conventions", fake_learn)
    monkeypatch.setattr(judge_mod, "_annotate", fake_annotate)
    monkeypatch.setattr(judge_mod, "_element_key", lambda node, w, h: f"key-{node.element_id}")
    return state


def _judge(evidence: EvidenceStore, vision: Any = None) -> Judge:
    return Judge(rules=RULES, evidence=evidence, density_dpi=420, app_map=FakeAppMap(), vision=vision)


class TestDeterministic:
    async def test_violation_becomes_annotated_finding(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        box = Rect(left=10, top=10, right=50, bottom=30)
        seams.violations = [FakeViolation("BASE-TOUCH-01", Severity.MEDIUM, "Small target", "40x20dp", box, "button|ok")]
        judge = _judge(evidence)
        judge.submit_screen(_screen("s001"), _tree(), _png())
        await judge.finalize()

        [f] = judge.findings
        assert f.id == "F001"
        assert f.source == FindingSource.DETERMINISTIC
        assert f.rule_id == "BASE-TOUCH-01"
        assert f.bbox == box
        assert f.screen_id == "s001"
        assert f.repro_steps == ["Launch com.example", "Navigate to s001"]
        assert f.evidence == ["annotated/F001.jpg", "screens/s001.jpg"]
        assert (evidence.root / "annotated/F001.jpg").read_bytes() == b"\xff\xd8annotated"
        assert seams.annotate_calls[0][0][0] == box

    async def test_same_violation_on_same_layout_collapses(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        box = Rect(left=10, top=10, right=50, bottom=30)
        seams.violations = [FakeViolation("BASE-TOUCH-01", Severity.MEDIUM, "Small", "", box, "button|ok")]
        judge = _judge(evidence)
        judge.submit_screen(_screen("s001", fp="same"), _tree(), _png())
        judge.submit_screen(_screen("s002", fp="same"), _tree(), _png())
        # same issue under another condition stays separate
        judge.submit_screen(_screen("s003", fp="same", condition=DeviceCondition.DARK_MODE), _tree(), _png())
        await judge.finalize()
        assert [f.occurrences for f in judge.findings] == [2, 1]

    async def test_check_failure_is_a_note(self, evidence: EvidenceStore, seams: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(*a: Any) -> list[Any]:
            raise RuntimeError("kaboom")

        monkeypatch.setattr(judge_mod, "_run_checks", boom)
        judge = _judge(evidence)
        judge.submit_screen(_screen("s001"), _tree(), _png())
        await judge.finalize()
        assert judge.findings == []
        assert any("kaboom" in n for n in judge.notes)

    async def test_ids_ordered_by_severity(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        seams.violations = [
            FakeViolation("R-LOW", Severity.LOW, "low", "", None, "a"),
            FakeViolation("R-CRIT", Severity.CRITICAL, "crit", "", None, "b"),
            FakeViolation("R-MED", Severity.MEDIUM, "med", "", None, "c"),
        ]
        judge = _judge(evidence)
        judge.submit_screen(_screen("s001"), _tree(), _png())
        await judge.finalize()
        assert [(f.id, f.rule_id) for f in judge.findings] == [("F001", "R-CRIT"), ("F002", "R-MED"), ("F003", "R-LOW")]


class TestModelReview:
    async def test_bboxes_filtering_and_rule_ids(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        vision = FakeVision(
            screen={
                "findings": [
                    {"title": "Misaligned", "detail": "d", "severity": "medium", "rule_id": None,
                     "element_ids": [1, 2], "box_2d": None, "confidence": 0.9},
                    {"title": "Clipped hero", "severity": "high", "rule_id": "BOGUS",
                     "element_ids": [99], "box_2d": [500, 0, 1000, 500], "confidence": 0.8},
                    {"title": "Wrong colour", "severity": "low", "rule_id": "DS-1",
                     "element_ids": [], "box_2d": None, "confidence": 0.7},
                    {"title": "Maybe an issue", "severity": "low", "confidence": 0.3},
                    {"title": "", "severity": "low", "confidence": 0.9},
                ]
            }
        )
        judge = _judge(evidence, vision)
        judge.submit_screen(_screen("s001"), _tree(), _png())
        await judge.finalize()

        by_title = {f.title: f for f in judge.findings}
        assert set(by_title) == {"Misaligned", "Clipped hero", "Wrong colour"}
        assert by_title["Misaligned"].bbox == Rect(left=10, top=10, right=90, bottom=140)
        assert by_title["Clipped hero"].bbox == Rect(left=0, top=100, right=50, bottom=200)
        assert by_title["Clipped hero"].rule_id is None  # not a real MODEL rule id
        assert by_title["Wrong colour"].rule_id == "DS-1"
        assert by_title["Wrong colour"].bbox is None
        assert all(f.source == FindingSource.MODEL for f in judge.findings)
        assert by_title["Misaligned"].confidence == 0.9
        [(_kind, prompt, n_images)] = vision.calls
        assert n_images == 1
        assert "DS-1" in prompt and "[1]" in prompt  # model rules + rendered tree
        assert "BASE-TOUCH-01" not in prompt  # measurable rules aren't the model's job

    async def test_caps_findings_per_screen(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        items = [{"title": f"issue {i}", "severity": "low", "confidence": 0.9} for i in range(12)]
        judge = _judge(evidence, FakeVision(screen={"findings": items}))
        judge.submit_screen(_screen("s001"), _tree(), _png())
        await judge.finalize()
        assert len(judge.findings) == judge_mod.MAX_MODEL_FINDINGS_PER_SCREEN

    async def test_model_failure_becomes_note(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        judge = _judge(evidence, FakeVision(screen=VisionModelError("503 forever")))
        judge.submit_screen(_screen("s001"), _tree(), _png())
        await judge.finalize()
        assert judge.findings == []
        assert any("s001" in n and "503 forever" in n for n in judge.notes)

    async def test_garbage_reply_is_ignored(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        judge = _judge(evidence, FakeVision(screen={"findings": "nope"}))
        judge.submit_screen(_screen("s001"), _tree(), _png())
        await judge.finalize()
        assert judge.findings == []


def _transition(index: int = 0, frames: int = 3, stats: FrameStats | None = None) -> Transition:
    return Transition(
        index=index,
        from_screen="s001",
        to_screen="s002",
        action=StepAction(kind=ActionKind.TAP, element=ElementRef(key="button|settings", label="Settings")),
        frames=[f"transitions/{index:04d}/{i:02d}.jpg" for i in range(frames)],
        frame_times_ms=[i * 250 for i in range(frames)],
        settle_ms=2100,
        frame_stats=stats,
    )


class TestTransitions:
    async def test_jank_becomes_performance_finding(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        seams.jank = FakeViolation("JANK-1", Severity.MEDIUM, "Janky transition", "40% janky", None, "")
        judge = _judge(evidence)
        t = _transition(stats=FrameStats(total_frames=50, janky_frames=20))
        judge.submit_transition(t, [_png()] * 3)
        await judge.finalize()
        [f] = judge.findings
        assert f.source == FindingSource.PERFORMANCE
        assert f.transition_index == 0
        assert f.bbox is None
        assert f.evidence == t.frames
        assert f.repro_steps[-1] == "tap"

    async def test_no_frame_stats_no_jank_check(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        seams.jank = FakeViolation("JANK-1", Severity.MEDIUM, "Janky", "", None, "")
        judge = _judge(evidence)
        judge.submit_transition(_transition(stats=None), [_png()] * 3)
        await judge.finalize()
        assert judge.findings == []

    async def test_animation_review(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        vision = FakeVision(
            animation={"findings": [
                {"title": "Blank frame mid-transition", "detail": "frame 2 is black", "severity": "high", "confidence": 0.8},
                {"title": "Unsure", "severity": "low", "confidence": 0.2},
            ]}
        )
        judge = _judge(evidence, vision)
        judge.submit_transition(_transition(), [_png(), _png((0, 0, 0)), _png()])
        await judge.finalize()
        [f] = judge.findings
        assert f.source == FindingSource.ANIMATION
        assert f.transition_index == 0
        assert f.severity == Severity.HIGH
        [(kind, prompt, n_images)] = vision.calls
        assert kind == "animation" and n_images == 3
        assert "+250ms" in prompt and "notably slow" in prompt

    async def test_too_few_frames_skips_animation_review(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        vision = FakeVision()
        judge = _judge(evidence, vision)
        judge.submit_transition(_transition(frames=2), [_png()] * 2)
        await judge.finalize()
        assert vision.calls == []


class TestCrashes:
    async def test_crash_and_anr_mapping(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        judge = _judge(evidence)
        judge.submit_screen(_screen("s001"), _tree(), _png())
        judge.submit_crash(
            CrashEvent(kind=CrashKind.CRASH, package="com.example", timestamp=1.0,
                       headline="java.lang.NullPointerException: boom", log_excerpt="at Foo.bar(Foo.kt:1)"),
            "s001",
        )
        judge.submit_crash(
            CrashEvent(kind=CrashKind.ANR, package="com.example", timestamp=2.0, headline="ANR in com.example"),
            None,
        )
        await judge.finalize()
        crash, anr = judge.findings
        assert crash.source == FindingSource.CRASH and crash.severity == Severity.CRITICAL
        assert "NullPointerException" in crash.title
        assert "Foo.kt" in crash.detail
        assert crash.repro_steps == ["Launch com.example", "Navigate to s001"]
        assert anr.severity == Severity.HIGH
        assert anr.repro_steps == []

    async def test_repeated_crash_collapses(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        judge = _judge(evidence)
        event = CrashEvent(kind=CrashKind.NATIVE_CRASH, package="p", timestamp=1.0, headline="SIGSEGV")
        judge.submit_crash(event, None)
        judge.submit_crash(event, None)
        await judge.finalize()
        [f] = judge.findings
        assert f.occurrences == 2 and f.severity == Severity.CRITICAL


class TestFinalizePasses:
    async def test_learned_outliers(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        rule = LearnedRule(
            id="LRN-01", description="Buttons are 48dp tall", role="button", attribute="height_dp",
            majority_value="48", support=0.9, samples=10, outliers=1,
            suggested_rule=DesignRule(id="LRN-01", title="Buttons are 48dp tall", check=CheckKind.BUTTON_SIZE),
        )
        box = Rect(left=10, top=10, right=50, bottom=30)
        seams.learned = ([rule], [FakeOutlier("LRN-01", "s001", box, "button|ok", "40dp tall")])
        judge = _judge(evidence)
        judge.submit_screen(_screen("s001"), _tree(), _png())
        judge.submit_screen(_screen("s002", condition=DeviceCondition.DARK_MODE), _tree(), _png())
        await judge.finalize()

        assert judge.learned_rules == [rule]
        assert seams.learn_calls == [["s001"]]  # learned from the default condition only
        [f] = judge.findings
        assert f.source == FindingSource.LEARNED and f.severity == Severity.LOW
        assert f.rule_id == "LRN-01" and f.bbox == box
        assert f.evidence[0] == "annotated/F001.jpg"

    async def test_cross_screen_consistency(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        vision = FakeVision(
            consistency={"findings": [
                {"title": "Two header styles", "detail": "centred vs left", "severity": "medium",
                 "screen_ids": ["S002", "s003", "s999"], "confidence": 0.8},
                {"title": "Low confidence", "severity": "low", "screen_ids": ["s001"], "confidence": 0.1},
            ]}
        )
        judge = _judge(evidence, vision)
        for sid in ("s001", "s002", "s003"):
            judge.submit_screen(_screen(sid), _tree(), _png())
        await judge.finalize()

        [f] = [f for f in judge.findings if f.source == FindingSource.CONSISTENCY]
        assert f.screen_id == "s002"
        assert "Screens: s002, s003" in f.detail
        assert f.evidence == ["screens/s002.jpg", "screens/s003.jpg"]
        [(_, prompt, n_images)] = [c for c in vision.calls if c[0] == "consistency"]
        assert n_images == 3
        assert "s001: S001" in prompt

    async def test_consistency_failure_is_note(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        judge = _judge(evidence, FakeVision(consistency=VisionModelError("nope")))
        for sid in ("s001", "s002", "s003"):
            judge.submit_screen(_screen(sid), _tree(), _png())
        await judge.finalize()
        assert any("consistency" in n for n in judge.notes)

    async def test_finalize_without_model_passes_skips_consistency(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        vision = FakeVision()
        judge = _judge(evidence, vision)
        for sid in ("s001", "s002", "s003"):
            judge.submit_screen(_screen(sid), _tree(), _png())
        await judge.finalize(model_passes=False)
        assert [c[0] for c in vision.calls].count("consistency") == 0


class TestRealSiblingModules:
    """Smoke test against the real checks/annotate/appmap modules, so a
    drift in their interfaces shows up here rather than on a device."""

    async def test_end_to_end_with_real_checks(self, evidence: EvidenceStore) -> None:
        pytest.importorskip("visionagent.audit.checks")
        pytest.importorskip("visionagent.audit.annotate")
        from visionagent.audit.checks import BUILTIN_RULES

        tiny = UiTree(nodes=[
            UiNode(element_id=1, class_name="android.widget.ImageButton", clickable=True, role="button",
                   bounds=Rect(left=10, top=10, right=30, bottom=30)),
        ])
        judge = Judge(rules=list(BUILTIN_RULES), evidence=evidence, density_dpi=420, app_map=FakeAppMap())
        judge.submit_screen(_screen("s001"), tiny, _png())
        await judge.finalize()
        assert judge.notes == []
        assert any(f.rule_id == "BASE-TOUCH-01" for f in judge.findings)
        for f in judge.findings:
            if f.bbox is not None:
                assert (evidence.root / f.evidence[0]).is_file()
