from __future__ import annotations

from typing import Any

from visionagent.core.models import ActionResult, Finding, RunOutcome, Severity, Verdict
from visionagent.core.projects import PlanStep
from visionagent.core.tools.registry import Tool, ToolContext


def report_finding(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    finding = Finding(
        severity=Severity(args.get("severity", Severity.MEDIUM.value)),
        summary=args["summary"],
        detail=args.get("detail", ""),
    )
    ctx.findings.append(finding)
    return ActionResult(ok=True, message="finding recorded")


def finish(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    outcome = RunOutcome(verdict=Verdict(args["verdict"]), summary=args["summary"])
    ctx.finished.append(outcome)
    return ActionResult(ok=True, message="run finished")


def update_plan(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    ctx.plan[:] = [PlanStep(**step) for step in args["steps"]]
    return ActionResult(ok=True, message="plan updated")


def remember(ctx: ToolContext, args: dict[str, Any]) -> ActionResult:
    ctx.notes.append(args["note"])
    return ActionResult(ok=True, message="noted")


TOOLS = [
    Tool(
        name="report_finding",
        description=(
            "Record a bug or issue discovered while testing, without ending the run. "
            "Use this for anything wrong you notice, then keep going."
        ),
        parameters={
            "type": "object",
            "properties": {
                "severity": {"type": "string", "enum": [s.value for s in Severity]},
                "summary": {"type": "string"},
                "detail": {"type": "string"},
            },
            "required": ["severity", "summary"],
        },
        handler=report_finding,
    ),
    Tool(
        name="finish",
        description="End the test run with a final verdict and summary. Call this exactly once, when the goal is met, cannot be met, or you are stuck.",
        parameters={
            "type": "object",
            "properties": {
                "verdict": {"type": "string", "enum": [v.value for v in Verdict]},
                "summary": {"type": "string"},
            },
            "required": ["verdict", "summary"],
        },
        handler=finish,
    ),
    Tool(
        name="update_plan",
        description=(
            "Replace the mission's checklist with the given ordered steps. Call this early to "
            "decompose a long-term goal, and again whenever a step's status changes or new work "
            "is discovered. The full list of steps is always required -- this replaces, not "
            "appends. The plan carries over into future sessions on this mission, so keep it "
            "accurate rather than aspirational."
        ),
        parameters={
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "description": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["pending", "active", "done", "blocked"],
                            },
                        },
                        "required": ["description", "status"],
                    },
                }
            },
            "required": ["steps"],
        },
        handler=update_plan,
    ),
    Tool(
        name="remember",
        description=(
            "Record a durable fact worth carrying into a future session on this mission -- "
            "something a fresh session would otherwise waste time rediscovering (a UI quirk, "
            "a dead end already tried, where something is hidden). Not for findings (use "
            "report_finding) or plan state (use update_plan)."
        ),
        parameters={
            "type": "object",
            "properties": {"note": {"type": "string"}},
            "required": ["note"],
        },
        handler=remember,
    ),
]
