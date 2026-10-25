from __future__ import annotations

import asyncio
import subprocess
import time

import typer

from visionagent.config import GeminiSettings, Settings
from visionagent.core.runner import (
    AppLaunchError,
    DeviceDiscoveryError,
    MissingApiKeyError,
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
        help="Model to drive the agent (e.g. gemini-3.7-flash, gemini-3.1-flash-live-preview, gpt-5.6-luna).",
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
