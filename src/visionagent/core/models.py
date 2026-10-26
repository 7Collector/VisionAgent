from __future__ import annotations

from enum import Enum

from pydantic import BaseModel


class NavKey(str, Enum):
    """Whitelisted navigation keys. Never expose raw Android keycodes to callers."""

    BACK = "BACK"
    HOME = "HOME"
    ENTER = "ENTER"
    TAB = "TAB"
    DELETE = "DELETE"
    APP_SWITCH = "APP_SWITCH"


class ScrollDirection(str, Enum):
    UP = "up"
    DOWN = "down"
    LEFT = "left"
    RIGHT = "right"


class Rect(BaseModel):
    left: int
    top: int
    right: int
    bottom: int

    @property
    def center(self) -> tuple[int, int]:
        return ((self.left + self.right) // 2, (self.top + self.bottom) // 2)


class UiNode(BaseModel):
    """A single interactive-or-labelled node, compacted from the platform's raw
    accessibility/view hierarchy. `element_id` is stable only within one turn."""

    element_id: int
    class_name: str
    text: str = ""
    content_desc: str = ""
    resource_id: str = ""
    bounds: Rect
    clickable: bool = False
    scrollable: bool = False
    checkable: bool = False
    checked: bool = False
    editable: bool = False
    enabled: bool = True
    depth: int = 0
    # A friendly widget category (button/text-field/list/...), inferred from
    # class name and flags -- a second signal for interactivity when
    # `clickable` is unset, which is common on Compose/Flutter/canvas surfaces.
    role: str = "view"
    # The nearest surviving ancestor's element_id (stable only within this
    # turn, like element_id itself) -- lets a caller fall back to tapping a
    # parent's bounds when the accessible node and the real touch target
    # don't line up. None for a top-level surviving node.
    parent_id: int | None = None
    # Owning app (Android package / iOS bundle id) when the platform reports
    # it; "" if unknown. The audit explorer uses it to refuse acting on
    # screens that belong to another app.
    package: str = ""
    long_clickable: bool = False
    focusable: bool = False
    selected: bool = False
    # Only meaningful when scrollable: whether any descendant's raw bounds
    # extend past this node's own bounds on that edge, the signature of a
    # partially-scrolled list/pager clipped mid-item. A coarse, honestly-cheap
    # proxy for "there's more content this way" -- not a true scroll offset,
    # which uiautomator doesn't expose. core/session.py overlays it with
    # facts observed from actually scrolling.
    content_above: bool = False
    content_below: bool = False
    content_left: bool = False
    content_right: bool = False


class UiTree(BaseModel):
    nodes: list[UiNode]

    def find(self, element_id: int) -> UiNode | None:
        return next((n for n in self.nodes if n.element_id == element_id), None)

    def digest(self) -> str:
        """Cheap fingerprint used for settle-polling and no-progress detection."""
        import hashlib

        payload = "|".join(
            f"{n.class_name}:{n.text}:{n.resource_id}:{n.bounds.left},{n.bounds.top},{n.bounds.right},{n.bounds.bottom}"
            for n in self.nodes
        )
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    def render(self) -> str:
        """Compact, indented text form for the model prompt -- not raw XML."""
        lines = []
        for n in self.nodes:
            flags = "".join(
                f
                for f, on in (
                    ("C", n.clickable),
                    ("S", n.scrollable),
                    ("K", n.checkable),
                    ("E", n.editable),
                    ("L", n.long_clickable),
                )
                if on
            )
            label = n.text or n.content_desc
            parts = [f"[{n.element_id}]", n.class_name.rsplit(".", 1)[-1]]
            if flags:
                parts.append(f"({flags})")
            parts.append(f"role={n.role}")
            if label:
                parts.append(f'"{label}"')
            if n.resource_id:
                parts.append(f"id={n.resource_id}")
            if n.scrollable:
                edges = [
                    tag
                    for tag, on in (
                        ("more-above", n.content_above),
                        ("more-below", n.content_below),
                        ("more-left", n.content_left),
                        ("more-right", n.content_right),
                    )
                    if on
                ]
                if edges:
                    parts.append("scroll=" + "+".join(edges))
            if n.selected:
                parts.append("selected")
            lines.append("  " * n.depth + " ".join(parts))
        return "\n".join(lines)


class DeviceInfo(BaseModel):
    serial: str
    platform: str
    model: str = ""
    os_version: str = ""
    screen_width: int
    screen_height: int


class ActionResult(BaseModel):
    ok: bool
    message: str = ""


class Severity(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Finding(BaseModel):
    severity: Severity
    summary: str
    detail: str = ""


class Verdict(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    INCONCLUSIVE = "inconclusive"


class RunOutcome(BaseModel):
    verdict: Verdict
    summary: str


class TraceEntry(BaseModel):
    """One dispatched tool call. Frame bytes are kept out of this model (and so
    out of JSON) -- AgentSession tracks them in a parallel list; TraceWriter
    persists each to disk and records the relative path instead."""

    index: int
    tool_name: str
    args: dict[str, object]
    result_ok: bool
    result_message: str
    ui_hierarchy_digest: str
    timestamp: float
    # Groups tool calls with the model commentary that preceded them for the
    # turn-grouped feed/report (core/session.py's _step): a new step opens
    # each time text resumes after at least one tool call.
    step: int = 0
    # This step's accumulated model commentary, snapshotted onto every trace
    # entry in the step (all identical within one step) -- otherwise
    # commentary only ever reaches the live event stream, never
    # run.json/report.html.
    preceding_text: str = ""
    # Ground truth from the post-action verification in core/session.py's
    # _on_tool_call (1.4): whether this action's hierarchy digest was
    # unchanged, and (for a no-change tap) a parent-bounds hint.
    no_visible_change: bool = False
    hint: str = ""
