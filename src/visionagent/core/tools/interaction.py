from __future__ import annotations

from typing import Any

from visionagent.core.models import ActionResult, NavKey, ScrollDirection
from visionagent.core.tools.registry import Tool, ToolContext


def _resolve_point(ctx: ToolContext, args: dict[str, Any]) -> tuple[int, int] | None:
    element_id = args.get("element_id")
    if element_id is not None:
        node = ctx.tree.find(int(element_id))
        return node.bounds.center if node is not None else None
    x, y = args.get("x"), args.get("y")
    if x is not None and y is not None:
        return int(x), int(y)
    return None


def tap(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    point = _resolve_point(ctx, args)
    if point is None:
        return ActionResult(ok=False, message="tap requires a valid element_id or x,y")
    return ctx.driver.tap(*point)


def input_text(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    element_id = args.get("element_id")
    if element_id is not None:
        node = ctx.tree.find(int(element_id))
        if node is None:
            return ActionResult(ok=False, message=f"no such element_id: {element_id}")
        tapped = ctx.driver.tap(*node.bounds.center)
        if not tapped.ok:
            return tapped
    return ctx.driver.input_text(args.get("text", ""))


def scroll(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    try:
        direction = ScrollDirection(args["direction"])
    except (KeyError, ValueError):
        return ActionResult(ok=False, message=f"invalid direction: {args.get('direction')!r}")
    point = _resolve_point(ctx, args)
    if point is None:
        info = ctx.driver.info()
        point = (info.screen_width // 2, info.screen_height // 2)
    return ctx.driver.scroll(direction, *point)


_SCROLL_TO_END_MAX_ITERATIONS = 12


def scroll_to_end(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    """Scrolls one direction until two consecutive settled hierarchies match
    (or a safety cap is hit) -- deterministic full coverage of a list/feed
    instead of the model guessing how many `scroll` calls are enough."""
    try:
        direction = ScrollDirection(args["direction"])
    except (KeyError, ValueError):
        return ActionResult(ok=False, message=f"invalid direction: {args.get('direction')!r}")

    point = _resolve_point(ctx, args)
    if point is None:
        info = ctx.driver.info()
        point = (info.screen_width // 2, info.screen_height // 2)

    previous_digest = ctx.tree.digest()
    for scrolls in range(1, _SCROLL_TO_END_MAX_ITERATIONS + 1):
        result = ctx.driver.scroll(direction, *point)
        if not result.ok:
            return ActionResult(ok=False, message=f"scroll failed after {scrolls - 1} step(s): {result.message}")
        digest = ctx.driver.wait_for_settle().digest()
        if digest == previous_digest:
            return ActionResult(ok=True, message=f"scrolled {scrolls} time(s), reached the end ({direction.value})")
        previous_digest = digest
    return ActionResult(
        ok=True,
        message=(
            f"scrolled {_SCROLL_TO_END_MAX_ITERATIONS} time(s) ({direction.value}) and hit the safety cap "
            "without the UI settling -- there may still be more content"
        ),
    )


def press_key(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    try:
        key = NavKey(args["key"])
    except (KeyError, ValueError):
        return ActionResult(ok=False, message=f"invalid key: {args.get('key')!r}")
    return ctx.driver.press(key)


def get_ui_hierarchy(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    return ActionResult(ok=True, message=ctx.tree.render())


TOOLS = [
    Tool(
        name="tap",
        description=(
            "Tap an on-screen element. Prefer element_id from the UI hierarchy; "
            "fall back to raw x,y screen coordinates only for canvas/game surfaces "
            "with no accessible hierarchy."
        ),
        parameters={
            "type": "object",
            "properties": {
                "element_id": {"type": "integer", "description": "element_id from the UI hierarchy"},
                "x": {"type": "integer", "description": "raw x coordinate, fallback only"},
                "y": {"type": "integer", "description": "raw y coordinate, fallback only"},
            },
        },
        handler=tap,
    ),
    Tool(
        name="input_text",
        description="Type text into an editable field. If element_id is given, taps it first to focus it.",
        parameters={
            "type": "object",
            "properties": {
                "element_id": {"type": "integer", "description": "element_id of the field to focus first"},
                "text": {"type": "string"},
            },
            "required": ["text"],
        },
        handler=input_text,
    ),
    Tool(
        name="scroll",
        description="Swipe/scroll in a direction, optionally anchored at an element_id.",
        parameters={
            "type": "object",
            "properties": {
                "direction": {"type": "string", "enum": [d.value for d in ScrollDirection]},
                "element_id": {"type": "integer"},
            },
            "required": ["direction"],
        },
        handler=scroll,
    ),
    Tool(
        name="scroll_to_end",
        description=(
            "Scroll a container repeatedly in one direction until the UI stops changing, instead of "
            "guessing how many individual `scroll` calls are needed. Use this to deterministically "
            "reach the bottom/top/end of a list or feed before deciding you've seen everything on it, "
            "rather than a couple of manual `scroll` calls followed by a guess."
        ),
        parameters={
            "type": "object",
            "properties": {
                "direction": {"type": "string", "enum": [d.value for d in ScrollDirection]},
                "element_id": {"type": "integer", "description": "element_id of the scrollable container to anchor on"},
            },
            "required": ["direction"],
        },
        handler=scroll_to_end,
    ),
    Tool(
        name="press_key",
        description="Press a navigation key.",
        parameters={
            "type": "object",
            "properties": {"key": {"type": "string", "enum": [k.value for k in NavKey]}},
            "required": ["key"],
        },
        handler=press_key,
    ),
    Tool(
        name="get_ui_hierarchy",
        description=(
            "Explicitly re-read the current UI hierarchy as text. Usually unnecessary -- "
            "the hierarchy is attached automatically after every action -- but useful if "
            "you need to re-inspect state without acting."
        ),
        parameters={"type": "object", "properties": {}},
        handler=get_ui_hierarchy,
    ),
]
