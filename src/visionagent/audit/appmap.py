from __future__ import annotations

import hashlib
import re
import time
from collections import deque

from visionagent.audit.models import (
    ActionKind,
    AppMap,
    ElementRef,
    Screen,
    StepAction,
    Transition,
)
from visionagent.core.diagnostics import DeviceCondition, FrameStats
from visionagent.core.models import UiNode, UiTree

# Identity for screens and elements across visits.
#
# element_id is only stable within one observation, so everything that has to
# survive a revisit (frontier tracking, replay after relaunch, finding
# de-dup) keys elements by element_key() and screens by
# screen_fingerprint(). Both deliberately ignore dynamic data: digits are
# collapsed, list items are collapsed to their distinct templates, and only
# "chrome" text (toolbar titles, the selected tab) contributes to a screen's
# identity -- so "same template, different data" is one screen.

# Fraction of screen height treated as the status bar (ignored) and as the
# "chrome" band whose text names the screen (toolbar/app bar titles).
STATUS_BAR_FRACTION = 0.04
CHROME_FRACTION = 0.15
# Unlabelled elements are keyed by their center on a 12x12 grid.
POSITION_GRID = 12
LABEL_MAX_CHARS = 40

_DIGITS = re.compile(r"\d+")
_SPACES = re.compile(r"\s+")


def normalize_label(text: str) -> str:
    """Lowercased, digit runs collapsed to '#', whitespace collapsed, trimmed
    to 40 chars -- so "3 new messages" and "12 new messages" match."""
    out = _DIGITS.sub("#", text.lower())
    out = _SPACES.sub(" ", out).strip()
    return out[:LABEL_MAX_CHARS]


def short_class(class_name: str) -> str:
    return class_name.rsplit(".", 1)[-1]


def short_resource_id(resource_id: str) -> str:
    # "com.example:id/save_button" -> "save_button"; the package prefix only
    # adds noise (and differs between build flavours).
    return resource_id.rsplit("/", 1)[-1]


def node_label(node: UiNode) -> str:
    return node.text or node.content_desc


def element_key(node: UiNode, screen_w: int, screen_h: int) -> str:
    """Stable-across-revisits identity for an element: role + resource-id +
    normalized label, or role + quantized center when it has neither."""
    role = node.role or "view"
    rid = short_resource_id(node.resource_id)
    label = normalize_label(node_label(node))
    if label or rid:
        return f"{role}|{rid}|{label}"
    cx, cy = node.bounds.center
    gx = min(POSITION_GRID - 1, max(0, cx * POSITION_GRID // max(1, screen_w)))
    gy = min(POSITION_GRID - 1, max(0, cy * POSITION_GRID // max(1, screen_h)))
    return f"{role}|@{gx},{gy}"


# -- tree structure helpers -----------------------------------------------------


def parent_map(tree: UiTree) -> dict[int, int | None]:
    """element_id -> parent element_id. Uses UiNode.parent_id when present,
    otherwise infers nesting from depth + document order (trees built by hand
    or by older drivers may not carry parent_id)."""
    ids = {n.element_id for n in tree.nodes}
    parents: dict[int, int | None] = {}
    stack: list[UiNode] = []
    for n in tree.nodes:
        while stack and stack[-1].depth >= n.depth:
            stack.pop()
        if n.parent_id is not None and n.parent_id in ids:
            parents[n.element_id] = n.parent_id
        elif n.parent_id is None and n.depth > 0 and stack:
            parents[n.element_id] = stack[-1].element_id
        else:
            parents[n.element_id] = None
        stack.append(n)
    return parents


def children_map(tree: UiTree, parents: dict[int, int | None] | None = None) -> dict[int | None, list[UiNode]]:
    parents = parents if parents is not None else parent_map(tree)
    children: dict[int | None, list[UiNode]] = {}
    for n in tree.nodes:
        children.setdefault(parents.get(n.element_id), []).append(n)
    return children


def ancestors(element_id: int, parents: dict[int, int | None]) -> list[int]:
    out: list[int] = []
    cur = parents.get(element_id)
    while cur is not None and cur not in out:
        out.append(cur)
        cur = parents.get(cur)
    return out


def _collapse_runs(items: list[str]) -> list[str]:
    out: list[str] = []
    for item in items:
        if not out or out[-1] != item:
            out.append(item)
    return out


def _in_status_bar(node: UiNode, screen_h: int) -> bool:
    return node.bounds.bottom <= screen_h * STATUS_BAR_FRACTION


def _chrome_texts(tree: UiTree, screen_h: int) -> list[str]:
    """Text that names the screen: non-editable text in the top band (outside
    any scrollable container, so content scrolled under the app bar doesn't
    count), plus selected tabs' labels."""
    parents = parent_map(tree)
    by_id = {n.element_id: n for n in tree.nodes}
    children = children_map(tree, parents)

    def in_scrollable(n: UiNode) -> bool:
        return any(by_id[a].scrollable for a in ancestors(n.element_id, parents) if a in by_id)

    out: list[str] = []
    for n in tree.nodes:
        if n.editable or not n.text or _in_status_bar(n, screen_h):
            continue
        if n.bounds.top < screen_h * CHROME_FRACTION and not in_scrollable(n):
            out.append(normalize_label(n.text))
    for n in tree.nodes:
        if not n.selected:
            continue
        label = node_label(n) or next(
            (node_label(c) for c in children.get(n.element_id, []) if node_label(c)), ""
        )
        if label:
            out.append("sel:" + normalize_label(label))
    return out


def screen_fingerprint(tree: UiTree, screen_w: int, screen_h: int) -> str:
    """Layout signature: same template with different data => same value.

    Structure is a recursive (role, class, resource-id) signature with depth
    encoded by nesting. Runs of identical sibling subtrees are collapsed to
    one; a scrollable container contributes only the sorted set of its
    direct children's shallow signatures, so the number, data and visible
    variants of list items don't matter. Chrome text (see _chrome_texts) is
    appended because Compose/Flutter trees often carry no resource-ids, and
    structure alone would merge distinct screens.
    """
    parents = parent_map(tree)
    children = children_map(tree, parents)

    def shallow(n: UiNode) -> str:
        return f"{n.role}:{short_class(n.class_name)}:{short_resource_id(n.resource_id)}"

    def sig(n: UiNode, guard: int = 0) -> str:
        kids = children.get(n.element_id, [])
        if guard > 64 or not kids:
            return shallow(n)
        if n.scrollable:
            parts = sorted({shallow(k) for k in kids})
        else:
            parts = _collapse_runs([sig(k, guard + 1) for k in kids])
        return f"{shallow(n)}({','.join(parts)})"

    roots = [n for n in tree.nodes if parents.get(n.element_id) is None and not _in_status_bar(n, screen_h)]
    structure = ",".join(_collapse_runs([sig(r) for r in roots]))
    chrome = "|".join(_chrome_texts(tree, screen_h))
    return hashlib.sha1(f"{structure}||{chrome}".encode()).hexdigest()[:16]


def screen_title(tree: UiTree, screen_h: int) -> str:
    """Best-effort human label: the tallest (largest-font) text in the chrome
    band, else the selected tab's label, else the first text on screen."""
    parents = parent_map(tree)
    by_id = {n.element_id: n for n in tree.nodes}

    def in_scrollable(n: UiNode) -> bool:
        return any(by_id[a].scrollable for a in ancestors(n.element_id, parents) if a in by_id)

    band = [
        n
        for n in tree.nodes
        if n.text
        and not n.editable
        and not _in_status_bar(n, screen_h)
        and n.bounds.top < screen_h * CHROME_FRACTION
        and not in_scrollable(n)
    ]
    if band:
        # Non-clickable text (a title) beats a clickable action label.
        best = max(band, key=lambda n: (not n.clickable, n.bounds.bottom - n.bounds.top, -n.bounds.top))
        return best.text.strip()[:60]
    for n in tree.nodes:
        if n.selected and node_label(n):
            return node_label(n).strip()[:60]
    for n in tree.nodes:
        if n.text and not n.editable and not _in_status_bar(n, screen_h):
            return n.text.strip()[:60]
    return ""


# -- the map --------------------------------------------------------------------


def _edge_usable(t: Transition) -> bool:
    return t.to_screen != "external" and t.action.kind not in (ActionKind.BACK, ActionKind.LAUNCH)


def shortest_path(
    app_map: AppMap, from_screen: str, to_screen: str, condition: DeviceCondition
) -> list[StepAction] | None:
    """Fewest-actions path between two screens under one condition, over
    forward transitions only (BACK/LAUNCH edges and "external" excluded --
    BACK depends on the stack, so it isn't replayable). [] when from == to,
    None when unreachable."""
    if from_screen == to_screen:
        return []
    edges: dict[str, list[Transition]] = {}
    for t in app_map.transitions:
        if t.condition == condition and _edge_usable(t) and t.from_screen != t.to_screen:
            edges.setdefault(t.from_screen, []).append(t)
    prev: dict[str, Transition] = {}
    seen = {from_screen}
    queue = deque([from_screen])
    while queue:
        cur = queue.popleft()
        for t in edges.get(cur, []):
            if t.to_screen in seen:
                continue
            seen.add(t.to_screen)
            prev[t.to_screen] = t
            if t.to_screen == to_screen:
                path: list[StepAction] = []
                node = to_screen
                while node != from_screen:
                    edge = prev[node]
                    path.append(edge.action)
                    node = edge.from_screen
                return list(reversed(path))
            queue.append(t.to_screen)
    return None


def describe_step(step: StepAction, package: str = "") -> str:
    el = step.element
    label = el.label.strip() if el else ""
    role = el.role if el else ""
    if step.kind == ActionKind.TAP:
        if label:
            return f'Tap "{label}" ({role})' if role else f'Tap "{label}"'
        if el and el.bounds is not None:
            x, y = el.bounds.center
            return f"Tap {role or 'element'} at ({x}, {y})"
        return f"Tap {role or 'element'}"
    if step.kind == ActionKind.SCROLL:
        return f"Scroll {step.direction or 'down'}"
    if step.kind == ActionKind.INPUT:
        return f'Type into "{label}"' if label else "Type into text field"
    if step.kind == ActionKind.BACK:
        return "Press Back"
    return f"Launch {package}".strip()


class AppMapBuilder:
    """Accumulates the AppMap for one audit (across conditions). Screen ids
    are global ("s001", ...) in discovery order; each condition has its own
    root -- the first screen added under it."""

    def __init__(self, package: str) -> None:
        self.package = package
        self.map = AppMap(package=package)
        self.roots: dict[DeviceCondition, str] = {}
        self._by_id: dict[str, Screen] = {}

    def screen(self, screen_id: str) -> Screen | None:
        return self._by_id.get(screen_id)

    def find_screen(self, fingerprint: str, condition: DeviceCondition) -> Screen | None:
        for s in self.map.screens:
            if s.fingerprint == fingerprint and s.condition == condition:
                return s
        return None

    def add_screen(
        self,
        *,
        fingerprint: str,
        title: str,
        activity: str,
        screenshot: str,
        width: int,
        height: int,
        condition: DeviceCondition,
        tree: UiTree,
    ) -> Screen:
        screen = Screen(
            id=f"s{len(self.map.screens) + 1:03d}",
            fingerprint=fingerprint,
            title=title,
            activity=activity,
            screenshot=screenshot,
            width=width,
            height=height,
            visits=1,
            first_seen_at=time.time(),
            condition=condition,
            tree=tree.model_dump(),
        )
        self.map.screens.append(screen)
        self._by_id[screen.id] = screen
        if condition not in self.roots:
            self.roots[condition] = screen.id
            if not self.map.root_screen:
                self.map.root_screen = screen.id
        return screen

    def note_visit(self, screen_id: str) -> None:
        screen = self._by_id.get(screen_id)
        if screen is not None:
            screen.visits += 1

    def add_transition(
        self,
        *,
        from_screen: str,
        to_screen: str,
        action: StepAction,
        frames: list[str],
        frame_times_ms: list[int],
        settle_ms: int,
        frame_stats: FrameStats | None,
        condition: DeviceCondition,
    ) -> Transition:
        t = Transition(
            index=len(self.map.transitions),
            from_screen=from_screen,
            to_screen=to_screen,
            action=action,
            frames=list(frames),
            frame_times_ms=list(frame_times_ms),
            settle_ms=settle_ms,
            frame_stats=frame_stats,
            condition=condition,
        )
        self.map.transitions.append(t)
        return t

    def path_to(self, screen_id: str) -> list[StepAction]:
        """Shortest action path from this screen's condition root; [] for the
        root itself or an unreachable screen."""
        screen = self._by_id.get(screen_id)
        if screen is None:
            return []
        root = self.roots.get(screen.condition)
        if root is None:
            return []
        return shortest_path(self.map, root, screen_id, screen.condition) or []

    def repro_steps(self, screen_id: str, extra: StepAction | None = None) -> list[str]:
        steps = [f"Launch {self.package}"]
        steps.extend(describe_step(s, self.package) for s in self.path_to(screen_id))
        if extra is not None:
            steps.append(describe_step(extra, self.package))
        return steps


def element_ref(node: UiNode, key: str, label: str | None = None) -> ElementRef:
    return ElementRef(
        key=key,
        label=(label if label is not None else node_label(node))[:80],
        role=node.role,
        bounds=node.bounds,
    )
