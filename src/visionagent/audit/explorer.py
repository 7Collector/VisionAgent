from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from visionagent.audit.appmap import (
    CHROME_FRACTION,
    AppMapBuilder,
    ancestors,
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
from visionagent.audit.navigator import NavAction, Navigator, detect_form
from visionagent.audit.transition import (
    TransitionCapture,
    capture_transition,
    frame_diff,
    observe_screen,
    thumbnail,
)
from visionagent.core.device import DeviceDriver
from visionagent.core.diagnostics import (
    CrashEvent,
    DeviceCondition,
    DeviceDiagnostics,
    FrameStats,
    MemorySample,
)
from visionagent.core.models import ActionResult, NavKey, ScrollDirection, UiNode, UiTree

# The goal-less crawl loop. Deterministic exploration, no model call in the
# common path:
#
# - On each screen, tap untried candidates in priority order: navigation
#   chrome (tabs, toolbar/menu icons) first, then labelled content, then
#   unlabelled; one member of a same-shaped group (list rows, grid cells)
#   before its siblings; elements already known to lead somewhere from other
#   screens (a bottom bar repeated on every tab) last or not at all.
# - When nothing visible is left, scroll each scrollable container to reveal
#   more (new candidates join the screen's frontier), stopping at the end of
#   the list (no visible change) or when scrolling stops revealing anything
#   new to tap. A scroll never creates a new screen: if it changes the
#   fingerprint, that fingerprint becomes an alias of the current screen.
# - Then leave: BACK when the nearest screen with work left is an ancestor
#   on the back stack, otherwise relaunch and replay the shortest recorded
#   path (no BACK chains through exhausted screens).
#
# The optional Navigator (an LLM) is only consulted for forms -- sign-in
# forms get the project's credentials -- and dead ends. Every action goes
# through capture_transition, so settling and the animation frame burst come
# from the same screenshots.
#
# All blocking device calls run via asyncio.to_thread so the judge's tasks
# keep running on the event loop while the device is busy; callbacks are
# invoked on the event-loop thread and must be cheap.

logger = logging.getLogger(__name__)

# Roles holding a saved value: on/off, a choice, or a dropdown's selection
# (a settings row with a Spinner opens a picker that changes the setting).
STATEFUL_ROLES = frozenset({"switch", "checkbox", "radio", "select"})

INTERACTIVE_ROLES = frozenset(
    {"button", "image-button", "tab", "chip", "card", "checkbox", "switch", "radio", "select"}
)
REPLAY_SCROLL_ATTEMPTS = 6
MAX_CONSECUTIVE_FAILURES = 5
MEMORY_SAMPLE_EVERY = 15
MEMORY_PRESSURE_EVERY = 10
# Two members of a same-shaped sibling group (list rows, grid cells) leading
# to the same screen template => the rest of the group is the same template
# with different data; skip it.
GROUP_SKIP_AFTER = 2
# An element (by key) tapped from this many different screens, always
# landing on the same screen, is global navigation (a bottom bar, a toolbar
# icon); stop re-tapping it everywhere else.
GLOBAL_SKIP_AFTER = 2
# Forward scrolls in a row that reveal nothing new to tap => stop scrolling
# that container (an endless feed of one template).
STALE_SCROLLS = 3
HORIZONTAL_SCROLL_CAP = 3
# Containers smaller than this fraction of the screen aren't worth scrolling.
MIN_SCROLL_AREA = 0.03
# Tolerate this many wrong sign-in attempts per crawl -- repeated failures
# can lock a real test account.
MAX_LOGIN_ATTEMPTS = 2
# The bottom band where bottom navigation bars live (outside scrollables).
BOTTOM_BAND_FRACTION = 0.12
STATIC_DIFF_THRESHOLD = 0.004

# Content direction -> the driver's swipe direction. DeviceDriver.scroll()
# takes the *finger* direction (ScrollDirection.UP swipes up, which moves
# the content up and reveals what's below), while recorded steps and repro
# text use the content direction a person would say ("scroll down").
GESTURE_FOR = {
    "down": ScrollDirection.UP,
    "up": ScrollDirection.DOWN,
    "right": ScrollDirection.LEFT,
    "left": ScrollDirection.RIGHT,
}

FORM_SITUATION = (
    "This screen has input fields. If it is part of normal use (search, filters, a required "
    "profile step), fill them sensibly and submit; use the credentials only where they "
    "obviously belong. Never create accounts or submit sign-up/registration, payment or "
    "contact forms -- return [] for those, or if there is nothing worth filling."
)
LOGIN_SITUATION = (
    "This is a sign-in screen. Sign in with the test credentials provided: fill the matching "
    "fields and tap the sign-in/continue button. Do not use social or third-party sign-in "
    "(Google, Facebook, Apple, ...) and do not create an account. If the credentials don't "
    "fit this form, return []."
)
READ_ONLY_RULE = (
    " This is a read-only audit: don't add, save, edit or change anything in the app (no adding "
    "items, locations or favourites, no changing settings)."
)
STUCK_SITUATION = (
    "The explorer is stuck on this screen: every visible element has been tried and pressing "
    "Back does nothing. Plan the actions that dismiss this screen or move on to another part "
    "of the app, or return [] if there is no safe way."
)

# Labels that mean "go back" -- the crawler presses BACK itself, so tapping
# them is a wasted action. Exact (normalized) label matches.
BACK_LABELS = frozenset({"back", "navigate up", "go back", "up", "back button", "return"})
# Dismiss-style actions: tapped only once nothing else is left on a screen.
DISMISS_LABELS = [
    "close", "cancel", "dismiss", "not now", "later", "maybe later", "no thanks", "skip",
    "done", "ok", "okay", "got it",
]
# Labels/resource-id words that suggest an element leads somewhere new.
NAV_LABELS = [
    "menu", "more", "settings", "options", "navigate", "navigation", "open navigation drawer",
    "see all", "view all", "show all", "details", "profile", "account",
]
NAV_RID_WORDS = frozenset({"tab", "tabs", "nav", "navigation", "menu", "drawer", "more", "settings", "bottom"})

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
    # Screen ids of sign-in forms the crawl could not get past (navigator
    # off, no credentials, or the attempt failed); the reason says why.
    login_walls: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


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
    nav_rank: int  # 0 navigation chrome, 1 labelled, 2 unlabelled
    dismiss: bool


@dataclass
class _ScrollState:
    forward: int = 0
    backward: int = 0
    forward_done: bool = False
    backward_done: bool = False
    stale: int = 0
    passes: int = 0


@dataclass
class _Container:
    key: str
    node: UiNode
    horizontal: bool
    main: bool


@dataclass
class _Frontier:
    """Exploration state for one screen (by screen id, so scrolled
    variants share it)."""

    tried: set[str] = field(default_factory=set)
    known: dict[str, str] = field(default_factory=dict)  # every candidate key ever seen here -> group
    group_tried: dict[str, int] = field(default_factory=dict)
    group_dests: dict[str, list[str | None]] = field(default_factory=dict)  # dest screen id (None = stayed)
    skip_groups: set[str] = field(default_factory=set)
    scrolls: dict[str, _ScrollState] = field(default_factory=dict)
    exhausted: bool = False
    asked_form: bool = False
    asked_stuck: bool = False


class _BudgetHit(Exception):
    pass


class _NotInApp(Exception):
    """The target app isn't (verifiably) in the foreground and getting back
    to it failed: nothing may be tapped, scrolled or recorded."""


class _Foreground:
    IN = "in"
    OUT = "out"  # another package is in front
    UNKNOWN = "unknown"  # the device didn't say -- treated exactly like OUT


class _Outcome:
    SAME = "same"  # still on the same screen
    CHANGED = "changed"  # moved to another screen (or same screen, new content)
    LEFT = "left"  # BACK left the app; caller decides what to do
    RELAUNCHED = "relaunched"  # crash/external handled by relaunching or returning


_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_DIGITS = re.compile(r"\d+")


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


def _matches_exact(texts: list[str], labels: list[str]) -> bool:
    """Whole-text match after normalisation ("OK" == "ok", but "OK Google"
    isn't)."""
    wanted = {_NON_ALNUM.sub(" ", raw.lower()).strip() for raw in labels}
    return any(_normalize_for_match(t).strip() in wanted for t in texts if t)


def is_back_like(node: UiNode, label: str) -> bool:
    """An in-app "Back"/"Navigate up" control -- equivalent to BACK."""
    if _normalize_for_match(label).strip() in BACK_LABELS:
        return True
    rid_words = _normalize_for_match(short_resource_id(node.resource_id)).split()
    return rid_words in (["up"], ["back"]) or ("back" in rid_words and len(rid_words) <= 3 and not label)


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


def _area(n: UiNode) -> int:
    return max(0, n.bounds.right - n.bounds.left) * max(0, n.bounds.bottom - n.bounds.top)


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
        self._credentials = {k: v for k, v in (credentials or {}).items() if v}
        self._on_screen = on_screen
        self._on_transition = on_transition
        self._on_crash = on_crash
        self._clock = clock
        self._sleep = sleep
        self._pkg = config.package

        self._screen_w = 1080
        self._screen_h = 2400
        self._frontiers: dict[str, _Frontier] = {}  # screen id -> frontier
        self._cur: _Observation | None = None
        self._launch_sid: str | None = None
        self._run_screens: list[str] = []
        self._actions = 0
        self._memory: list[MemorySample] = []
        self._edges: set[tuple[str, str, str]] = set()
        self._real_inputs: dict[str, str] = {}  # element key -> unredacted input text, for replay
        self._diag_disabled: set[str] = set()
        self._needs_observe = False
        self._start = 0.0
        # Back stack of screen ids as we believe the app has it (best effort).
        self._stack: list[str] = []
        # element key -> {(from screen id, to screen id)} for taps that navigated.
        self._global_dests: dict[str, set[tuple[str, str]]] = {}
        # Net forward scrolls of the current screen's main list this visit,
        # and the positions of screens we left by a forward tap (restored on BACK).
        self._pos = 0
        self._saved_pos: dict[str, int] = {}
        self._visit_inputs: list[StepAction] = []  # INPUT steps on the current screen this visit
        self._login_status: dict[str, str] = {}  # screen id -> no-navigator | no-credentials | failed | passed
        self._login_attempts = 0
        self._app_unknown = 0  # foreground checks that couldn't confirm any package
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
        walls, wall_note = self._login_wall_summary()
        notes: list[str] = []
        if self._app_unknown:
            unknown = (
                f"the device didn't report the foreground app {self._app_unknown} time(s); the explorer "
                "treats that as 'not the target app' and doesn't act or record screens there"
            )
            notes.append(unknown)
            if "foreground" not in reason:
                reason = f"{reason}; {unknown}" if reason else unknown
            logger.warning("explorer: %s", unknown)
        if wall_note:
            notes.append(wall_note)
            reason = f"{reason}; {wall_note}" if reason else wall_note
            logger.warning("explorer: %s", wall_note)
        return ExploreResult(
            status=status,
            reason=reason,
            actions=self._actions,
            screens=list(self._run_screens),
            duration_s=self._clock() - self._start,
            memory=list(self._memory),
            login_walls=walls,
            notes=notes,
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
                    if await asyncio.to_thread(self._driver.current_app) != self._pkg:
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
            except _NotInApp as exc:
                consecutive += 1
                self.failures += 1
                self._needs_observe = True
                logger.warning("explorer: %s (%d in a row)", exc, consecutive)
                if consecutive >= 2:
                    return "aborted", (
                        f"{exc}: stopped rather than act on another app's screens "
                        "(the device may not report the foreground app)"
                    )
                try:
                    await self._relaunch(stop=True)
                except _NotInApp:
                    pass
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
        sid = cur.screen.id
        fr = self._frontier(sid)

        if not fr.asked_form:
            form = detect_form(cur.tree)
            if form is not None:
                fr.asked_form = True
                if await self._handle_form(form, cur):
                    return None

        if not fr.exhausted:
            cand = self._next_candidate(fr, cur.tree, sid)
            if cand is not None:
                await self._tap_candidate(fr, cand)
                return None
            if await self._scroll_step(fr, cur):
                return None
            fr.exhausted = True

        pending = self._pending_screens()
        if not pending:
            return "completed", "every discovered screen has been explored"

        if sid == self._launch_sid or not self._back_worth_it(pending):
            # BACK from the launch screen just exits, and BACK through a chain
            # of exhausted screens wastes actions: relaunch and replay instead.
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
                if self._require_cur().screen.id != sid:
                    return None
            await self._go_to_pending()
        return None

    def _back_worth_it(self, pending: list[str]) -> bool:
        """BACK only when a screen with work left is on the back stack and
        reaching it that way is no longer than relaunching + replaying."""
        ancestors_ = self._stack[:-1][::-1]
        pending_set = set(pending)
        for depth, sid in enumerate(ancestors_, 1):
            if sid not in pending_set:
                continue
            best = None
            if self._launch_sid is not None:
                for p in pending:
                    path = shortest_path(self._map.map, self._launch_sid, p, self._condition)
                    if path is not None and (best is None or len(path) < best):
                        best = len(path)
            return best is None or depth <= best + 1
        return False

    # -- forms / sign-in --------------------------------------------------------------

    async def _handle_form(self, form: str, cur: _Observation) -> bool:
        """Returns True when the navigator ran (and so consumed the step)."""
        sid = cur.screen.id
        if form == "login":
            cur.screen.login_form = True
            prior = self._login_status.get(sid)
            if self._navigator is None:
                self._login_status.setdefault(sid, "no-navigator")
                logger.warning("sign-in form on %s and no navigator model: can't sign in", sid)
                return False
            if not self._credentials:
                self._login_status.setdefault(sid, "no-credentials")
                logger.warning("sign-in form on %s but no credentials were provided", sid)
                return False
            if self._login_attempts >= MAX_LOGIN_ATTEMPTS:
                self._login_status.setdefault(sid, "failed")
                return False
            self._login_attempts += 1
            await self._run_navigator(LOGIN_SITUATION)
            now = self._require_cur()
            passed = now.screen.id != sid and detect_form(now.tree) != "login"
            self._login_status[sid] = "passed" if passed or prior == "passed" else "failed"
            if passed:
                logger.info("signed in from %s; continuing inside (%s)", sid, now.screen.id)
            return True
        if self._navigator is None:
            return False
        await self._run_navigator(FORM_SITUATION)
        return True

    def _login_wall_summary(self) -> tuple[list[str], str]:
        if not self._login_status or "passed" in self._login_status.values():
            return [], ""
        walls = list(self._login_status)
        first = walls[0]
        screen = self._map.screen(first)
        title = f' "{screen.title}"' if screen is not None and screen.title else ""
        why = {
            "no-navigator": "no navigator model to fill it (set --navigator-model and give the project "
            "credentials)",
            "no-credentials": "no credentials were provided (add them to the project)",
            "failed": "the sign-in attempt didn't get past it (check the project credentials)",
        }[self._login_status[first]]
        return walls, (
            f"stopped at a sign-in wall on {first}{title}: {why}; the signed-in part of the app "
            "was not explored"
        )

    # -- candidates ---------------------------------------------------------------

    def _candidates(self, tree: UiTree) -> list[_Candidate]:
        parents = parent_map(tree)
        children = children_map(tree, parents)
        by_id = {n.element_id: n for n in tree.nodes}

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
                if c.checkable or c.role in STATEFUL_ROLES or "Spinner" in c.class_name:
                    return True
                queue.extend(children.get(c.element_id, []))
            return False

        def in_scrollable(n: UiNode) -> bool:
            return any(by_id[a].scrollable for a in ancestors(n.element_id, parents) if a in by_id)

        def under_tap_avoided(n: UiNode, avoid: list[str]) -> bool:
            # The tap lands on n's center, which may be inside a descendant
            # that is separately clickable (an unlabelled menu row around a
            # clickable "Withdrawal of consent" text). If anything under the
            # tap point matches the avoid list, don't tap n either.
            cx, cy = n.bounds.center
            queue = list(children.get(n.element_id, []))
            while queue:
                c = queue.pop()
                b = c.bounds
                if b.left <= cx <= b.right and b.top <= cy <= b.bottom and matches_avoid(
                    [c.text, c.content_desc, short_resource_id(c.resource_id)], avoid
                ):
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
            avoid = [*self._config.avoid_labels, *self._config.crawl_avoid_labels]
            if matches_avoid(texts, avoid) or under_tap_avoided(n, avoid):
                continue
            label = node_label(n) or (desc[0] if desc else "")
            if is_back_like(n, label):
                continue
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
        group_sizes: dict[str, int] = {}
        staged: list[tuple[UiNode, str, str, str]] = []
        for n, label in sorted(kept, key=lambda t: (t[0].bounds.top, t[0].bounds.left)):
            key = self._key(n, label)
            if key in seen:
                continue
            seen.add(key)
            w = n.bounds.right - n.bounds.left
            h = n.bounds.bottom - n.bounds.top
            rid = _DIGITS.sub("#", short_resource_id(n.resource_id))
            group = f"{n.role}|{short_class(n.class_name)}|{rid}|{w // 24}x{h // 24}"
            group_sizes[group] = group_sizes.get(group, 0) + 1
            staged.append((n, label, key, group))
        for n, label, key, group in staged:
            out.append(
                _Candidate(
                    key=key,
                    node=n,
                    label=label,
                    group=group,
                    nav_rank=self._nav_rank(n, label, in_scrollable(n), group_sizes[group]),
                    dismiss=_matches_exact([label], DISMISS_LABELS),
                )
            )
        return out

    def _nav_rank(self, n: UiNode, label: str, scrolls: bool, group_size: int) -> int:
        """0 = likely navigation (tabs, menu/overflow, toolbar icons, bottom
        bar), 1 = labelled element, 2 = unlabelled element."""
        if n.role == "tab":
            return 0
        rid_words = set(_normalize_for_match(short_resource_id(n.resource_id)).split())
        if rid_words & NAV_RID_WORDS:
            return 0
        if label and matches_avoid([label], NAV_LABELS):
            return 0
        if not scrolls:
            if n.bounds.bottom <= self._screen_h * CHROME_FRACTION:
                return 0  # toolbar action icons
            if n.bounds.top >= self._screen_h * (1 - BOTTOM_BAND_FRACTION) and group_size >= 3:
                return 0  # bottom navigation bar
        return 1 if label else 2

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

    def _globally_known(self, key: str, sid: str) -> tuple[bool, bool]:
        """(skip, seen_elsewhere) for an element key on screen `sid`."""
        entries = {e for e in self._global_dests.get(key, set()) if e[0] != sid}
        if not entries:
            return False, False
        sources = {f for f, _ in entries}
        dests = {d for _, d in entries}
        return len(sources) >= GLOBAL_SKIP_AFTER and len(dests) == 1, True

    def _rank(self, fr: _Frontier, c: _Candidate, sid: str) -> tuple[int, ...] | None:
        """Sort key for an untried candidate (lower first), or None to skip."""
        skip, elsewhere = self._globally_known(c.key, sid)
        if skip:
            return None
        tried = fr.group_tried.get(c.group, 0)
        dests = fr.group_dests.get(c.group, [])
        diverse = bool(dests) and None not in dests and len(set(dests)) == len(dests)
        sibling_penalty = int(tried > 0 and (c.nav_rank > 0 or not diverse))
        return (
            int(c.dismiss),
            int(c.node.selected),
            int(elsewhere),
            sibling_penalty,
            c.nav_rank,
            c.node.bounds.top,
            c.node.bounds.left,
        )

    def _next_candidate(self, fr: _Frontier, tree: UiTree, sid: str) -> _Candidate | None:
        best: tuple[tuple[int, ...], _Candidate] | None = None
        for c in self._candidates(tree):
            if c.key in fr.tried or c.group in fr.skip_groups:
                continue
            rank = self._rank(fr, c, sid)
            if rank is None:
                fr.tried.add(c.key)
                continue
            if best is None or rank < best[0]:
                best = (rank, c)
        return best[1] if best else None

    def _refresh_known(self, fr: _Frontier, tree: UiTree) -> None:
        for c in self._candidates(tree):
            fr.known.setdefault(c.key, c.group)

    def _hidden_pending(self, fr: _Frontier, tree: UiTree, sid: str) -> set[str]:
        """Untried candidates seen on this screen before but not visible now
        (scrolled out of view)."""
        visible = {c.key for c in self._candidates(tree)}
        out = set()
        for key, group in fr.known.items():
            if key in fr.tried or key in visible or group in fr.skip_groups:
                continue
            if self._globally_known(key, sid)[0]:
                continue
            out.add(key)
        return out

    def _frontier(self, sid: str) -> _Frontier:
        fr = self._frontiers.get(sid)
        if fr is None:
            fr = self._frontiers[sid] = _Frontier()
        return fr

    def _pending_screens(self) -> list[str]:
        out = []
        for s in self._map.map.screens:
            if s.condition != self._condition:
                continue
            fr = self._frontiers.get(s.id)
            if fr is not None and not fr.exhausted:
                out.append(s.id)
        return out

    def _require_cur(self) -> _Observation:
        if self._cur is None:
            raise RuntimeError("no current observation")
        return self._cur

    # -- scrolling --------------------------------------------------------------------

    def _all_containers(self, tree: UiTree) -> list[_Container]:
        """Every scrollable container worth scrolling, largest first; the
        largest vertical one is the screen's main list. Pickers/spinners and
        tiny containers are left alone."""
        screen_area = max(1, self._screen_w * self._screen_h)
        found: list[tuple[UiNode, bool]] = []
        for n in tree.nodes:
            if not n.scrollable or not n.enabled or n.editable:
                continue
            if n.role == "select" or "Spinner" in n.class_name or "Picker" in n.class_name:
                continue
            if _area(n) < screen_area * MIN_SCROLL_AREA:
                continue
            w = n.bounds.right - n.bounds.left
            h = n.bounds.bottom - n.bounds.top
            if (n.content_left or n.content_right) and not (n.content_above or n.content_below):
                horizontal = True
            elif (n.content_above or n.content_below) and not (n.content_left or n.content_right):
                horizontal = False
            else:
                horizontal = w > 2.5 * h
            found.append((n, horizontal))
        found.sort(key=lambda t: _area(t[0]), reverse=True)
        main = next((n for n, horiz in found if not horiz), None)
        return [
            _Container(key=self._container_key(n, horiz), node=n, horizontal=horiz, main=n is main)
            for n, horiz in found
        ]

    def _scroll_containers(self, tree: UiTree) -> list[_Container]:
        """Containers to scroll for exploration: the main list first, then
        any other container that holds candidates (a carousel of chips)."""
        found = self._all_containers(tree)
        if not found:
            return []
        parents = parent_map(tree)
        holders: set[int] = set()
        for c in self._candidates(tree):
            holders.update(ancestors(c.node.element_id, parents))
        out = [c for c in found if c.main or c.node.element_id in holders]
        out.sort(key=lambda c: not c.main)
        return out

    def _container_key(self, n: UiNode, horizontal: bool) -> str:
        base = f"{short_class(n.class_name)}|{short_resource_id(n.resource_id)}|{'h' if horizontal else 'v'}"
        if n.resource_id:
            return base
        # Unlabelled: position-keyed (stable as long as the container itself
        # doesn't move, which is true of a screen's main list).
        return f"{base}|{element_key(n, self._screen_w, self._screen_h)}"

    def _container_sig(self, tree: UiTree, key: str) -> str:
        """Labels + bounds of everything inside the container: unchanged
        after a scroll => the list didn't move (its end)."""
        for c in self._all_containers(tree):
            if c.key != key:
                continue
            parents = parent_map(tree)
            inside = [n for n in tree.nodes if c.node.element_id in ancestors(n.element_id, parents)]
            return "|".join(
                f"{node_label(n)}@{n.bounds.left},{n.bounds.top},{n.bounds.right},{n.bounds.bottom}"
                for n in inside
            )
        return ""

    async def _scroll_step(self, fr: _Frontier, cur: _Observation) -> bool:
        """One scroll towards more content; False when scrolling is done
        on this screen."""
        cap = self._config.max_scrolls_per_screen
        if cap <= 0:
            return False
        containers = self._scroll_containers(cur.tree)
        hidden = self._hidden_pending(fr, cur.tree, cur.screen.id)
        for c in containers:
            st = fr.scrolls.setdefault(c.key, _ScrollState())
            limit = min(cap, HORIZONTAL_SCROLL_CAP) if c.horizontal else cap
            if not st.forward_done and st.forward < limit:
                await self._scroll(fr, cur, c, st, forward=True, hidden=hidden)
                return True
            if hidden and not st.backward_done and st.backward < limit + st.forward:
                await self._scroll(fr, cur, c, st, forward=False, hidden=hidden)
                return True
        if hidden:
            logger.debug("%s: giving up on %d candidates scrolled out of reach", cur.screen.id, len(hidden))
            fr.tried.update(hidden)
        return False

    async def _scroll(
        self,
        fr: _Frontier,
        cur: _Observation,
        c: _Container,
        st: _ScrollState,
        *,
        forward: bool,
        hidden: set[str],
    ) -> None:
        if c.horizontal:
            direction = "right" if forward else "left"
        else:
            direction = "down" if forward else "up"
        before_known = set(fr.known)
        before_sig = self._container_sig(cur.tree, c.key)
        x, y = c.node.bounds.center
        gesture = GESTURE_FOR[direction]

        def static(tree: UiTree) -> bool:
            return self._container_sig(tree, c.key) == before_sig

        await self._do_action(
            StepAction(kind=ActionKind.SCROLL, direction=direction),
            lambda: self._driver.scroll(gesture, x, y),
            static=static,
        )
        now = self._require_cur()
        if now.screen.id != cur.screen.id:
            return  # left the screen (crash, external, ...); the loop carries on from there
        moved = not static(now.tree)
        if forward:
            st.forward += 1
            if not moved:
                st.forward_done = True
                if c.main:
                    cur.screen.scroll_end_reached = True
                return
            cur.screen.scrolls += 1
            if c.main:
                self._pos += 1
            st.stale = 0 if set(fr.known) - before_known else st.stale + 1
            if st.stale >= STALE_SCROLLS:
                st.forward_done = True
            return
        st.backward += 1
        if moved:
            if c.main:
                self._pos = max(0, self._pos - 1)
            return
        st.backward_done = True
        if c.main:
            self._pos = 0
        if st.backward == 1 and st.passes == 0 and hidden:
            # Already at the top (we arrived fresh, e.g. after a relaunch),
            # so what's missing is further down: one more forward pass.
            st.passes += 1
            st.forward_done = st.backward_done = False
            st.forward = st.stale = 0

    # -- actions --------------------------------------------------------------------

    async def _tap_candidate(self, fr: _Frontier, cand: _Candidate) -> None:
        fr.tried.add(cand.key)
        fr.group_tried[cand.group] = fr.group_tried.get(cand.group, 0) + 1
        from_sid = self._require_cur().screen.id
        x, y = cand.node.bounds.center
        step = StepAction(
            kind=ActionKind.TAP, element=element_ref(cand.node, cand.key, cand.label), scroll_before=self._pos
        )
        outcome = await self._do_action(step, lambda: self._driver.tap(x, y))
        now = self._require_cur()
        dests = fr.group_dests.setdefault(cand.group, [])
        if outcome == _Outcome.CHANGED and now.screen.id != from_sid:
            dests.append(now.screen.id)
            self._global_dests.setdefault(cand.key, set()).add((from_sid, now.screen.id))
            if dests.count(now.screen.id) >= GROUP_SKIP_AFTER:
                fr.skip_groups.add(cand.group)
        elif outcome in (_Outcome.SAME, _Outcome.CHANGED):
            dests.append(None)

    async def _foreground(self, tree: UiTree | None = None) -> str:
        """Who owns the screen. current_app() == "" is UNKNOWN, never "in
        the app". When the hierarchy carries package names (UiNode.package,
        if the driver provides it) they're cross-checked: the target must
        own part of the screen."""
        app = await asyncio.to_thread(self._driver.current_app)
        tree_pkgs = {getattr(n, "package", "") or "" for n in tree.nodes} - {""} if tree is not None else set()
        if app and app != self._pkg:
            return _Foreground.OUT
        if tree_pkgs and self._pkg not in tree_pkgs:
            return _Foreground.OUT
        if app == self._pkg or tree_pkgs:
            return _Foreground.IN
        self._app_unknown += 1
        return _Foreground.UNKNOWN

    async def _ensure_in_app(self) -> None:
        """Before any action: make sure the target app is in front. If it
        isn't (or that can't be confirmed), press BACK once -- a navigation
        key, never a tap -- then relaunch; raise _NotInApp if even that
        doesn't verifiably bring it back. Nothing is recorded meanwhile."""
        if await self._foreground() == _Foreground.IN:
            return
        logger.info("target app not verifiably in front before acting; returning to it")
        await asyncio.to_thread(self._driver.press, NavKey.BACK)
        if await self._foreground() == _Foreground.IN:
            await self._observe()
            return
        await self._relaunch(stop=True)

    async def _do_action(
        self,
        step: StepAction,
        act: Callable[[], ActionResult],
        *,
        static: Callable[[UiTree], bool] | None = None,
    ) -> str:
        """Executes one action through capture_transition and handles
        everything that can follow it: crashes, leaving the app, new/known
        screens, transition recording. Updates self._cur. `static(new_tree)`
        says whether the action visibly changed nothing (scrolls: the list
        didn't move)."""
        if self._actions >= self._config.max_actions:
            raise _BudgetHit(f"max_actions ({self._config.max_actions}) reached")
        before = self._require_cur()
        await self._ensure_in_app()
        cur = self._require_cur()
        if cur.screen.id != before.screen.id:
            # We weren't where we thought; the caller's target is gone.
            return _Outcome.RELAUNCHED
        await self._diag_call("reset_frame_stats", self._pkg)
        cap: TransitionCapture = await asyncio.to_thread(
            capture_transition, self._driver, act, sleep=self._sleep, clock=self._clock
        )
        self._actions += 1
        stats = await self._diag_call("frame_stats", self._pkg)
        stats = stats if isinstance(stats, FrameStats) else None
        await self._periodic_diagnostics()

        crashed = await self._check_crashes(cur.screen.id)
        where = await self._foreground(cap.tree)
        if crashed and where != _Foreground.IN:
            logger.info("app died after %s; relaunching", step.kind.value)
            await self._relaunch(stop=False)
            return _Outcome.RELAUNCHED
        if where != _Foreground.IN:
            # Left the app (or can't confirm we're still in it): never
            # register that screen; record the edge as "external" and go back.
            if step.kind == ActionKind.BACK:
                return _Outcome.LEFT
            self._record(cur.screen.id, "external", step, cap, stats)
            await asyncio.to_thread(self._driver.press, NavKey.BACK)
            if await self._foreground() == _Foreground.IN:
                await self._observe()
            else:
                await self._relaunch(stop=True)
            return _Outcome.RELAUNCHED

        tree = self._redact_tree(cap.tree)
        # A scroll never navigates: a changed fingerprint is the same screen
        # at a different position.
        alias_of = cur.screen if step.kind == ActionKind.SCROLL else None
        obs = await self._ingest(cap.settled_image, tree, alias_of=alias_of)
        moved_screen = obs.screen.id != cur.screen.id
        changed = moved_screen or _content_sig(tree) != _content_sig(cur.tree)
        if changed and cap.result.ok:
            if moved_screen and step.kind == ActionKind.TAP and self._visit_inputs and not step.fill:
                step = step.model_copy(update={"fill": list(self._visit_inputs)})
            no_change = (static is not None and static(tree)) or self._visually_same(cur.image, cap.settled_image)
            self._record(cur.screen.id, obs.screen.id, step, cap, stats, no_visible_change=no_change)
        self._cur = obs
        if moved_screen:
            self._arrive(cur.screen.id, obs.screen.id, back=step.kind == ActionKind.BACK)
        if not changed:
            return _Outcome.SAME
        return _Outcome.CHANGED if moved_screen or step.kind != ActionKind.BACK else _Outcome.SAME

    @staticmethod
    def _visually_same(before: bytes, after: bytes) -> bool:
        if not before or not after:
            return False
        return frame_diff(thumbnail(before), thumbnail(after), before, after) <= STATIC_DIFF_THRESHOLD

    def _arrive(self, from_sid: str, to_sid: str, *, back: bool) -> None:
        """Bookkeeping when the current screen changes: back stack, list
        position, per-visit form inputs."""
        self._visit_inputs = []
        if back:
            if self._stack and self._stack[-1] == from_sid:
                self._stack.pop()
            self._pos = self._saved_pos.pop(to_sid, 0)
        else:
            self._saved_pos[from_sid] = self._pos
            self._pos = 0
        if to_sid in self._stack:
            del self._stack[self._stack.index(to_sid) + 1 :]
        elif back:
            self._stack = [to_sid]  # we don't know where BACK took us in the stack
        else:
            self._stack.append(to_sid)

    def _record(
        self,
        from_id: str,
        to_id: str,
        step: StepAction,
        cap: TransitionCapture,
        stats: FrameStats | None,
        *,
        no_visible_change: bool = False,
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
            no_visible_change=no_visible_change,
        )
        if self._on_transition is not None:
            try:
                self._on_transition(t, list(cap.frames))
            except Exception:
                logger.exception("on_transition callback failed")

    def _redact_tree(self, tree: UiTree) -> UiTree:
        """Credential values typed into fields must not reach Screen.tree,
        the judge, or anything persisted -- replace them in text/content-desc."""
        if not self._credentials:
            return tree
        values = list(self._credentials.values())
        if not any(v in n.text or v in n.content_desc for n in tree.nodes for v in values):
            return tree
        nodes = [
            n.model_copy(
                update={"text": redact(n.text, self._credentials), "content_desc": redact(n.content_desc, self._credentials)}
            )
            for n in tree.nodes
        ]
        return UiTree(nodes=nodes)

    async def _observe(self, *, set_launch: bool = False) -> _Observation:
        cap = await asyncio.to_thread(observe_screen, self._driver, sleep=self._sleep, clock=self._clock)
        if await self._foreground(cap.tree) != _Foreground.IN:
            raise _NotInApp(f"{self._pkg} is not verifiably in the foreground")
        prev = self._cur
        obs = await self._ingest(cap.settled_image, self._redact_tree(cap.tree))
        self._cur = obs
        self._needs_observe = False
        if set_launch:
            self._launch_sid = obs.screen.id
            self._stack = [obs.screen.id]
            self._saved_pos.clear()
            self._pos = 0
            self._visit_inputs = []
        elif prev is None or prev.screen.id != obs.screen.id:
            self._visit_inputs = []
            self._pos = 0
            if obs.screen.id in self._stack:
                del self._stack[self._stack.index(obs.screen.id) + 1 :]
            else:
                self._stack.append(obs.screen.id)
        return obs

    async def _ingest(self, image: bytes, tree: UiTree, *, alias_of: Screen | None = None) -> _Observation:
        fp = screen_fingerprint(tree, self._screen_w, self._screen_h)
        screen = self._map.find_screen(fp, self._condition)
        if screen is None and alias_of is not None:
            self._map.add_alias(alias_of.id, fp)
            screen = alias_of
        elif screen is None:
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
        elif alias_of is None or screen.id != alias_of.id:
            self._map.note_visit(screen.id)
        self._refresh_known(self._frontier(screen.id), tree)
        return _Observation(fingerprint=fp, screen=screen, tree=tree, image=image)

    async def _relaunch(self, *, stop: bool) -> None:
        if stop:
            await asyncio.to_thread(self._driver.stop_app, self._pkg)
        await asyncio.to_thread(self._driver.launch_app, self._pkg)
        await self._check_crashes(None)
        await self._observe(set_launch=True)

    async def _go_to_pending(self) -> None:
        """Relaunch, then replay the shortest recorded path to the nearest
        screen that still has untried candidates. A target that can't be
        reached is marked exhausted so the crawl always makes progress."""
        await self._relaunch(stop=True)
        cur = self._require_cur()
        if not self._frontier(cur.screen.id).exhausted:
            return
        routes: list[tuple[int, str, list[StepAction]]] = []
        for target in self._pending_screens():
            if target == cur.screen.id:
                continue
            path = shortest_path(self._map.map, cur.screen.id, target, self._condition)
            if not path:
                logger.info("no replayable path to %s; marking it exhausted", target)
                self._frontier(target).exhausted = True
                continue
            routes.append((len(path), target, path))
        if not routes:
            return
        routes.sort(key=lambda r: r[0])
        _, target, path = routes[0]
        for step in path:
            if not await self._replay_step(step):
                break
        else:
            if self._require_cur().screen.id == target:
                return
        logger.info("replay to %s failed; marking it exhausted", target)
        self._frontier(target).exhausted = True
        # We're somewhere in the app now; let the loop continue from here.

    async def _replay_step(self, step: StepAction) -> bool:
        if step.kind == ActionKind.SCROLL:
            containers = self._all_containers(self._require_cur().tree)
            if not containers:
                return False
            x, y = containers[0].node.bounds.center
            gesture = GESTURE_FOR.get(step.direction, ScrollDirection.UP)
            out = await self._do_action(step, lambda: self._driver.scroll(gesture, x, y))
            return out not in (_Outcome.LEFT, _Outcome.RELAUNCHED)
        if step.kind not in (ActionKind.TAP, ActionKind.INPUT) or step.element is None:
            return True
        start_sid = self._require_cur().screen.id
        for f in step.fill:
            # Re-fill the form (e.g. sign-in fields) before submitting it.
            if f.element is None or f.element.key not in self._real_inputs:
                continue
            found = self._find_field(f) or await self._find_by_key(f.element.key)
            if found is None or self._require_cur().screen.id != start_sid:
                return False
            fx, fy = found.bounds.center
            await self._do_action(f, self._input_act(fx, fy, self._real_inputs[f.element.key]))
            if self._require_cur().screen.id == start_sid:
                self._visit_inputs.append(f)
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

    def _find_field(self, step: StepAction) -> UiNode | None:
        """The text field an INPUT step typed into, on the current screen:
        by key, else by resource id, else the editable nearest its recorded
        position (its key changes once the field holds text)."""
        el = step.element
        if el is None:
            return None
        cur = self._require_cur()
        hit = self._all_keyed_nodes(cur.tree).get(el.key)
        if hit is not None:
            return hit[0]
        fields = [n for n in cur.tree.nodes if n.editable and n.enabled]
        parts = el.key.split("|")
        rid = parts[1] if len(parts) >= 3 else ""
        if rid:
            return next((n for n in fields if short_resource_id(n.resource_id) == rid), None)
        if el.bounds is None or not fields:
            return None
        ex, ey = el.bounds.center
        return min(fields, key=lambda n: abs(n.bounds.center[0] - ex) + abs(n.bounds.center[1] - ey))

    async def _find_by_key(self, key: str) -> UiNode | None:
        """The element with this key on the current screen, scrolling the
        main list down (then back up) to bring it into view."""
        start_sid = self._require_cur().screen.id
        moved_down = 0
        for direction in ("down", "up"):
            attempts = REPLAY_SCROLL_ATTEMPTS if direction == "down" else min(REPLAY_SCROLL_ATTEMPTS, moved_down + 2)
            for i in range(attempts + 1):
                cur = self._require_cur()
                if cur.screen.id != start_sid:
                    return None
                hit = self._all_keyed_nodes(cur.tree).get(key)
                if hit is not None:
                    return hit[0]
                main = next((c for c in self._all_containers(cur.tree) if c.main), None)
                if main is None or i == attempts:
                    break
                x, y = main.node.bounds.center
                before = self._container_sig(cur.tree, main.key)
                gesture = GESTURE_FOR[direction]
                await self._do_action(
                    StepAction(kind=ActionKind.SCROLL, direction=direction),
                    lambda x=x, y=y, g=gesture: self._driver.scroll(g, x, y),
                    static=lambda t, k=main.key, b=before: self._container_sig(t, k) == b,
                )
                now = self._require_cur()
                if now.screen.id != start_sid or self._container_sig(now.tree, main.key) == before:
                    break  # end of the list this way
                if direction == "down":
                    moved_down += 1
            if self._require_cur().screen.id != start_sid:
                return None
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
        if not self._config.allow_state_changes:
            situation += READ_ONLY_RULE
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
        plan_sid = cur.screen.id
        plan_fr = self._frontier(plan_sid)
        for nav in plan:
            if self._require_cur().screen.id != plan_sid:
                break  # the plan's element ids belong to the screen it was made for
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
            direction = nav.direction if nav.direction in GESTURE_FOR else "down"
            if node is not None and node.scrollable:
                x, y = node.bounds.center
            else:
                containers = self._all_containers(self._require_cur().tree)
                if not containers:
                    return None
                x, y = containers[0].node.bounds.center
            gesture = GESTURE_FOR[direction]
            return await self._do_action(
                StepAction(kind=ActionKind.SCROLL, direction=direction),
                lambda: self._driver.scroll(gesture, x, y),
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
                StepAction(kind=ActionKind.TAP, element=ref, scroll_before=self._pos),
                lambda: self._driver.tap(x, y),
            )
        # input: the device gets the real text; the AppMap/trace only the redacted one.
        self._real_inputs[key] = nav.text
        step = StepAction(kind=ActionKind.INPUT, element=ref, text=redact(nav.text, self._credentials))
        before = self._require_cur().screen.id
        outcome = await self._do_action(step, self._input_act(x, y, nav.text))
        if self._require_cur().screen.id == before:
            self._visit_inputs.append(step)
        return outcome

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
