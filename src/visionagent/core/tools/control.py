from __future__ import annotations

from typing import Any

from visionagent.core.models import ActionResult, Finding, RunOutcome, Severity, Verdict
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
]
