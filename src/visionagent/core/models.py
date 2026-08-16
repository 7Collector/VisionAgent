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
                )
                if on
            )
            label = n.text or n.content_desc
            parts = [f"[{n.element_id}]", n.class_name.rsplit(".", 1)[-1]]
            if flags:
                parts.append(f"({flags})")
            if label:
                parts.append(f'"{label}"')
            if n.resource_id:
                parts.append(f"id={n.resource_id}")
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
