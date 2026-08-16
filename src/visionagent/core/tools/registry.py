from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from visionagent.core.device import DeviceDriver
from visionagent.core.models import ActionResult, Finding, RunOutcome, UiTree
from visionagent.core.projects import PlanStep


@dataclass
class ToolContext:
    """Everything a tool handler needs. `tree` is the compacted hierarchy for the
    *current* turn (element_ids are only stable within one turn). `findings`,
    `finished`, `notes`, and `plan` are owned by the session and shared across
    every turn's context so a handler's mutations (report_finding/finish/
    remember/update_plan) persist across the run."""

    driver: DeviceDriver
    tree: UiTree
    findings: list[Finding]
    finished: list[RunOutcome]
    notes: list[str]
    plan: list[PlanStep]


ToolHandler = Callable[[ToolContext, dict[str, Any]], ActionResult]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON-Schema-shaped dict: {"type": "object", "properties": {...}}
    handler: ToolHandler


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"tool already registered: {tool.name}")
        self._tools[tool.name] = tool

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def declarations(self) -> list[dict[str, Any]]:
        """Plain JSON-schema-shaped tool declarations. The llm layer converts
        these into the SDK's FunctionDeclaration/Schema objects -- kept out of
        this module so the registry has no dependency on the Gemini SDK."""
        return [
            {"name": t.name, "description": t.description, "parameters": t.parameters}
            for t in self._tools.values()
        ]

    def dispatch(self, name: str, args: dict[str, Any], ctx: ToolContext) -> ActionResult:
        tool = self._tools.get(name)
        if tool is None:
            return ActionResult(ok=False, message=f"unknown tool: {name}")
        try:
            return tool.handler(ctx, args)
        except Exception as e:  # noqa: BLE001 -- a bad tool call must not crash the session loop
            return ActionResult(ok=False, message=f"{type(e).__name__}: {e}")


def default_registry() -> ToolRegistry:
    from visionagent.core.tools import apps, control, interaction

    registry = ToolRegistry()
    for tool in [*interaction.TOOLS, *apps.TOOLS, *control.TOOLS]:
        registry.register(tool)
    return registry
