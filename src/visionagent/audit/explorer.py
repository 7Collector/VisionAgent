from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from visionagent.audit.appmap import (
    AppMapBuilder,
    children_map,
    element_key,
    element_ref,
    node_label,
    normalize_label,
    parent_map,
    screen_fingerprint,
    screen_title,
    short_class,
    short_resource_id,
    shortest_path,
)
from visionagent.audit.evidence import EvidenceStore
from visionagent.audit.models import ActionKind, AuditConfig, Screen, StepAction, Transition
from visionagent.audit.navigator import NavAction, Navigator
from visionagent.audit.transition import TransitionCapture, capture_transition, observe_screen
from visionagent.core.device import DeviceDriver
from visionagent.core.diagnostics import (
    CrashEvent,
    DeviceCondition,
    DeviceDiagnostics,
    FrameStats,
    MemorySample,
)
from visionagent.core.models import ActionResult, NavKey, ScrollDirection, UiNode, UiTree

# The goal-less crawl loop. Deterministic depth-first exploration: tap every
# untried candidate on the current screen (top-to-bottom, left-to-right),
# scroll to reveal more, then go BACK; relaunch and replay a recorded path
# when BACK can't get us to screens with untried candidates. No model call in
# the common path -- the optional Navigator is only consulted for forms and
# dead ends. Every action goes through capture_transition, so settling and
# the animation frame burst come from the same screenshots.
#
# All blocking device calls run via asyncio.to_thread so the judge's tasks
# keep running on the event loop while the device is busy; callbacks are
# invoked on the event-loop thread and must be cheap.

logger = logging.getLogger(__name__)

STATEFUL_ROLES = frozenset({"switch", "checkbox", "radio"})

INTERACTIVE_ROLES = frozenset(
    {"button", "image-button", "tab", "chip", "card", "checkbox", "switch", "radio", "select"}
)
MAX_SCROLLS_PER_SCREEN = 4
REPLAY_SCROLL_ATTEMPTS = 4
MAX_CONSECUTIVE_FAILURES = 5
MEMORY_SAMPLE_EVERY = 15
MEMORY_PRESSURE_EVERY = 10
# Two members of a same-shaped sibling group (list rows, grid cells) leading
# to the same screen template => the rest of the group is the same template
# with different data; skip it.
GROUP_SKIP_AFTER = 2

FORM_SITUATION = (
    "This screen has input fields (e.g. a sign-in form). Fill them using the credentials "
    "if relevant and submit, or return [] to skip."
)
STUCK_SITUATION = (
    "The explorer is stuck on this screen: every visible element has been tried and pressing "
    "Back does nothing. Plan the actions that dismiss this screen or move on to another part "
    "of the app, or return [] if there is no safe way."
)

ScreenCallback = Callable[[Screen, UiTree, bytes], None]
TransitionCallback = Callable[[Transition, list[bytes]], None]
CrashCallback = Callable[[CrashEvent, str | None], None]


@dataclass
class ExploreResult:
    status: str  # "completed" | "budget" | "aborted"
    reason: str
    actions: int
    screens: list[str]
    duration_s: float
    memory: list[MemorySample]


@dataclass
class _Observation:
    fingerprint: str
    screen: Screen
    tree: UiTree
    image: bytes


@dataclass
class _Candidate:
    key: str
    node: UiNode
    label: str
    group: str


@dataclass
class _Frontier:
    """Exploration state for one screen fingerprint."""

    tried: set[str] = field(default_factory=set)
    known: set[str] = field(default_factory=set)  # every candidate key ever seen here
    group_dests: dict[str, list[str]] = field(default_factory=dict)
    skip_groups: set[str] = field(default_factory=set)
    scrolls: int = 0
    scroll_done: bool = False
    exhausted: bool = False
    asked_form: bool = False
    asked_stuck: bool = False


class _BudgetHit(Exception):
    pass


class _Outcome:
    SAME = "same"  # still on the same screen fingerprint
    CHANGED = "changed"  # moved to another screen (or same screen, new content)
    LEFT = "left"  # BACK left the app; caller decides what to do
    RELAUNCHED = "relaunched"  # crash/external handled by relaunching or returning


_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _normalize_for_match(text: str) -> str:
    return " " + _NON_ALNUM.sub(" ", _CAMEL.sub(" ", text).lower()).strip() + " "


def matches_avoid(texts: list[str], avoid_labels: list[str]) -> bool:
    """Word-start match (case-insensitive) of any avoid label against any of
    `texts`: "pay" matches "Pay now"/"payments" but not "display";
    resource ids are split on _/-/camelCase first ("btnLogout" -> "btn
    logout")."""
    hay = [_normalize_for_match(t) for t in texts if t]
    for raw in avoid_labels:
        needle = _NON_ALNUM.sub(" ", raw.lower()).strip()
        if not needle:
            continue
        if any((" " + needle) in h for h in hay):
            return True
    return False


def redact(text: str, credentials: dict[str, str]) -> str:
    out = text
    for value in sorted((v for v in credentials.values() if v), key=len, reverse=True):
        out = out.replace(value, "***")
    return out


def _content_sig(tree: UiTree) -> str:
    """UiTree.digest() plus checked/selected state, so a toggled switch or a
    newly selected chip counts as "new content" on the same screen."""
    flags = "".join(f"{int(n.checked)}{int(n.selected)}" for n in tree.nodes)
    return f"{tree.digest()}:{flags}"


class Explorer:
    def __init__(
        self,
        *,
        driver: DeviceDriver,
        diagnostics: DeviceDiagnostics | None,
        config: AuditConfig,
        condition: DeviceCondition,
        app_map: AppMapBuilder,
        evidence: EvidenceStore,
        navigator: Navigator | None = None,
        credentials: dict[str, str] | None = None,
        on_screen: ScreenCallback | None = None,
        on_transition: TransitionCallback | None = None,
        on_crash: CrashCallback | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._driver = driver
        self._diag = diagnostics
        self._config = config
        self._condition = condition
        self._map = app_map
        self._evidence = evidence
        self._navigator = navigator
        self._credentials = dict(credentials or {})
        self._on_screen = on_screen
        self._on_transition = on_transition
        self._on_crash = on_crash
        self._clock = clock
        self._sleep = sleep
        self._pkg = config.package

        self._screen_w = 1080
        self._screen_h = 2400
        self._frontiers: dict[str, _Frontier] = {}
        self._cur: _Observation | None = None
        self._launch_fp: str | None = None
        self._run_screens: list[str] = []
        self._actions = 0
        self._memory: list[MemorySample] = []
        self._edges: set[tuple[str, str, str]] = set()
        self._real_inputs: dict[str, str] = {}  # element key -> unredacted input text, for replay
        self._diag_disabled: set[str] = set()
        self._needs_observe = False
        self._start = 0.0
        self.failures = 0  # total failed steps (logged, not fatal unless consecutive)

    # -- public ---------------------------------------------------------------

    async def run(self) -> ExploreResult:
        self._start = self._clock()
        try:
            status, reason = await self._run_loop()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # never escape run()
            logger.exception("explorer crashed")
            status, reason = "aborted", f"unexpected error: {exc!r}"
        try:
            await self._sample_memory()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("final memory sample failed")
        return ExploreResult(
            status=status,
            reason=reason,
            actions=self._actions,
            screens=list(self._run_screens),
            duration_s=self._clock() - self._start,
            memory=list(self._memory),
        )

    # -- main loop --------------------------------------------------------------

    async def _run_loop(self) -> tuple[str, str]:
        info = await asyncio.to_thread(self._driver.info)
        self._screen_w, self._screen_h = info.screen_width, info.screen_height
        await self._sample_memory()
        consecutive = 0
        started = False
        guard = 0
        guard_limit = self._config.max_actions * 6 + 200
        while True:
            guard += 1
            if guard > guard_limit:
                return "budget", "iteration guard tripped without progress"
            if started:
                hit = self._budget_reason()
                if hit:
                    return "budget", hit
            try:
                if not started:
                    if await asyncio.to_thread(self._driver.current_app) not in ("", self._pkg):
                        await asyncio.to_thread(self._driver.launch_app, self._pkg)
                    await self._observe(set_launch=True)
                    started = True
                    continue
                if self._needs_observe or self._cur is None:
                    await self._observe()
                done = await self._step()
                consecutive = 0
                if done is not None:
                    return done
            except asyncio.CancelledError:
                raise
            except _BudgetHit as hit:
                return "budget", str(hit) or "budget reached"
            except Exception as exc:  # noqa: BLE001 -- one bad step must not end the crawl
                consecutive += 1
                self.failures += 1
                self._needs_observe = True
                logger.warning("explorer step failed (%d in a row): %r", consecutive, exc)
                if consecutive >= MAX_CONSECUTIVE_FAILURES:
                    return "aborted", f"{consecutive} consecutive failures; last: {exc!r}"

    def _budget_reason(self) -> str | None:
        if self._actions >= self._config.max_actions:
            return f"max_actions ({self._config.max_actions}) reached"
        if len(self._run_screens) >= self._config.max_screens:
            return f"max_screens ({self._config.max_screens}) reached"
        if self._clock() - self._start >= self._config.max_duration_s:
            return f"max_duration_s ({self._config.max_duration_s}) reached"
        return None

    async def _step(self) -> tuple[str, str] | None:
        cur = self._require_cur()
        fr = self._frontier(cur.fingerprint)

        if (
            self._navigator is not None
            and not fr.asked_form
            and any(n.editable and n.enabled for n in cur.tree.nodes)
        ):
            fr.asked_form = True
            await self._run_navigator(FORM_SITUATION)
            return None

        if not fr.exhausted:
            cand = self._next_candidate(fr, cur.tree)
            if cand is not None:
                await self._tap_candidate(fr, cand)
                return None
            if not fr.scroll_done and fr.scrolls < MAX_SCROLLS_PER_SCREEN:
                scroller = self._largest_scrollable(cur.tree)
                if scroller is not None:
                    fr.scrolls += 1
                    before = set(fr.known)
                    fp = cur.fingerprint
                    x, y = scroller.bounds.center
                    await self._do_action(
                        StepAction(kind=ActionKind.SCROLL, direction="down"),
                        lambda: self._driver.scroll(ScrollDirection.DOWN, x, y),
                    )
                    now = self._require_cur()
                    if now.fingerprint == fp and not (fr.known - before):
                        fr.scroll_done = True
                    return None
            fr.scroll_done = True
            fr.exhausted = True

        if not self._pending_fingerprints():
            return "completed", "every discovered screen has been explored"

        if cur.fingerprint == self._launch_fp:
            # BACK from the launch screen just exits; go straight to a relaunch.
            await self._go_to_pending()
            return None

        outcome = await self._do_action(
            StepAction(kind=ActionKind.BACK), lambda: self._driver.press(NavKey.BACK)
        )
        if outcome == _Outcome.LEFT:
            await self._go_to_pending()
        elif outcome == _Outcome.SAME:
            if self._navigator is not None and not fr.asked_stuck:
                fr.asked_stuck = True
                await self._run_navigator(STUCK_SITUATION)
                if self._require_cur().fingerprint != cur.fingerprint:
                    return None
            await self._go_to_pending()
        return None

    # -- candidates ---------------------------------------------------------------

    def _candidates(self, tree: UiTree) -> list[_Candidate]:
        parents = parent_map(tree)
        children = children_map(tree, parents)

        def descendant_labels(n: UiNode) -> list[str]:
            # Labels that belong to this element itself: descendants that
            # aren't separately clickable (a row's title/subtitle, not the
            # trailing "Remove" button nested in it -- that one is its own
            # candidate and gets its own avoid check).
            out: list[str] = []
            queue = [c for c in children.get(n.element_id, []) if not c.clickable]
            while queue and len(out) < 20:
                c = queue.pop(0)
                if node_label(c):
                    out.append(node_label(c))
                queue.extend(k for k in children.get(c.element_id, []) if not k.clickable)
            return out

        def stateful(n: UiNode) -> bool:
            # The element itself, or anything inside it (a settings row whose
            # trailing switch flips when the row is tapped), holds on/off or
            # selected state.
            queue = [n]
            while queue:
                c = queue.pop()
                if c.checkable or c.role in STATEFUL_ROLES:
                    return True
                queue.extend(children.get(c.element_id, []))
            return False

        raw: list[tuple[UiNode, str, list[str]]] = []
        for n in tree.nodes:
            if not n.enabled or n.editable:
                continue
            if not self._config.allow_state_changes and stateful(n):
                continue
            if not (n.clickable or n.long_clickable or n.checkable or n.role in INTERACTIVE_ROLES):
                continue
            w = n.bounds.right - n.bounds.left
            h = n.bounds.bottom - n.bounds.top
            if w <= 0 or h <= 0:
                continue
            desc = descendant_labels(n)
            texts = [n.text, n.content_desc, short_resource_id(n.resource_id), *desc]
            if matches_avoid(texts, [*self._config.avoid_labels, *self._config.crawl_avoid_labels]):
                continue
            label = node_label(n) or (desc[0] if desc else "")
            raw.append((n, label, desc))

        # Drop a candidate nested inside a clickable candidate unless it has a
        # label of its own that differs from the outer one's (e.g. a
        # favourite icon inside a row stays; the row's title text doesn't).
        kept: list[tuple[UiNode, str]] = []
        for n, label, _desc in raw:
            inner_label = normalize_label(node_label(n))
            drop = False
            for o, olabel, _ in raw:
                if o is n or not o.clickable:
                    continue
                b, ob = n.bounds, o.bounds
                inside = b.left >= ob.left and b.top >= ob.top and b.right <= ob.right and b.bottom <= ob.bottom
                if not inside:
                    continue
                if b == ob:
                    # Identical bounds: keep whichever comes first in the tree.
                    if tree.nodes.index(o) < tree.nodes.index(n):
                        drop = True
                        break
                    continue
                if not inner_label or inner_label == normalize_label(olabel):
                    drop = True
                    break
            if not drop:
                kept.append((n, label))

        out: list[_Candidate] = []
        seen: set[str] = set()
        for n, label in sorted(kept, key=lambda t: (t[0].bounds.top, t[0].bounds.left)):
            key = self._key(n, label)
            if key in seen:
                continue
            seen.add(key)
            w = n.bounds.right - n.bounds.left
            h = n.bounds.bottom - n.bounds.top
            group = f"{n.role}|{short_class(n.class_name)}|{short_resource_id(n.resource_id)}|{w // 24}x{h // 24}"
            out.append(_Candidate(key=key, node=n, label=label, group=group))
        return out

    def _key(self, node: UiNode, label: str) -> str:
        if label and not node_label(node):
            node = node.model_copy(update={"text": label})
        return element_key(node, self._screen_w, self._screen_h)

    def _all_keyed_nodes(self, tree: UiTree) -> dict[str, tuple[UiNode, str]]:
        """key -> (node, effective label) for every node, candidates first, so
        replay can find an element by key in a fresh tree."""
        out: dict[str, tuple[UiNode, str]] = {}
        for c in self._candidates(tree):
            out.setdefault(c.key, (c.node, c.label))
        for n in tree.nodes:
            out.setdefault(element_key(n, self._screen_w, self._screen_h), (n, node_label(n)))
        return out

    def _next_candidate(self, fr: _Frontier, tree: UiTree) -> _Candidate | None:
        for c in self._candidates(tree):
            if c.key in fr.tried or c.group in fr.skip_groups:
                continue
            return c
        return None

    def _refresh_known(self, fr: _Frontier, tree: UiTree) -> None:
        for c in self._candidates(tree):
            if c.group not in fr.skip_groups:
                fr.known.add(c.key)

    @staticmethod
    def _largest_scrollable(tree: UiTree) -> UiNode | None:
        best: UiNode | None = None
        best_area = 0
        for n in tree.nodes:
            if not n.scrollable or not n.enabled:
                continue
            area = max(0, n.bounds.right - n.bounds.left) * max(0, n.bounds.bottom - n.bounds.top)
            if area > best_area:
                best, best_area = n, area
        return best

    def _frontier(self, fp: str) -> _Frontier:
        fr = self._frontiers.get(fp)
        if fr is None:
            fr = self._frontiers[fp] = _Frontier()
        return fr

    def _pending_fingerprints(self) -> list[str]:
        out = []
        for s in self._map.map.screens:
            if s.condition != self._condition:
                continue
            fr = self._frontiers.get(s.fingerprint)
            if fr is not None and not fr.exhausted:
                out.append(s.fingerprint)
        return out

    def _require_cur(self) -> _Observation:
        if self._cur is None:
            raise RuntimeError("no current observation")
        return self._cur

    # -- actions --------------------------------------------------------------------

    async def _tap_candidate(self, fr: _Frontier, cand: _Candidate) -> None:
        fr.tried.add(cand.key)
        from_fp = self._require_cur().fingerprint
        x, y = cand.node.bounds.center
        step = StepAction(kind=ActionKind.TAP, element=element_ref(cand.node, cand.key, cand.label))
        outcome = await self._do_action(step, lambda: self._driver.tap(x, y))
        now = self._require_cur()
        if outcome == _Outcome.CHANGED and now.fingerprint != from_fp:
            dests = fr.group_dests.setdefault(cand.group, [])
            dests.append(now.fingerprint)
            if dests.count(now.fingerprint) >= GROUP_SKIP_AFTER:
                fr.skip_groups.add(cand.group)

    async def _do_action(self, step: StepAction, act: Callable[[], ActionResult]) -> str:
        """Executes one action through capture_transition and handles
        everything that can follow it: crashes, leaving the app, new/known
        screens, transition recording. Updates self._cur."""
        if self._actions >= self._config.max_actions:
            raise _BudgetHit(f"max_actions ({self._config.max_actions}) reached")
        cur = self._require_cur()
        await self._diag_call("reset_frame_stats", self._pkg)
        cap: TransitionCapture = await asyncio.to_thread(
            capture_transition, self._driver, act, sleep=self._sleep, clock=self._clock
        )
        self._actions += 1
        stats = await self._diag_call("frame_stats", self._pkg)
        stats = stats if isinstance(stats, FrameStats) else None
        await self._periodic_diagnostics()

        crashed = await self._check_crashes(cur.screen.id)
        app = await asyncio.to_thread(self._driver.current_app)
        if crashed and app != self._pkg:
            logger.info("app died after %s; relaunching", step.kind.value)
            await self._relaunch(stop=False)
            return _Outcome.RELAUNCHED
        if app and app != self._pkg:
            if step.kind == ActionKind.BACK:
                return _Outcome.LEFT
            self._record(cur.screen.id, "external", step, cap, stats)
            await asyncio.to_thread(self._driver.press, NavKey.BACK)
            if await asyncio.to_thread(self._driver.current_app) != self._pkg:
                await self._relaunch(stop=False)
            else:
                await self._observe()
            return _Outcome.RELAUNCHED

        obs = await self._ingest(cap.settled_image, cap.tree)
        changed = obs.fingerprint != cur.fingerprint or _content_sig(cap.tree) != _content_sig(cur.tree)
        if changed and cap.result.ok:
            self._record(cur.screen.id, obs.screen.id, step, cap, stats)
        self._cur = obs
        if not changed:
            return _Outcome.SAME
        return _Outcome.CHANGED if obs.fingerprint != cur.fingerprint or step.kind != ActionKind.BACK else _Outcome.SAME

    def _record(
        self,
        from_id: str,
        to_id: str,
        step: StepAction,
        cap: TransitionCapture,
        stats: FrameStats | None,
    ) -> None:
        el = step.element
        sig = f"{step.kind.value}|{el.key if el else ''}|{step.direction}"
        edge = (from_id, to_id, sig)
        if edge in self._edges:
            return
        self._edges.add(edge)
        index = len(self._map.map.transitions)
        paths = self._evidence.save_burst(index, cap.frames)
        t = self._map.add_transition(
            from_screen=from_id,
            to_screen=to_id,
            action=step,
            frames=paths,
            frame_times_ms=cap.frame_times_ms,
            settle_ms=cap.settle_ms,
            frame_stats=stats,
            condition=self._condition,
        )
        if self._on_transition is not None:
            try:
                self._on_transition(t, list(cap.frames))
            except Exception:
                logger.exception("on_transition callback failed")

    async def _observe(self, *, set_launch: bool = False) -> _Observation:
        cap = await asyncio.to_thread(observe_screen, self._driver, sleep=self._sleep, clock=self._clock)
        obs = await self._ingest(cap.settled_image, cap.tree)
        self._cur = obs
        self._needs_observe = False
        if set_launch:
            self._launch_fp = obs.fingerprint
        return obs

    async def _ingest(self, image: bytes, tree: UiTree) -> _Observation:
        fp = screen_fingerprint(tree, self._screen_w, self._screen_h)
        screen = self._map.find_screen(fp, self._condition)
        if screen is None:
            # Tree space, not image space: every bbox downstream (checks,
            # model boxes, annotations) is in hierarchy coordinates.
            size = (self._screen_w, self._screen_h)
            screen = self._map.add_screen(
                fingerprint=fp,
                title=screen_title(tree, self._screen_h),
                activity="",
                screenshot="",
                width=size[0],
                height=size[1],
                condition=self._condition,
                tree=tree,
            )
            screen.screenshot = await asyncio.to_thread(self._evidence.save_screen, screen.id, image)
            self._run_screens.append(screen.id)
            if self._on_screen is not None:
                try:
                    self._on_screen(screen, tree, image)
                except Exception:
                    logger.exception("on_screen callback failed")
        else:
            self._map.note_visit(screen.id)
        self._refresh_known(self._frontier(fp), tree)
        return _Observation(fingerprint=fp, screen=screen, tree=tree, image=image)

    async def _relaunch(self, *, stop: bool) -> None:
        if stop:
            await asyncio.to_thread(self._driver.stop_app, self._pkg)
        await asyncio.to_thread(self._driver.launch_app, self._pkg)
        await self._check_crashes(None)
        await self._observe(set_launch=True)

    async def _go_to_pending(self) -> None:
        """Relaunch, then replay the shortest recorded path to a screen that
        still has untried candidates. A target that can't be reached is
        marked exhausted so the crawl always makes progress."""
        await self._relaunch(stop=True)
        cur = self._require_cur()
        if not self._frontier(cur.fingerprint).exhausted:
            return
        for target_fp in self._pending_fingerprints():
            if target_fp == cur.fingerprint:
                continue
            target = self._map.find_screen(target_fp, self._condition)
            if target is None:
                self._frontier(target_fp).exhausted = True
                continue
            path = shortest_path(self._map.map, cur.screen.id, target.id, self._condition)
            if not path:
                logger.info("no replayable path to %s; marking it exhausted", target.id)
                self._frontier(target_fp).exhausted = True
                continue
            ok = True
            for step in path:
                if not await self._replay_step(step):
                    ok = False
                    break
            if ok and self._require_cur().fingerprint == target_fp:
                return
            logger.info("replay to %s failed; marking it exhausted", target.id)
            self._frontier(target_fp).exhausted = True
            return  # we're somewhere in the app now; let the loop continue from here

    async def _replay_step(self, step: StepAction) -> bool:
        if step.kind == ActionKind.SCROLL:
            scroller = self._largest_scrollable(self._require_cur().tree)
            if scroller is None:
                return False
            x, y = scroller.bounds.center
            direction = ScrollDirection(step.direction) if step.direction in {d.value for d in ScrollDirection} else ScrollDirection.DOWN
            out = await self._do_action(step, lambda: self._driver.scroll(direction, x, y))
            return out not in (_Outcome.LEFT, _Outcome.RELAUNCHED)
        if step.kind not in (ActionKind.TAP, ActionKind.INPUT) or step.element is None:
            return True
        found = await self._find_by_key(step.element.key)
        if found is None:
            return False
        x, y = found.bounds.center
        if step.kind == ActionKind.TAP:
            act: Callable[[], ActionResult] = lambda: self._driver.tap(x, y)
        else:
            text = self._real_inputs.get(step.element.key, step.text)
            act = self._input_act(x, y, text)
        out = await self._do_action(step, act)
        return out not in (_Outcome.LEFT, _Outcome.RELAUNCHED)

    async def _find_by_key(self, key: str) -> UiNode | None:
        start_fp = self._require_cur().fingerprint
        for attempt in range(REPLAY_SCROLL_ATTEMPTS + 1):
            cur = self._require_cur()
            hit = self._all_keyed_nodes(cur.tree).get(key)
            if hit is not None:
                return hit[0]
            if attempt == REPLAY_SCROLL_ATTEMPTS or cur.fingerprint != start_fp:
                return None
            scroller = self._largest_scrollable(cur.tree)
            if scroller is None:
                return None
            x, y = scroller.bounds.center
            out = await self._do_action(
                StepAction(kind=ActionKind.SCROLL, direction="down"),
                lambda x=x, y=y: self._driver.scroll(ScrollDirection.DOWN, x, y),
            )
            if out == _Outcome.SAME:
                return None  # end of the list
        return None

    def _input_act(self, x: int, y: int, text: str) -> Callable[[], ActionResult]:
        def act() -> ActionResult:
            tapped = self._driver.tap(x, y)
            if not tapped.ok:
                return tapped
            return self._driver.input_text(text)

        return act

    # -- navigator --------------------------------------------------------------------

    async def _run_navigator(self, situation: str) -> None:
        assert self._navigator is not None
        cur = self._require_cur()
        try:
            plan = await self._navigator.plan(
                screenshot=cur.image,
                tree=cur.tree,
                situation=situation,
                credentials=dict(self._credentials),
                instructions=self._config.instructions,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("navigator failed")
            return
        plan_tree = cur.tree
        plan_fr = self._frontier(cur.fingerprint)
        for nav in plan:
            outcome = await self._execute_nav(nav, plan_tree, plan_fr)
            if outcome in (_Outcome.LEFT, _Outcome.RELAUNCHED):
                break

    async def _execute_nav(self, nav: NavAction, plan_tree: UiTree, plan_fr: _Frontier) -> str | None:
        if nav.kind == "back":
            return await self._do_action(
                StepAction(kind=ActionKind.BACK), lambda: self._driver.press(NavKey.BACK)
            )
        node = plan_tree.find(nav.element_id) if nav.element_id is not None else None
        if nav.kind == "scroll":
            target = node if node is not None and node.scrollable else self._largest_scrollable(self._require_cur().tree)
            if target is None:
                return None
            x, y = target.bounds.center
            valid = {d.value for d in ScrollDirection}
            direction = ScrollDirection(nav.direction) if nav.direction in valid else ScrollDirection.DOWN
            return await self._do_action(
                StepAction(kind=ActionKind.SCROLL, direction=direction.value),
                lambda: self._driver.scroll(direction, x, y),
            )
        if node is None:
            return None
        label = node_label(node)
        if nav.kind == "tap":
            # The hard avoid list binds the navigator too (crawl_avoid_labels
            # deliberately doesn't -- it may press "Send OTP" to finish a form).
            texts = [node.text, node.content_desc, short_resource_id(node.resource_id)]
            if matches_avoid(texts, self._config.avoid_labels):
                logger.info("navigator asked to tap avoided element %r; skipped", label)
                return None
        key = self._key(node, label)
        live = self._all_keyed_nodes(self._require_cur().tree).get(key)
        bounds = live[0].bounds if live is not None else node.bounds
        x, y = bounds.center
        ref = element_ref(node, key, label)
        ref.bounds = bounds
        if nav.kind == "tap":
            plan_fr.tried.add(key)
            return await self._do_action(
                StepAction(kind=ActionKind.TAP, element=ref), lambda: self._driver.tap(x, y)
            )
        # input: the device gets the real text; the AppMap/trace only the redacted one.
        self._real_inputs[key] = nav.text
        step = StepAction(kind=ActionKind.INPUT, element=ref, text=redact(nav.text, self._credentials))
        return await self._do_action(step, self._input_act(x, y, nav.text))

    # -- diagnostics --------------------------------------------------------------------

    async def _diag_call(self, name: str, *args: Any) -> Any:
        if self._diag is None or name in self._diag_disabled:
            return None
        try:
            return await asyncio.to_thread(getattr(self._diag, name), *args)
        except NotImplementedError:
            self._diag_disabled.add(name)
            return None
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- diagnostics are best-effort
            logger.warning("diagnostics.%s failed: %r", name, exc)
            return None

    async def _check_crashes(self, screen_id: str | None) -> bool:
        events = await self._diag_call("drain_crashes", self._pkg)
        if not events:
            return False
        for ev in events:
            if self._on_crash is not None:
                try:
                    self._on_crash(ev, screen_id)
                except Exception:
                    logger.exception("on_crash callback failed")
        return True

    async def _sample_memory(self) -> None:
        sample = await self._diag_call("memory_sample", self._pkg)
        if isinstance(sample, MemorySample):
            self._memory.append(sample)

    async def _periodic_diagnostics(self) -> None:
        if self._condition == DeviceCondition.LOW_MEMORY and self._actions % MEMORY_PRESSURE_EVERY == 0:
            await self._diag_call("memory_pressure", self._pkg)
        if self._actions % MEMORY_SAMPLE_EVERY == 0:
            await self._sample_memory()
