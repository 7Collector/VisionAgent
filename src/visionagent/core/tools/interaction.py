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
