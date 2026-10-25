from __future__ import annotations

import asyncio
import base64
import logging
import time
from dataclasses import dataclass, field

from visionagent.core.device import DeviceDriver
from visionagent.core.events import EventSink, RunEvent, RunEventType
from visionagent.core.frames import FrameSource
from visionagent.core.models import (
    ActionResult,
    Finding,
    RunOutcome,
    TraceEntry,
    UiNode,
    UiTree,
    Verdict,
)
from visionagent.core.projects import PlanStep, Project, Workflow, render_brief
from visionagent.core.tools.registry import ToolContext, ToolRegistry, default_registry
from visionagent.llm.client import LLMRequestFailed
from visionagent.llm.gemini import GeminiClient, GeminiRequestFailed, Turn

logger = logging.getLogger(__name__)

SYSTEM_INSTRUCTION = """\
You are an autonomous UI testing agent for a native Android app. You act \
exclusively through tool calls -- you have no other way to affect the device.

Each time you act, you receive back: whether the action succeeded, a screenshot of \
the resulting screen, and a compacted UI hierarchy as indented text. Each hierarchy \
line looks like:

  [element_id] ClassName (flags) role=category "visible text or label" id=resource-id scroll=more-below

- flags: C=clickable, S=scrollable, K=checkable, E=editable, L=long-clickable.
- role is a best-guess widget category (button, text-field, list, image, switch, ...) \
inferred from the element's class -- a second signal for interactivity that's \
useful precisely when clickable is missing or wrong, which happens often on \
Compose/Flutter/canvas-drawn UIs. Don't skip an element just because it isn't \
flagged clickable if its role or label suggests it's tappable.
- scroll=more-above/more-below/more-left/more-right appears on scrollable elements \
whose content runs past what's currently visible in that direction. Its absence \
after you've actually scrolled that way means you've confirmed the edge, not that \
you haven't looked.

Always act by element_id when one is available -- it is far more reliable than \
guessing screen coordinates. Only fall back to raw x,y for canvas/game surfaces \
with no accessible hierarchy.

Explore and interact like a careful human tester: read labels, don't assume, and \
verify outcomes against the goal rather than assuming an action worked. If you \
notice anything wrong -- a crash, a broken layout, incorrect data, a dead-end -- \
call report_finding immediately and keep going; don't wait until the end.

State explicitly, after every action, whether anything actually changed on screen \
-- don't assume an action worked just because you intended it to. The tool result \
tells you outright: an action that produced no observable change comes back with \
no_visible_change: true. When that happens on a tap, don't retry the identical tap \
-- look for a hint suggesting the element's parent bounds instead (the accessible \
node and the real touch target don't always line up), or try a different element \
entirely.

Before calling finish, make sure you've actually scrolled every scrollable region \
you've encountered that still shows more content (scroll=more-below and similar) \
-- unless the goal is obviously satisfied by what's already on screen. Use \
scroll_to_end to sweep a whole list/feed in one deterministic call instead of \
guessing how many individual scroll calls are enough. If you call finish while a \
region like this hasn't been scrolled at all, it will be rejected once with a \
pointer to which element to check -- treat that as a real instruction, scroll it, \
then call finish again.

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

_ACTION_TOOLS = frozenset(
    {"tap", "input_text", "scroll", "scroll_to_end", "press_key", "launch_app", "stop_app", "restart_app"}
)

_NO_PROGRESS_WARN_AFTER = 3
_NO_PROGRESS_ABORT_AFTER = 6


class _MaxTurnsExceeded(Exception):
    pass


class _NoProgressAbort(Exception):
    pass


@dataclass
class _ContainerScrollState:
    ever_scrolled: bool = False
    # direction value ("up"/"down"/"left"/"right") -> observed "scrolling this
    # way produced no hierarchy change", i.e. this container is at that edge.
    at_end: dict[str, bool] = field(default_factory=dict)


class _ScrollTracker:
    """Tracks, per scrollable container, whether it was ever scrolled this
    session and which edges were actually confirmed by scrolling into them.
    Keyed by resource_id when present, else class name + bounds --
    `element_id` is only stable within one turn, so it can't identify a
    container across the session the way this needs to."""

    def __init__(self) -> None:
        self._state: dict[str, _ContainerScrollState] = {}

    @staticmethod
    def _key(node: UiNode) -> str:
        if node.resource_id:
            return node.resource_id
        b = node.bounds
        return f"{node.class_name}:{b.left},{b.top},{b.right},{b.bottom}"

    @staticmethod
    def _target(tree: UiTree, args: dict) -> UiNode | None:
        element_id = args.get("element_id")
        if element_id is not None:
            node = tree.find(int(element_id))
            if node is not None and node.scrollable:
                return node
        # No anchor given (or it wasn't itself scrollable) -- both `scroll`
        # and `scroll_to_end` fall back to the screen center in that case, so
        # assume whichever scrollable region is largest is the one that
        # actually moved. A heuristic, not a certainty, but cheap and usually
        # right on the common one-dominant-list screen.
        scrollables = [n for n in tree.nodes if n.scrollable]
        if not scrollables:
            return None
        return max(scrollables, key=lambda n: (n.bounds.right - n.bounds.left) * (n.bounds.bottom - n.bounds.top))

    def note_scroll(self, tree: UiTree, args: dict, *, changed: bool) -> None:
        node = self._target(tree, args)
        if node is None:
            return
        state = self._state.setdefault(self._key(node), _ContainerScrollState())
        state.ever_scrolled = True
        if not changed:
            direction = str(args.get("direction", ""))
            if direction:
                state.at_end[direction] = True

    def overlay(self, tree: UiTree) -> UiTree:
        """A copy of `tree` where a scrollable node's content_above/below/
        left/right are cleared wherever we've *confirmed by actually
        scrolling* that direction is a dead end -- observed fact overrides
        the raw bounds-overflow guess computed at parse time."""
        patched = []
        for node in tree.nodes:
            state = self._state.get(self._key(node)) if node.scrollable else None
            if state is None or not state.at_end:
                patched.append(node)
                continue
            update: dict[str, object] = {}
            if state.at_end.get("down"):
                update["content_below"] = False
            if state.at_end.get("up"):
                update["content_above"] = False
            if state.at_end.get("left"):
                update["content_left"] = False
            if state.at_end.get("right"):
                update["content_right"] = False
            patched.append(node.model_copy(update=update) if update else node)
        return UiTree(nodes=patched)

    def unscrolled_overflowing(self, tree: UiTree) -> UiNode | None:
        """The first scrollable container that (per the raw bounds-overflow
        guess) still has more content in some direction but was never
        scrolled at all this session -- what gates `finish` in 1.3."""
        for node in tree.nodes:
            if not node.scrollable:
                continue
            if not (node.content_above or node.content_below or node.content_left or node.content_right):
                continue
            state = self._state.get(self._key(node))
            if state is None or not state.ever_scrolled:
                return node
        return None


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
        client: GeminiClient | None = None,
        on_event: EventSink | None = None,
        project: Project | None = None,
        workflow: Workflow | None = None,
        message_queue: asyncio.Queue[str] | None = None,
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
        # The standing project/workflow this session belongs to, if any.
        # Drives the brief sent alongside the goal (render_brief) and
        # credential redaction in the persisted trace -- both None for a
        # one-off run, exactly like today. A project always comes with a
        # workflow (there's no meaningful project-only brief anymore).
        self.project = project
        self.workflow = workflow
        # Web-UI-only: lets a user queue a message into a running session
        # (see llm/gemini.py's run_turn's drain_messages hook). None for the
        # CLI path, same zero-cost-when-unset pattern as on_event.
        self._message_queue = message_queue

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

        # Groups tool calls with the model commentary that preceded them, for
        # the turn-grouped feed/report (see _on_text_chunk). Step 0 covers
        # everything before the first tool call. _step_text accumulates each
        # step's commentary as it streams in, so it can be attached to that
        # step's TraceEntry-ies -- otherwise commentary only ever reaches the
        # live event stream and never reaches run.json/report.html.
        self._step = 0
        self._step_has_tool_call = False
        self._step_text: dict[int, str] = {}

        self._scroll_tracker = _ScrollTracker()
        # The scroll-coverage `finish` gate (1.3) fires at most once per
        # session so a false-positive overflow guess can never deadlock a run.
        self._finish_gate_used = False

    def _emit(self, event_type: RunEventType, data: dict[str, object]) -> None:
        if self._on_event is not None:
            self._on_event(RunEvent(type=event_type, data=data))

    def _drain_messages(self) -> list[str]:
        assert self._message_queue is not None
        messages: list[str] = []
        while True:
            try:
                messages.append(self._message_queue.get_nowait())
            except asyncio.QueueEmpty:
                return messages

    async def run(self, goal: str) -> SessionResult:
        start = time.monotonic()
        client = self._client_override or GeminiClient(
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
                _loop = asyncio.get_running_loop()

                def _initial_settle_and_frame() -> tuple[UiTree, bytes]:
                    tree = self.driver.wait_for_settle(self.settle_poll_interval_s, self.settle_max_wait_s)
                    return tree, self.frame_source.capture()

                self._current_tree, initial_frame = await _loop.run_in_executor(None, _initial_settle_and_frame)
                self._last_digest = self._current_tree.digest()
                brief = render_brief(self.project, self.workflow) if self.project and self.workflow else None
                await client.send_goal(goal, initial_frame, self._current_tree.render(), brief=brief)

                remaining = start + self.turn_timeout_s - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                turn = await asyncio.wait_for(
                    client.run_turn(
                        self._on_tool_call,
                        on_text_chunk=self._on_text_chunk,
                        drain_messages=self._drain_messages if self._message_queue is not None else None,
                    ),
                    timeout=remaining,
                )
        except (GeminiRequestFailed, LLMRequestFailed) as e:
            aborted_reason = f"LLM request could not be completed: {e}"
        except TimeoutError:
            aborted_reason = f"Run exceeded the {self.turn_timeout_s}s timeout"
        except _MaxTurnsExceeded:
            aborted_reason = f"Exceeded max_turns ({self.max_turns}) without the model calling finish"
        except _NoProgressAbort:
            aborted_reason = "Aborted: repeated the same action with no UI change"
        except Exception as e:
            # Anything else (e.g. a non-retryable google.genai.errors.APIError,
            # such as a 4xx) must still end the run cleanly -- callers
            # (RunManager, the CLI) rely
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
        # A new step opens the moment commentary resumes after at least one
        # tool call -- this is what lets the web UI (and report.html) group
        # the feed into turn cards without either side re-deriving it.
        if self._step_has_tool_call:
            self._step += 1
            self._step_has_tool_call = False
        self._step_text[self._step] = self._step_text.get(self._step, "") + text
        self._emit(RunEventType.MODEL_TEXT, {"text": text, "step": self._step})

    def _determine_outcome(self, turn: Turn | None, aborted_reason: str | None) -> RunOutcome:
        if self.finished:
            return self.finished[-1]
        if aborted_reason:
            return RunOutcome(verdict=Verdict.INCONCLUSIVE, summary=aborted_reason)
        summary = (turn.text if turn else None) or "Model ended the turn without calling finish"
        return RunOutcome(verdict=Verdict.INCONCLUSIVE, summary=summary)

    def _gate_finish(self, tree: UiTree) -> ActionResult | None:
        """Blocks the first `finish` call while a known-scrollable container
        still looks unexplored (1.3) -- returns the rejection ActionResult to
        use in place of actually dispatching `finish`, or None to let it
        through normally. Fires at most once per session."""
        if self._finish_gate_used:
            return None
        node = self._scroll_tracker.unscrolled_overflowing(tree)
        if node is None:
            return None
        self._finish_gate_used = True
        directions = [
            label
            for present, label in (
                (node.content_below, "below"),
                (node.content_above, "above"),
                (node.content_right, "to the right"),
                (node.content_left, "to the left"),
            )
            if present
        ]
        where = " and ".join(directions) or "off-screen"
        label = node.class_name.rsplit(".", 1)[-1]
        if node.resource_id:
            label += f" id={node.resource_id}"
        return ActionResult(
            ok=False,
            message=(
                f"Not yet: [{node.element_id}] ({label}) still has more content {where} that "
                "hasn't been scrolled into view this session. Scroll it (or use scroll_to_end), "
                "check whether anything relevant to the goal is down there, then call finish again."
            ),
        )

    def _parent_hint(self, tree: UiTree, args: dict) -> str | None:
        """For a tap that produced no visible change, suggests the element's
        parent bounds as the next thing to try (1.4/1.6's fallback ladder) --
        a hint for the model to act on, not an automatic retry, since a blind
        second tap could double-submit something real."""
        element_id = args.get("element_id")
        if element_id is None:
            return None
        node = tree.find(int(element_id))
        if node is None or node.parent_id is None:
            return None
        parent = tree.find(node.parent_id)
        if parent is None:
            return None
        return (
            f"tap on [{node.element_id}] produced no UI change. Its parent is "
            f"[{parent.element_id}] ({parent.class_name.rsplit('.', 1)[-1]}) -- tapping the "
            "parent's bounds often works when the accessible node and the real touch target "
            "don't line up."
        )

    async def _on_tool_call(self, name: str, args: dict) -> tuple[dict, bytes | None]:
        assert self._current_tree is not None

        self._tool_call_count += 1
        if self._tool_call_count > self.max_turns:
            raise _MaxTurnsExceeded()

        self._emit(
            RunEventType.TOOL_CALL_STARTED,
            {"index": self._tool_call_count - 1, "tool_name": name, "args": args, "step": self._step},
        )
        self._step_has_tool_call = True

        pre_digest = self._current_tree.digest()
        ctx = ToolContext(
            driver=self.driver,
            tree=self._current_tree,
            findings=self.findings,
            finished=self.finished,
            notes=self.notes,
            plan=self.plan,
        )

        gated = self._gate_finish(self._current_tree) if name == "finish" else None
        result = gated if gated is not None else self.registry.dispatch(name, args, ctx)

        if name == "report_finding" and result.ok and self.findings:
            finding = self.findings[-1]
            self._emit(
                RunEventType.FINDING,
                {
                    "severity": finding.severity.value,
                    "summary": finding.summary,
                    "detail": finding.detail,
                    "step": self._step,
                },
            )
        if name == "update_plan" and result.ok:
            self._emit(RunEventType.PLAN_UPDATED, {"plan": [step.model_dump() for step in self.plan]})

        frame: bytes | None = None
        no_visible_change = False
        if name in _ACTION_TOOLS and result.ok:
            _loop = asyncio.get_running_loop()

            def _settle_and_cap() -> tuple[UiTree, bytes]:
                tree = self.driver.wait_for_settle(self.settle_poll_interval_s, self.settle_max_wait_s)
                return tree, self.frame_source.capture()

            self._current_tree, frame = await _loop.run_in_executor(None, _settle_and_cap)
            no_visible_change = self._current_tree.digest() == pre_digest

        if name in ("scroll", "scroll_to_end") and result.ok:
            self._scroll_tracker.note_scroll(ctx.tree, args, changed=not no_visible_change)

        digest = self._current_tree.digest()
        self._track_progress(name, args, digest)

        rendered_tree = self._scroll_tracker.overlay(self._current_tree)
        payload: dict[str, object] = {
            "ok": result.ok,
            "message": result.message,
            "ui_hierarchy": rendered_tree.render(),
        }
        if no_visible_change:
            payload["no_visible_change"] = True
            hint = self._parent_hint(ctx.tree, args) if name == "tap" else None
            if hint:
                payload["hint"] = hint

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
                "step": self._step,
                "no_visible_change": no_visible_change,
                "hint": payload.get("hint"),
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
                step=self._step,
                preceding_text=self._step_text.get(self._step, ""),
                no_visible_change=no_visible_change,
                hint=str(payload.get("hint") or ""),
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
