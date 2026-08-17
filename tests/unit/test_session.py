from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Self

from visionagent.core.device import DeviceDriver
from visionagent.core.events import RunEvent, RunEventType
from visionagent.core.frames import FrameSource
from visionagent.core.models import (
    ActionResult,
    DeviceInfo,
    NavKey,
    Rect,
    ScrollDirection,
    UiNode,
    UiTree,
    Verdict,
)
from visionagent.core.projects import Credential, Project, Workflow
from visionagent.core.session import AgentSession
from visionagent.llm.gemini import GeminiRequestFailed, Turn

ToolCallback = Callable[[str, dict[str, Any]], Awaitable[tuple[dict[str, Any], bytes | None]]]


class FakeDriver(DeviceDriver):
    platform = "fake"

    def __init__(self) -> None:
        self.tap_calls: list[tuple[int, int]] = []

    def info(self) -> DeviceInfo:
        return DeviceInfo(serial="fake", platform="fake", screen_width=1080, screen_height=2400)

    def ui_tree(self) -> UiTree:
        return UiTree(
            nodes=[
                UiNode(
                    element_id=1,
                    class_name="android.widget.Button",
                    text="Go",
                    bounds=Rect(left=0, top=0, right=100, bottom=100),
                    clickable=True,
                )
            ]
        )

    def screenshot(self) -> bytes:
        return b""

    def tap(self, x: int, y: int) -> ActionResult:
        self.tap_calls.append((x, y))
        return ActionResult(ok=True)

    def input_text(self, text: str) -> ActionResult:
        return ActionResult(ok=True)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> ActionResult:
        return ActionResult(ok=True)

    def scroll(self, direction: ScrollDirection, x: int, y: int) -> ActionResult:
        return ActionResult(ok=True)

    def press(self, key: NavKey) -> ActionResult:
        return ActionResult(ok=True)

    def list_packages(self) -> list[str]:
        return []

    def launch_app(self, package: str) -> ActionResult:
        return ActionResult(ok=True)

    def stop_app(self, package: str) -> ActionResult:
        return ActionResult(ok=True)

    def current_app(self) -> str:
        return ""


class FakeFrameSource(FrameSource):
    def __init__(self) -> None:
        self.capture_count = 0

    def capture(self) -> bytes:
        self.capture_count += 1
        return f"frame-{self.capture_count}".encode()


class ScriptedClient:
    """Stands in for GeminiClient. `script` is a list of (name, args)
    tool calls to feed through on_tool_call, in order, within one run_turn."""

    def __init__(self, script: list[tuple[str, dict[str, Any]]], final_text: str = "done") -> None:
        self.script = script
        self.final_text = final_text
        self.sent_goal: tuple[str, bytes, str, str | None] | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def send_goal(
        self, goal: str, frame: bytes, hierarchy_text: str, brief: str | None = None
    ) -> None:
        self.sent_goal = (goal, frame, hierarchy_text, brief)

    async def run_turn(
        self,
        on_tool_call: ToolCallback,
        on_text_chunk: Callable[[str], None] | None = None,
        drain_messages: Callable[[], list[str]] | None = None,
    ) -> Turn:
        for name, args in self.script:
            await on_tool_call(name, args)
        if on_text_chunk is not None and self.final_text:
            on_text_chunk(self.final_text)
        return Turn(text=self.final_text, tool_calls=[])


class DroppingClient(ScriptedClient):
    async def run_turn(
        self,
        on_tool_call: ToolCallback,
        on_text_chunk: Callable[[str], None] | None = None,
        drain_messages: Callable[[], list[str]] | None = None,
    ) -> Turn:
        raise GeminiRequestFailed("simulated drop")


class SlowClient(ScriptedClient):
    async def run_turn(
        self,
        on_tool_call: ToolCallback,
        on_text_chunk: Callable[[str], None] | None = None,
        drain_messages: Callable[[], list[str]] | None = None,
    ) -> Turn:
        await asyncio.sleep(0.2)
        return Turn(text="too slow", tool_calls=[])


class CapturingClient(ScriptedClient):
    """Like ScriptedClient, but records the (payload, frame) on_tool_call
    returns for each scripted call -- lets tests assert on the tool-response
    payload (no_visible_change/hint) the model would actually see."""

    def __init__(self, script: list[tuple[str, dict[str, Any]]], final_text: str = "done") -> None:
        super().__init__(script, final_text)
        self.responses: list[dict[str, Any]] = []

    async def run_turn(
        self,
        on_tool_call: ToolCallback,
        on_text_chunk: Callable[[str], None] | None = None,
        drain_messages: Callable[[], list[str]] | None = None,
    ) -> Turn:
        for name, args in self.script:
            payload, _frame = await on_tool_call(name, args)
            self.responses.append(payload)
        if on_text_chunk is not None and self.final_text:
            on_text_chunk(self.final_text)
        return Turn(text=self.final_text, tool_calls=[])


class InterleavedTextClient(ScriptedClient):
    """Fires model commentary between bursts of tool calls, the way a real
    Live turn does -- exercises step bumping (1.6) end to end."""

    async def run_turn(
        self,
        on_tool_call: ToolCallback,
        on_text_chunk: Callable[[str], None] | None = None,
        drain_messages: Callable[[], list[str]] | None = None,
    ) -> Turn:
        if on_text_chunk is not None:
            on_text_chunk("looking at the screen")
        await on_tool_call("tap", {"element_id": 1})
        await on_tool_call("tap", {"element_id": 1})
        if on_text_chunk is not None:
            on_text_chunk("now scrolling")
        await on_tool_call("scroll", {"direction": "down"})
        await on_tool_call("finish", {"verdict": "pass", "summary": "done"})
        return Turn(text="now scrolling", tool_calls=[])


class CrashingClient(ScriptedClient):
    """Raises something other than the handful of exceptions run() names
    explicitly -- regression coverage for a real incident where the Live SDK
    surfaced a protocol error as google.genai.errors.APIError (not
    ConnectionClosed) and it propagated straight out of run(), skipping
    RUN_FINISHED and leaving the run unrecorded."""

    async def run_turn(
        self,
        on_tool_call: ToolCallback,
        on_text_chunk: Callable[[str], None] | None = None,
        drain_messages: Callable[[], list[str]] | None = None,
    ) -> Turn:
        raise RuntimeError("simulated unexpected SDK error")


def make_session(driver: FakeDriver, frames: FakeFrameSource, client: ScriptedClient, **kwargs: Any) -> AgentSession:
    return AgentSession(
        driver=driver,
        frame_source=frames,
        api_key="unused",
        model="unused",
        settle_poll_interval_s=0.01,
        settle_max_wait_s=0.02,
        client=client,
        **kwargs,
    )


class TestSuccessfulRun:
    async def test_finish_tool_sets_outcome_and_is_used_verbatim(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        script = [
            ("tap", {"element_id": 1}),
            ("finish", {"verdict": "pass", "summary": "worked"}),
        ]
        session = make_session(driver, frames, ScriptedClient(script))

        result = await session.run("tap the button")

        assert result.outcome.verdict == Verdict.PASS
        assert result.outcome.summary == "worked"
        assert result.aborted_reason is None
        assert driver.tap_calls == [(50, 50)]

    async def test_trace_and_frames_recorded_only_for_action_tools(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        script = [
            ("tap", {"element_id": 1}),
            ("report_finding", {"severity": "low", "summary": "minor issue"}),
            ("finish", {"verdict": "pass", "summary": "ok"}),
        ]
        session = make_session(driver, frames, ScriptedClient(script))

        result = await session.run("goal")

        assert len(result.trace) == 3
        assert [t.tool_name for t in result.trace] == ["tap", "report_finding", "finish"]
        # tap is an action tool -> frame captured; report_finding/finish are not
        assert result.frames == [b"frame-2", None, None]
        assert len(result.findings) == 1

    async def test_no_finish_call_yields_inconclusive_with_model_text(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        session = make_session(driver, frames, ScriptedClient([], final_text="I looked around"))

        result = await session.run("goal")

        assert result.outcome.verdict == Verdict.INCONCLUSIVE
        assert result.outcome.summary == "I looked around"
        assert result.aborted_reason is None


class TestLoopGuards:
    async def test_max_turns_aborts_run(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        script = [("tap", {"x": i, "y": i}) for i in range(10)]
        session = make_session(driver, frames, ScriptedClient(script), max_turns=3)

        result = await session.run("goal")

        assert result.outcome.verdict == Verdict.INCONCLUSIVE
        assert "max_turns" in result.aborted_reason
        assert result.tool_calls_used == 4  # 3 succeed, the 4th trips the guard

    async def test_repeating_identical_action_triggers_warning_then_abort(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        # identical action every time -> tree digest never changes -> no-progress path
        script = [("tap", {"element_id": 1}) for _ in range(10)]
        session = make_session(driver, frames, ScriptedClient(script), max_turns=100)

        result = await session.run("goal")

        assert result.outcome.verdict == Verdict.INCONCLUSIVE
        assert "repeated the same action" in result.aborted_reason

    async def test_varying_actions_do_not_trigger_no_progress_abort(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        script = [("tap", {"x": i, "y": i}) for i in range(10)]
        script.append(("finish", {"verdict": "pass", "summary": "done"}))
        session = make_session(driver, frames, ScriptedClient(script), max_turns=100)

        result = await session.run("goal")

        assert result.outcome.verdict == Verdict.PASS
        assert result.aborted_reason is None


class TestTransportFailures:
    async def test_dropped_session_yields_inconclusive(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        session = make_session(driver, frames, DroppingClient([]))

        result = await session.run("goal")

        assert result.outcome.verdict == Verdict.INCONCLUSIVE
        assert "could not be completed" in result.aborted_reason

    async def test_timeout_yields_inconclusive(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        session = make_session(driver, frames, SlowClient([]), turn_timeout_s=0.01)

        result = await session.run("goal")

        assert result.outcome.verdict == Verdict.INCONCLUSIVE
        assert "timeout" in result.aborted_reason

    async def test_unexpected_exception_still_yields_a_result_and_finished_event(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        events: list[RunEvent] = []
        session = make_session(driver, frames, CrashingClient([]), on_event=events.append)

        result = await session.run("goal")  # must not raise

        assert result.outcome.verdict == Verdict.INCONCLUSIVE
        assert "Unexpected error" in result.aborted_reason
        assert "simulated unexpected SDK error" in result.aborted_reason
        assert events[-1].type == RunEventType.RUN_FINISHED


class TestEvents:
    async def test_full_run_emits_events_in_order(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        script = [
            ("tap", {"element_id": 1}),
            ("report_finding", {"severity": "high", "summary": "crash"}),
            ("finish", {"verdict": "pass", "summary": "worked"}),
        ]
        events: list[RunEvent] = []
        session = make_session(driver, frames, ScriptedClient(script, final_text="acting now"), on_event=events.append)

        await session.run("goal")

        types = [e.type for e in events]
        assert types == [
            RunEventType.RUN_STARTED,
            RunEventType.TOOL_CALL_STARTED,
            RunEventType.TOOL_CALL_FINISHED,
            RunEventType.TOOL_CALL_STARTED,
            RunEventType.FINDING,
            RunEventType.TOOL_CALL_FINISHED,
            RunEventType.TOOL_CALL_STARTED,
            RunEventType.TOOL_CALL_FINISHED,
            RunEventType.MODEL_TEXT,
            RunEventType.RUN_FINISHED,
        ]

    async def test_run_started_carries_goal(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        events: list[RunEvent] = []
        session = make_session(driver, frames, ScriptedClient([]), on_event=events.append)

        await session.run("tap the button")

        assert events[0].type == RunEventType.RUN_STARTED
        assert events[0].data["goal"] == "tap the button"

    async def test_tool_call_finished_carries_base64_frame_for_action_tools(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        script = [("tap", {"element_id": 1}), ("finish", {"verdict": "pass", "summary": "ok"})]
        events: list[RunEvent] = []
        session = make_session(driver, frames, ScriptedClient(script), on_event=events.append)

        await session.run("goal")

        finished = [e for e in events if e.type == RunEventType.TOOL_CALL_FINISHED]
        assert finished[0].data["frame"] is not None  # tap -> action tool -> frame captured
        assert finished[1].data["frame"] is None  # finish -> not an action tool

    async def test_finding_event_carries_severity_and_summary(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        script = [("report_finding", {"severity": "critical", "summary": "data loss"})]
        events: list[RunEvent] = []
        session = make_session(driver, frames, ScriptedClient(script), on_event=events.append)

        await session.run("goal")

        finding_events = [e for e in events if e.type == RunEventType.FINDING]
        assert len(finding_events) == 1
        assert finding_events[0].data == {
            "severity": "critical",
            "summary": "data loss",
            "detail": "",
            "step": 0,
        }

    async def test_run_finished_carries_outcome(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        script = [("finish", {"verdict": "fail", "summary": "broken"})]
        events: list[RunEvent] = []
        session = make_session(driver, frames, ScriptedClient(script), on_event=events.append)

        await session.run("goal")

        assert events[-1].type == RunEventType.RUN_FINISHED
        assert events[-1].data == {
            "verdict": "fail",
            "summary": "broken",
            "aborted_reason": None,
            "findings_count": 0,
        }

    async def test_no_event_sink_by_default(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        session = make_session(driver, frames, ScriptedClient([]))

        result = await session.run("goal")  # must not raise with no on_event configured

        assert result.outcome.verdict == Verdict.INCONCLUSIVE


def make_workflow(**overrides: Any) -> Workflow:
    defaults: dict[str, Any] = {
        "id": "wf-1",
        "name": "Main",
        "goal": "Test checkout end to end",
        "created_at": 0.0,
        "updated_at": 0.0,
    }
    return Workflow(**{**defaults, **overrides})


def make_project(**overrides: Any) -> Project:
    defaults: dict[str, Any] = {
        "id": "proj-1",
        "name": "Checkout",
        "created_at": 0.0,
        "updated_at": 0.0,
    }
    return Project(**{**defaults, **overrides})


class TestProjectContext:
    async def test_brief_sent_alongside_goal(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        client = ScriptedClient([("finish", {"verdict": "pass", "summary": "ok"})])
        project = make_project()
        workflow = make_workflow(instructions="Use the staging build.")
        session = make_session(driver, frames, client, project=project, workflow=workflow)

        await session.run("check the profile screen")

        assert client.sent_goal is not None
        goal, _frame, _hierarchy, brief = client.sent_goal
        assert goal == "check the profile screen"
        assert brief is not None
        assert "MISSION: Test checkout end to end" in brief
        assert "STANDING INSTRUCTIONS:\n  Use the staging build." in brief

    async def test_no_project_sends_no_brief(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        client = ScriptedClient([("finish", {"verdict": "pass", "summary": "ok"})])
        session = make_session(driver, frames, client)

        await session.run("goal")

        assert client.sent_goal is not None
        assert client.sent_goal[3] is None

    async def test_plan_and_notes_flow_into_session_result(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        script = [
            ("update_plan", {"steps": [{"description": "log in", "status": "done"}]}),
            ("remember", {"note": "cart icon is top-right"}),
            ("finish", {"verdict": "pass", "summary": "ok"}),
        ]
        session = make_session(
            driver, frames, ScriptedClient(script), project=make_project(), workflow=make_workflow()
        )

        result = await session.run("goal")

        assert [s.description for s in result.plan] == ["log in"]
        assert result.notes == ["cart icon is top-right"]

    async def test_credential_values_redacted_from_trace(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        project = make_project(credentials=[Credential(key="password", value="hunter2")])
        script = [
            ("input_text", {"element_id": 1, "text": "hunter2"}),
            ("finish", {"verdict": "pass", "summary": "ok"}),
        ]
        session = make_session(driver, frames, ScriptedClient(script), project=project, workflow=make_workflow())

        result = await session.run("goal")

        input_text_entry = next(t for t in result.trace if t.tool_name == "input_text")
        assert input_text_entry.args["text"] == "***"

    async def test_no_credentials_leaves_args_untouched(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        script = [
            ("input_text", {"element_id": 1, "text": "hello"}),
            ("finish", {"verdict": "pass", "summary": "ok"}),
        ]
        session = make_session(
            driver, frames, ScriptedClient(script), project=make_project(), workflow=make_workflow()
        )

        result = await session.run("goal")

        input_text_entry = next(t for t in result.trace if t.tool_name == "input_text")
        assert input_text_entry.args["text"] == "hello"


class OverflowingListDriver(FakeDriver):
    """A screen with one scrollable container that always looks like it has
    more content below -- and never actually settles/changes, so a tap or
    scroll against it always reports no_visible_change."""

    def ui_tree(self) -> UiTree:
        return UiTree(
            nodes=[
                UiNode(
                    element_id=1,
                    class_name="android.widget.RecyclerView",
                    resource_id="com.example.app:id/list",
                    bounds=Rect(left=0, top=800, right=1080, bottom=2400),
                    scrollable=True,
                    content_below=True,
                )
            ]
        )


class ParentChildDriver(FakeDriver):
    """A leaf node whose parent survived compaction too -- exercises the
    tap-produced-no-change parent-bounds hint (1.4)."""

    def ui_tree(self) -> UiTree:
        return UiTree(
            nodes=[
                UiNode(
                    element_id=1,
                    class_name="android.widget.FrameLayout",
                    bounds=Rect(left=0, top=0, right=200, bottom=200),
                ),
                UiNode(
                    element_id=2,
                    class_name="android.widget.ImageView",
                    bounds=Rect(left=50, top=50, right=150, bottom=150),
                    clickable=True,
                    parent_id=1,
                ),
            ]
        )


class TestScrollCoverageGate:
    async def test_finish_is_gated_once_when_a_container_was_never_scrolled(self) -> None:
        driver, frames = OverflowingListDriver(), FakeFrameSource()
        script = [("finish", {"verdict": "pass", "summary": "done"})]
        client = CapturingClient(script)
        session = make_session(driver, frames, client)

        result = await session.run("goal")

        assert client.responses[0]["ok"] is False
        assert "hasn't been scrolled" in client.responses[0]["message"]
        # The gated attempt never reaches control.py's finish handler, so the
        # run ends up inconclusive rather than the gated verdict taking hold.
        assert result.outcome.verdict == Verdict.INCONCLUSIVE

    async def test_finish_gate_lets_a_second_attempt_through(self) -> None:
        driver, frames = OverflowingListDriver(), FakeFrameSource()
        script = [
            ("finish", {"verdict": "pass", "summary": "first try"}),
            ("finish", {"verdict": "pass", "summary": "second try"}),
        ]
        client = CapturingClient(script)
        session = make_session(driver, frames, client)

        result = await session.run("goal")

        assert client.responses[0]["ok"] is False
        assert client.responses[1]["ok"] is True
        assert result.outcome.verdict == Verdict.PASS
        assert result.outcome.summary == "second try"

    async def test_scrolling_the_container_first_avoids_the_gate(self) -> None:
        driver, frames = OverflowingListDriver(), FakeFrameSource()
        script = [
            ("scroll", {"element_id": 1, "direction": "down"}),
            ("finish", {"verdict": "pass", "summary": "done"}),
        ]
        client = CapturingClient(script)
        session = make_session(driver, frames, client)

        result = await session.run("goal")

        assert client.responses[1]["ok"] is True
        assert result.outcome.verdict == Verdict.PASS


class TestNoVisibleChange:
    async def test_tap_with_unchanged_hierarchy_is_annotated(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        script = [("tap", {"element_id": 1}), ("finish", {"verdict": "pass", "summary": "done"})]
        client = CapturingClient(script)
        session = make_session(driver, frames, client)

        await session.run("goal")

        assert client.responses[0]["no_visible_change"] is True

    async def test_no_visible_change_tap_includes_parent_bounds_hint(self) -> None:
        driver, frames = ParentChildDriver(), FakeFrameSource()
        script = [("tap", {"element_id": 2}), ("finish", {"verdict": "pass", "summary": "done"})]
        client = CapturingClient(script)
        session = make_session(driver, frames, client)

        await session.run("goal")

        assert client.responses[0]["no_visible_change"] is True
        assert "[1]" in client.responses[0]["hint"]
        assert "parent" in client.responses[0]["hint"]

    async def test_finish_is_not_annotated_no_visible_change(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        script = [("finish", {"verdict": "pass", "summary": "done"})]
        client = CapturingClient(script)
        session = make_session(driver, frames, client)

        await session.run("goal")

        assert "no_visible_change" not in client.responses[0]


class TestStepGrouping:
    async def test_step_bumps_only_when_text_resumes_after_a_tool_call(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        session = make_session(driver, frames, InterleavedTextClient([]))

        result = await session.run("goal")

        steps_by_tool = [(t.tool_name, t.step) for t in result.trace]
        assert steps_by_tool == [
            ("tap", 0),
            ("tap", 0),
            ("scroll", 1),
            ("finish", 1),
        ]

    async def test_preceding_text_is_persisted_onto_every_entry_in_the_step(self) -> None:
        driver, frames = FakeDriver(), FakeFrameSource()
        session = make_session(driver, frames, InterleavedTextClient([]))

        result = await session.run("goal")

        by_tool = {(t.tool_name, t.index): t.preceding_text for t in result.trace}
        assert by_tool[("tap", 0)] == "looking at the screen"
        assert by_tool[("tap", 1)] == "looking at the screen"
        assert by_tool[("scroll", 2)] == "now scrolling"
        assert by_tool[("finish", 3)] == "now scrolling"
