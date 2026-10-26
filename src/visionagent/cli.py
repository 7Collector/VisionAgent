from __future__ import annotations

import asyncio
import json
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import typer

from visionagent.config import GeminiSettings, Settings
from visionagent.core.runner import (
    AppLaunchError,
    DeviceDiscoveryError,
    MissingApiKeyError,
    MissingAppError,
    prepare_android_audit,
    prepare_android_run,
)
from visionagent.reporting.html import render_html
from visionagent.reporting.trace import TraceWriter

app = typer.Typer(add_completion=False, no_args_is_help=True)

_VERDICT_COLOR = {
    "pass": typer.colors.GREEN,
    "fail": typer.colors.RED,
    "inconclusive": typer.colors.YELLOW,
}


@app.command()
def run(
    goal: str = typer.Argument(..., help="Natural-language description of what to test."),
    device: str = typer.Option(
        None, "--device", "-d", help="adb device serial. Auto-detected if exactly one is attached."
    ),
    app_package: str = typer.Option(
        None, "--app", "-a", help="Package to launch before testing begins."
    ),
    max_turns: int = typer.Option(None, help="Override the configured max tool calls for this run."),
    model: str = typer.Option(
        None,
        "--model",
        "-m",
        help="Model to drive the agent (e.g. gpt-6-luna, gemini-3.7-flash, gemini-3.1-flash-live-preview).",
    ),
) -> None:
    """Run a UI test against a connected Android device/emulator."""
    settings = Settings()
    gemini_settings = GeminiSettings()

    if app_package:
        typer.echo(f"Launching {app_package}...")
    try:
        prepared = prepare_android_run(
            settings=settings,
            api_key=gemini_settings.gemini_api_key or gemini_settings.openai_api_key,
            device=device,
            app_package=app_package,
            max_turns=max_turns,
            model_override=model,
        )
    except (MissingApiKeyError, DeviceDiscoveryError, AppLaunchError) as e:
        typer.secho(str(e), fg=typer.colors.RED)
        raise typer.Exit(1) from e

    typer.echo(f"Running on {prepared.serial} [{prepared.session.model}]: {goal}")
    started_at = time.time()
    result = asyncio.run(prepared.session.run(goal))
    finished_at = time.time()

    writer = TraceWriter(settings.runs_dir)
    run_dir = writer.write(
        goal=goal,
        model=prepared.session.model,
        device=prepared.driver.info(),
        result=result,
        started_at=started_at,
        finished_at=finished_at,
    )
    report_path = render_html(run_dir)

    typer.echo()
    typer.secho(
        result.outcome.verdict.value.upper(),
        fg=_VERDICT_COLOR[result.outcome.verdict.value],
        bold=True,
    )
    typer.echo(result.outcome.summary)
    if result.aborted_reason:
        typer.secho(f"Aborted: {result.aborted_reason}", fg=typer.colors.YELLOW)
    if result.findings:
        typer.echo(f"\n{len(result.findings)} finding(s):")
        for f in result.findings:
            typer.echo(f"  [{f.severity.value}] {f.summary}")
    typer.echo(f"\nReport: {report_path}")

    if result.outcome.verdict.value == "fail":
        raise typer.Exit(1)


_SEVERITY_COLOR = {
    "critical": typer.colors.BRIGHT_RED,
    "high": typer.colors.RED,
    "medium": typer.colors.YELLOW,
    "low": typer.colors.WHITE,
}


def _fail(message: str) -> typer.Exit:
    typer.secho(message, fg=typer.colors.RED, err=True)
    return typer.Exit(2)


@app.command()
def audit(
    app_package: str = typer.Option(None, "--app", "-a", help="Package to audit (or the project's app)."),
    device: str = typer.Option(
        None, "--device", "-d", help="adb device serial. Auto-detected if exactly one is attached."
    ),
    project_id: str = typer.Option(
        None, "--project", help="Project id: supplies app, design rules, credentials and avoid-labels."
    ),
    rules_path: str = typer.Option(
        None, "--rules", help="JSON file with a list of DesignRule objects, merged over project rules by id."
    ),
    conditions: str = typer.Option(
        "default",
        "--conditions",
        help="Comma-separated device conditions, e.g. default,dark_mode,font_huge,rtl.",
    ),
    judge_model: str = typer.Option(
        None, "--judge-model", help="Vision model for screen/animation review (default: settings; '' = off)."
    ),
    navigator_model: str = typer.Option(
        None, "--navigator-model", help="Model that helps with forms / getting unstuck (default: settings; '' = off)."
    ),
    max_actions: int = typer.Option(None, help="Max actions per condition (default 300, ~1.5s each)."),
    max_screens: int = typer.Option(None, help="Max new screens per condition (default 120)."),
    max_minutes: float = typer.Option(None, help="Max minutes per condition (default 30)."),
    max_scrolls: int = typer.Option(
        None,
        "--max-scrolls",
        help="Max scrolls per list on one screen to reveal off-screen elements (default 10; 0 = don't scroll).",
    ),
    avoid: str = typer.Option(
        None,
        "--avoid",
        help="Comma-separated extra labels/resource-id words nobody may tap (crawler and navigator), "
        "added to the built-in list and the project's, e.g. 'add city,feedback'.",
    ),
    allow_state_changes: bool = typer.Option(
        False,
        "--allow-state-changes",
        help="Let the crawler tap switches, checkboxes and picker options (changes the app's saved "
        "settings). Only on test devices/accounts.",
    ),
    no_probe: bool = typer.Option(
        False,
        "--no-probe",
        help="Don't install/start the on-device probe; use uiautomator dump + screencap (much slower).",
    ),
) -> None:
    """Autonomously explore an app and audit it: design-rule checks, learned
    conventions, optional model review, performance and crashes.

    Writes audits/<id>/audit.json and a self-contained audit.html.

    Exit codes: 0 = no critical findings; 1 = at least one CRITICAL finding
    (use as a CI gate); 2 = setup error (no device/app, bad rules file, ...).
    """
    from visionagent.audit.models import AuditConfig, AuditReport, DesignRule
    from visionagent.audit.orchestrator import merge_rules, run_audit
    from visionagent.core.diagnostics import DeviceCondition, DeviceDiagnostics
    from visionagent.core.projects import Project, ProjectNotFoundError, ProjectStore
    from visionagent.llm.vision import make_vision_model

    settings = Settings()
    keys = GeminiSettings()

    project: Project | None = None
    if project_id:
        try:
            project = ProjectStore(settings.projects_dir).get(project_id)
        except ProjectNotFoundError as e:
            raise _fail(f"No project with id {project_id!r} in {settings.projects_dir}/.") from e

    team_rules: list[DesignRule] = list(project.design_rules) if project else []
    if rules_path is not None:
        try:
            raw = json.loads(Path(rules_path).read_text())
            if not isinstance(raw, list):
                raise TypeError("expected a JSON list of rule objects")
            file_rules = [DesignRule.model_validate(r) for r in raw]
        except (OSError, ValueError, TypeError) as e:  # pydantic ValidationError is a ValueError
            raise _fail(f"Couldn't load rules from {rules_path}: {e}") from e
        team_rules = merge_rules(team_rules, file_rules)

    try:
        condition_list = [DeviceCondition(c.strip()) for c in conditions.split(",") if c.strip()]
    except ValueError as e:
        valid = ", ".join(c.value for c in DeviceCondition)
        raise _fail(f"Unknown condition in {conditions!r}. Valid: {valid}") from e
    if not condition_list:
        condition_list = [DeviceCondition.DEFAULT]

    judge_id = (settings.judge_model if judge_model is None else judge_model).strip()
    navigator_id = (settings.navigator_model if navigator_model is None else navigator_model).strip()
    try:
        judge_vision = (
            make_vision_model(judge_id, gemini_api_key=keys.gemini_api_key, openai_api_key=keys.openai_api_key)
            if judge_id
            else None
        )
        navigator_vision = (
            make_vision_model(navigator_id, gemini_api_key=keys.gemini_api_key, openai_api_key=keys.openai_api_key)
            if navigator_id
            else None
        )
    except ValueError as e:
        raise _fail(str(e)) from e
    if judge_vision is None:
        typer.secho(
            "Model review is off (no judge model): deterministic + learned checks only. "
            "Set VISIONAGENT_JUDGE_MODEL or pass --judge-model to enable it.",
            fg=typer.colors.YELLOW,
        )
    if navigator_vision is None:
        typer.echo("Navigator model is off: the explorer won't get LLM help with forms or sign-in.")

    try:
        prepared = prepare_android_audit(settings, device, app_package, project)
    except (DeviceDiscoveryError, MissingAppError) as e:
        raise _fail(str(e)) from e

    config_fields: dict[str, Any] = {
        "package": prepared.package,
        "conditions": condition_list,
        "judge_model": judge_id or None,
        "navigator_model": navigator_id or None,
        "allow_state_changes": allow_state_changes,
    }
    if max_actions is not None:
        config_fields["max_actions"] = max_actions
    if max_screens is not None:
        config_fields["max_screens"] = max_screens
    if max_minutes is not None:
        config_fields["max_duration_s"] = int(max_minutes * 60)
    if max_scrolls is not None:
        config_fields["max_scrolls_per_screen"] = max(0, max_scrolls)
    config = AuditConfig(**config_fields)
    if project and project.avoid_labels:
        config.avoid_labels = [*config.avoid_labels, *project.avoid_labels]
    if avoid:
        config.avoid_labels = [*config.avoid_labels, *(a.strip() for a in avoid.split(",") if a.strip())]
    credentials = {c.key: c.value for c in project.credentials} if project else None

    audit_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    audit_dir = Path(settings.audits_dir) / audit_id
    diagnostics = prepared.driver if isinstance(prepared.driver, DeviceDiagnostics) else None
    t0 = time.monotonic()

    def on_progress(message: str) -> None:
        elapsed = int(time.monotonic() - t0)
        typer.echo(f"[{elapsed // 60:02d}:{elapsed % 60:02d}] {message}")

    async def _go() -> AuditReport:
        try:
            return await run_audit(
                driver=prepared.driver,
                diagnostics=diagnostics,
                config=config,
                rules=team_rules,
                audit_dir=audit_dir,
                audit_id=audit_id,
                judge_vision=judge_vision,
                navigator_vision=navigator_vision,
                credentials=credentials,  # navigator only -- the judge never sees them
                project_id=project.id if project else None,
                on_progress=on_progress,
            )
        finally:
            for model in (judge_vision, navigator_vision):
                close = getattr(model, "close", None)
                if close is not None:
                    await close()

    typer.echo(
        f"Auditing {prepared.package} on {prepared.serial} "
        f"[conditions: {', '.join(c.value for c in condition_list)}]"
    )
    if not no_probe:
        if prepared.driver.start_probe():
            typer.echo("On-device probe running (fast hierarchy + frame capture).")
        else:
            typer.secho("On-device probe unavailable; falling back to uiautomator + screencap.", fg=typer.colors.YELLOW)
    try:
        report = asyncio.run(_go())
    except KeyboardInterrupt:
        partial = audit_dir / "audit.json"
        if not partial.is_file():
            typer.secho("Interrupted before anything was written.", fg=typer.colors.YELLOW)
            raise typer.Exit(130) from None
        typer.secho("Interrupted -- partial report written.", fg=typer.colors.YELLOW)
        report = AuditReport.model_validate_json(partial.read_text())
    finally:
        prepared.driver.stop_probe()

    counts = {s: 0 for s in ("critical", "high", "medium", "low")}
    for f in report.findings:
        counts[f.severity.value] += 1
    typer.echo()
    typer.secho(f"{len(report.findings)} finding(s)", bold=True)
    typer.echo("  " + "  ".join(f"{sev}: {n}" for sev, n in counts.items()))
    for f in report.findings[:10]:
        where = f" ({f.screen_id})" if f.screen_id else ""
        typer.secho(f"  {f.id} [{f.severity.value}] {f.title}{where}", fg=_SEVERITY_COLOR[f.severity.value])
    if len(report.findings) > 10:
        typer.echo(f"  ... and {len(report.findings) - 10} more")
    for c in report.conditions:
        if c.status in ("skipped", "aborted"):
            typer.secho(f"  condition {c.condition.value}: {c.status} {c.reason}".rstrip(), fg=typer.colors.YELLOW)
    typer.echo(f"\nReport: {audit_dir / 'audit.html'}")

    if counts["critical"]:
        raise typer.Exit(1)


@app.command()
def devices() -> None:
    """List adb devices, the same set `run` auto-detects from."""
    settings = Settings()
    result = subprocess.run(
        [settings.adb_path, "devices", "-l"], capture_output=True, text=True, timeout=10, check=False
    )
    typer.echo(result.stdout.strip())


if __name__ == "__main__":
    app()
