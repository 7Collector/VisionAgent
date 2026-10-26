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

    def __init__(
        self, *, screen: Any = None, animation: Any = None, consistency: Any = None, verify: Any = None
    ) -> None:
        # `verify` is the verification reply: a dict, an Exception, or a
        # callable(prompt) -> dict; default confirms everything.
        self.replies = {"screen": screen, "animation": animation, "consistency": consistency, "verify": verify}
        self.calls: list[tuple[str, str, int]] = []

    def kinds(self, kind: str) -> list[tuple[str, str, int]]:
        return [c for c in self.calls if c[0] == kind]

    async def generate_json(self, prompt: str, images: list[bytes], *, system: str = "") -> dict[str, Any]:
        if prompt.startswith("Review this screen"):
            kind = "screen"
        elif prompt.startswith("Verify this reported"):
            kind = "verify"
        elif "frames captured" in prompt:
            kind = "animation"
        else:
            kind = "consistency"
        self.calls.append((kind, prompt, len(images)))
        reply = self.replies[kind]
        if isinstance(reply, BaseException):
            raise reply
        if kind == "verify":
            if callable(reply):
                return reply(prompt)
            return reply if reply is not None else {"verdict": "confirmed", "reason": "visible", "confidence": 0.9}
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
        # same element under another condition is the same root cause: one
        # finding, with every place it was seen listed
        judge.submit_screen(_screen("s003", fp="same", condition=DeviceCondition.DARK_MODE), _tree(), _png())
        await judge.finalize()
        [f] = judge.findings
        assert f.occurrences == 3
        assert [(loc.screen_id, loc.condition) for loc in f.locations] == [
            ("s001", DeviceCondition.DEFAULT),
            ("s002", DeviceCondition.DEFAULT),
            ("s003", DeviceCondition.DARK_MODE),
        ]
        assert f.screen_id == "s001" and f.evidence[0] == "annotated/F001.jpg"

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
        [(_kind, prompt, n_images)] = vision.kinds("screen")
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
        [(kind, prompt, n_images)] = vision.kinds("animation")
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


class TestQualityPasses:
    """Grouping, verification and impact ranking as wired into finalize()."""

    async def test_verification_drops_rejected_model_findings(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        vision = FakeVision(
            screen={"findings": [
                {"title": "List is missing", "severity": "medium", "element_ids": [2], "confidence": 0.9},
                {"title": "Gesture bar overlaps content", "severity": "medium", "box_2d": [950, 0, 1000, 1000],
                 "confidence": 0.9},
            ]},
            verify=lambda prompt: (
                {"verdict": "rejected", "reason": "system navigation bar", "confidence": 0.9}
                if "Gesture bar" in prompt else {"verdict": "confirmed", "reason": "blank area", "confidence": 0.8}
            ),
        )
        judge = _judge(evidence, vision)
        judge.submit_screen(_screen("s001"), _tree(), _png())
        await judge.finalize()

        [f] = judge.findings
        assert f.title == "List is missing" and f.verified is True and f.verification_note == "blank area"
        assert [r.title for r in judge.rejected] == ["Gesture bar overlaps content"]
        assert any("1 of 2" in n and "system navigation bar" in n for n in judge.notes)
        verify_calls = vision.kinds("verify")
        assert len(verify_calls) == 2
        # the screenshot (the outlined copy needs a real annotator, faked out here)
        assert all(n >= 1 for _, _, n in verify_calls)
        assert all("reported area is [" in p for _, p, _ in verify_calls)

    async def test_animation_verification_reuses_the_burst(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        vision = FakeVision(
            animation={"findings": [{"title": "Settings page never appears", "severity": "medium", "confidence": 0.9}]},
            verify={"verdict": "rejected", "reason": "a popup menu opened, by design", "confidence": 0.85},
        )
        judge = _judge(evidence, vision)
        judge.submit_transition(_transition(), [_png(), _png((0, 0, 0)), _png()])
        await judge.finalize()
        assert judge.findings == []
        [(_, prompt, n_images)] = vision.kinds("verify")
        assert n_images == 3 and "+250ms" in prompt and "Settings page never appears" in prompt

    async def test_no_visible_change_skips_animation_review(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        vision = FakeVision(animation={"findings": [{"title": "Scroll does nothing", "confidence": 0.9}]})
        judge = _judge(evidence, vision)
        t = _transition()
        t.no_visible_change = True
        judge.submit_transition(t, [_png()] * 3)
        await judge.finalize()
        assert judge.findings == [] and vision.kinds("animation") == []

    async def test_no_verification_without_model_passes(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        vision = FakeVision(screen={"findings": [{"title": "Issue", "severity": "low", "confidence": 0.9}]})
        judge = _judge(evidence, vision)
        judge.submit_screen(_screen("s001"), _tree(), _png())
        await judge.finalize(model_passes=False)
        [f] = judge.findings
        assert f.verified is None and vision.kinds("verify") == []

    async def test_grouped_ranked_and_all_occurrences_annotated(self, evidence: EvidenceStore, seams: SimpleNamespace) -> None:
        # One text style failing on two rows of one screen + a worse one-off.
        def contrast(key: str, top: int, fg: str, ratio: float) -> FakeViolation:
            v = FakeViolation("BASE-CONTRAST-01", Severity.MEDIUM, f"Contrast {ratio}", f"{key} {top}",
                              Rect(left=0, top=top, right=90, bottom=top + 10), key)
            v.metrics = {"ratio": ratio, "limit": 4.5, "fg": fg, "bg": "#434343", "role": "text"}  # type: ignore[attr-defined]
            return v

        seams.violations = [
            contrast("text|app:id/a|A", 10, "#A0A0A0", 3.8),
            contrast("text|app:id/b|B", 40, "#A1A1A1", 3.7),
            contrast("text|app:id/c|C", 80, "#5A5A5A", 1.5),
        ]
        judge = _judge(evidence)
        judge.submit_screen(_screen("s001"), _tree(), _png())
        await judge.finalize()

        assert [f.id for f in judge.findings] == ["F001", "F002"]
        worst, grouped = judge.findings
        assert worst.metrics["ratio"] == 1.5 and worst.occurrences == 1
        assert grouped.occurrences == 2 and grouped.metrics["ratio"] == 3.7  # primary = worst member
        assert (worst.impact or 0) > (grouped.impact or 0)
        assert all(f.impact_reason for f in judge.findings)
        boxes = seams.annotate_calls[-1] if seams.annotate_calls[-1][0][1].startswith("F002") else seams.annotate_calls[0]
        assert len(boxes) == 2  # both rows outlined on F002's annotated screenshot
