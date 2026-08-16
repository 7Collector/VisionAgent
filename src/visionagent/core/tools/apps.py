from __future__ import annotations

from typing import Any

from visionagent.core.models import ActionResult
from visionagent.core.tools.registry import Tool, ToolContext


def list_packages(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    return ActionResult(ok=True, message="\n".join(ctx.driver.list_packages()))


def launch_app(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    return ctx.driver.launch_app(args["package"])


def stop_app(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    return ctx.driver.stop_app(args["package"])


def restart_app(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    package = args["package"]
    stopped = ctx.driver.stop_app(package)
    if not stopped.ok:
        return stopped
    return ctx.driver.launch_app(package)


TOOLS = [
    Tool(
        name="list_packages",
        description="List installed package names on the device.",
        parameters={"type": "object", "properties": {}},
        handler=list_packages,
    ),
    Tool(
        name="launch_app",
        description="Launch an app by its package name.",
        parameters={
            "type": "object",
            "properties": {"package": {"type": "string"}},
            "required": ["package"],
        },
        handler=launch_app,
    ),
    Tool(
        name="stop_app",
        description="Force-stop an app by its package name.",
        parameters={
            "type": "object",
            "properties": {"package": {"type": "string"}},
            "required": ["package"],
        },
        handler=stop_app,
    ),
    Tool(
        name="restart_app",
        description="Force-stop then relaunch an app by its package name.",
        parameters={
            "type": "object",
            "properties": {"package": {"type": "string"}},
            "required": ["package"],
        },
        handler=restart_app,
    ),
]
