from __future__ import annotations

import asyncio
import base64
import logging
import time
from dataclasses import dataclass, field

from visionagent.core.device import DeviceDriver
from visionagent.core.events import EventSink, RunEvent, RunEventType
from visionagent.core.frames import FrameSource
from visionagent.core.models import Finding, RunOutcome, TraceEntry, UiTree, Verdict
from visionagent.core.projects import PlanStep, Project, render_brief
from visionagent.core.tools.registry import ToolContext, ToolRegistry, default_registry
from visionagent.llm.gemini_live import GeminiLiveClient, LiveSessionDropped, Turn

logger = logging.getLogger(__name__)

SYSTEM_INSTRUCTION = """\
You are an autonomous UI testing agent for a native Android app. You act \
exclusively through tool calls -- you have no other way to affect the device.

Each time you act, you receive back: whether the action succeeded, a screenshot of \
the resulting screen, and a compacted UI hierarchy as indented text. Each hierarchy \
line looks like:

  [element_id] ClassName (flags) "visible text or label" id=resource-id

where flags are C=clickable, S=scrollable, K=checkable, E=editable. Always act by \
element_id when one is available -- it is far more reliable than guessing screen \
coordinates. Only fall back to raw x,y for canvas/game surfaces with no hierarchy.

Explore and interact like a careful human tester: read labels, don't assume, and \
verify outcomes against the goal rather than assuming an action worked. If you \
notice anything wrong -- a crash, a broken layout, incorrect data, a dead-end -- \
call report_finding immediately and keep going; don't wait until the end.

If you repeat an action and the UI hierarchy isn't changing, you will be warned in \
the tool response. Don't keep repeating the same action -- try a different element, \
scroll to reveal more content, or reconsider your approach.

You are usually working one session of a longer-running mission, not a one-shot \
task -- the first message may include a MISSION that spans many sessions, plus what \
earlier sessions already established (their summaries, notes, and a carried-over \
plan). Treat that as ground truth: don't re-explore what a previous session already \
verified, and don't repeat a dead end it already tried.

When a mission is present:
  - Call update_plan early to decompose the mission into concrete steps, and again \
whenever a step's status changes or you discover new work. Keep the plan honest \
about what's actually left, since the next session resumes from it.
  - Call remember for any durable fact a future session would otherwise waste time \
rediscovering (a UI quirk, where something is hidden, an approach that doesn't \
work). Don't use it for bugs (report_finding) or plan state (update_plan).
  - Don't call finish just because one sub-goal is done. Keep working the mission \
until you've made real progress and hit a natural stopping point for this session, \
or you are stuck, or the whole mission is complete -- then finish with a summary \
and plan state a future session can pick up from cleanly.

Call finish exactly once, when this session's work is done, the mission cannot be \
completed, or you are stuck. Give finish a clear verdict (pass/fail/inconclusive) \
and a summary a human -- or a future session -- can act on without re-watching the \
run.
"""

_ACTION_TOOLS = frozenset({"tap", "input_text", "scroll", "press_key", "launch_app", "stop_app", "restart_app"})

_NO_PROGRESS_WARN_AFTER = 3
_NO_PROGRESS_ABORT_AFTER = 6


class _MaxTurnsExceeded(Exception):
    pass


class _NoProgressAbort(Exception):
    pass


@dataclass
class SessionResult:
    outcome: RunOutcome
    findings: list[Finding]
    trace: list[TraceEntry] = field(default_factory=list)
    frames: list[bytes | None] = field(default_factory=list)  # frames[i] pairs with trace[i]
    tool_calls_used: int = 0
    aborted_reason: str | None = None
    # This session's contribution to the project's cross-session memory (see
    # core/projects.py's RunRecord/render_brief) -- empty unless the model
    # called update_plan/remember.
    plan: list[PlanStep] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


class AgentSession:
    """Drives one test run: opens a Live API session, sends the goal, and lets
    the model act via tools until it calls `finish` or a loop guard trips.
    Platform-agnostic -- depends only on DeviceDriver/FrameSource/ToolRegistry.
    """

    def __init__(
        self,
        driver: DeviceDriver,
        frame_source: FrameSource,
        api_key: str,
        model: str,
        max_turns: int = 120,
        turn_timeout_s: int = 1800,
        settle_poll_interval_s: float = 0.3,
        settle_max_wait_s: float = 5.0,
        registry: ToolRegistry | None = None,
        client: GeminiLiveClient | None = None,
        on_event: EventSink | None = None,
        project: Project | None = None,
    ) -> None:
        self.driver = driver
        self.frame_source = frame_source
        self.api_key = api_key
        self.model = model
        self.max_turns = max_turns
        self.turn_timeout_s = turn_timeout_s
        self.settle_poll_interval_s = settle_poll_interval_s
        self.settle_max_wait_s = settle_max_wait_s
        self.registry = registry or default_registry()
        # Tests inject a fake client here to exercise run() without a live
        # websocket/API key; production callers leave this unset.
        self._client_override = client
        # Optional live-observability hook (the web UI). None by default, so
        # the CLI path is zero-cost and behaves exactly as before this existed.
        self._on_event = on_event
        # The standing mission this session belongs to, if any. Drives the
        # brief sent alongside the goal (render_brief) and credential
        # redaction in the persisted trace -- None for a one-off run, exactly
        # like today.
        self.project = project

        self.findings: list[Finding] = []
        self.finished: list[RunOutcome] = []
        self.notes: list[str] = []
        self.plan: list[PlanStep] = []

        self._current_tree: UiTree | None = None
        self._tool_call_count = 0
        self._last_digest: str | None = None
        self._repeat_signature: tuple[str, str] | None = None
        self._repeat_count = 0
        self._trace: list[TraceEntry] = []
        self._frames: list[bytes | None] = []

    def _emit(self, event_type: RunEventType, data: dict[str, object]) -> None:
        if self._on_event is not None:
            self._on_event(RunEvent(type=event_type, data=data))

    async def run(self, goal: str) -> SessionResult:
        start = time.monotonic()
        client = self._client_override or GeminiLiveClient(
            api_key=self.api_key,
            model=self.model,
            tool_declarations=self.registry.declarations(),
            system_instruction=SYSTEM_INSTRUCTION,
        )

        self._emit(RunEventType.RUN_STARTED, {"goal": goal})

        aborted_reason: str | None = None
        turn: Turn | None = None
        try:
            async with client:
                self._current_tree = self.driver.wait_for_settle(
                    self.settle_poll_interval_s, self.settle_max_wait_s
                )
                self._last_digest = self._current_tree.digest()
                initial_frame = self.frame_source.capture()
                brief = render_brief(self.project) if self.project else None
                await client.send_goal(goal, initial_frame, self._current_tree.render(), brief=brief)

                remaining = start + self.turn_timeout_s - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                turn = await asyncio.wait_for(
                    client.run_turn(self._on_tool_call, on_text_chunk=self._on_text_chunk),
                    timeout=remaining,
                )
        except LiveSessionDropped as e:
            aborted_reason = f"Live session could not be recovered: {e}"
        except TimeoutError:
            aborted_reason = f"Run exceeded the {self.turn_timeout_s}s timeout"
        except _MaxTurnsExceeded:
            aborted_reason = f"Exceeded max_turns ({self.max_turns}) without the model calling finish"
        except _NoProgressAbort:
            aborted_reason = "Aborted: repeated the same action with no UI change"
        except Exception as e:
            # Anything else (e.g. a Live API protocol error that surfaces as
            # google.genai.errors.APIError rather than ConnectionClosed) must
            # still end the run cleanly -- callers (RunManager, the CLI) rely
            # on run() always returning so the outcome gets persisted and
            # RUN_FINISHED always fires, instead of the run silently vanishing.
            logger.exception("Unexpected error during run")
            aborted_reason = f"Unexpected error: {e}"

        outcome = self._determine_outcome(turn, aborted_reason)
        self._emit(
            RunEventType.RUN_FINISHED,
            {
                "verdict": outcome.verdict.value,
                "summary": outcome.summary,
                "aborted_reason": aborted_reason,
                "findings_count": len(self.findings),
            },
        )
        return SessionResult(
            outcome=outcome,
            findings=self.findings,
            trace=self._trace,
            frames=self._frames,
            tool_calls_used=self._tool_call_count,
            aborted_reason=aborted_reason,
            plan=self.plan,
            notes=self.notes,
        )

    def _redact(self, args: dict) -> dict[str, object]:
        """Strip credential values out of tool args before they're persisted
        to the trace (and so into run.json/report.html). The model still sees
        the real value -- this only affects what gets written to disk."""
        if self.project is None or not self.project.credentials:
            return args
        secret_values = {c.value for c in self.project.credentials if c.value}
        if not secret_values:
            return args
        return {k: ("***" if isinstance(v, str) and v in secret_values else v) for k, v in args.items()}

    def _on_text_chunk(self, text: str) -> None:
        self._emit(RunEventType.MODEL_TEXT, {"text": text})

    def _determine_outcome(self, turn: Turn | None, aborted_reason: str | None) -> RunOutcome:
        if self.finished:
            return self.finished[-1]
        if aborted_reason:
            return RunOutcome(verdict=Verdict.INCONCLUSIVE, summary=aborted_reason)
        summary = (turn.text if turn else None) or "Model ended the turn without calling finish"
        return RunOutcome(verdict=Verdict.INCONCLUSIVE, summary=summary)

    async def _on_tool_call(self, name: str, args: dict) -> tuple[dict, bytes | None]:
        assert self._current_tree is not None

        self._tool_call_count += 1
        if self._tool_call_count > self.max_turns:
            raise _MaxTurnsExceeded()

        self._emit(RunEventType.TOOL_CALL_STARTED, {"index": self._tool_call_count - 1, "tool_name": name, "args": args})

        ctx = ToolContext(
            driver=self.driver,
            tree=self._current_tree,
            findings=self.findings,
            finished=self.finished,
            notes=self.notes,
            plan=self.plan,
        )
        result = self.registry.dispatch(name, args, ctx)

        if name == "report_finding" and result.ok and self.findings:
            finding = self.findings[-1]
            self._emit(
                RunEventType.FINDING,
                {"severity": finding.severity.value, "summary": finding.summary, "detail": finding.detail},
            )
        if name == "update_plan" and result.ok:
            self._emit(RunEventType.PLAN_UPDATED, {"plan": [step.model_dump() for step in self.plan]})

        frame: bytes | None = None
        if name in _ACTION_TOOLS and result.ok:
            self._current_tree = self.driver.wait_for_settle(
                self.settle_poll_interval_s, self.settle_max_wait_s
            )
            frame = self.frame_source.capture()

        digest = self._current_tree.digest()
        self._track_progress(name, args, digest)

        payload: dict[str, object] = {
            "ok": result.ok,
            "message": result.message,
            "ui_hierarchy": self._current_tree.render(),
        }
        if self._repeat_count >= _NO_PROGRESS_ABORT_AFTER:
            raise _NoProgressAbort()
        if self._repeat_count >= _NO_PROGRESS_WARN_AFTER:
            payload["warning"] = (
                "No progress detected: this exact action has been repeated with no UI "
                "change. Try a different element, scroll to reveal more content, or "
                "call finish if you are stuck."
            )

        self._emit(
            RunEventType.TOOL_CALL_FINISHED,
            {
                "index": self._tool_call_count - 1,
                "tool_name": name,
                "result_ok": result.ok,
                "result_message": result.message,
                "frame": base64.b64encode(frame).decode("ascii") if frame is not None else None,
            },
        )

        self._trace.append(
            TraceEntry(
                index=self._tool_call_count - 1,
                tool_name=name,
                args=self._redact(args),
                result_ok=result.ok,
                result_message=result.message,
                ui_hierarchy_digest=digest,
                timestamp=time.time(),
            )
        )
        self._frames.append(frame)

        return payload, frame

    def _track_progress(self, name: str, args: dict, digest: str) -> None:
        signature = (name, repr(sorted(args.items())))
        if digest == self._last_digest and signature == self._repeat_signature:
            self._repeat_count += 1
        else:
            self._repeat_count = 0
        self._repeat_signature = signature
        self._last_digest = digest
