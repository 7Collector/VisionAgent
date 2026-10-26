from __future__ import annotations

import asyncio
import logging
import statistics
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from visionagent.audit.evidence import EvidenceStore
from visionagent.audit.judge import Judge
from visionagent.audit.models import (
    AuditConfig,
    AuditReport,
    ConditionResult,
    DesignRule,
    PerfSummary,
    Screen,
    Transition,
)
from visionagent.core.device import DeviceDriver
from visionagent.core.diagnostics import (
    ConditionUnsupported,
    CrashEvent,
    DeviceCondition,
    DeviceDiagnostics,
)
from visionagent.core.models import UiTree
from visionagent.llm.vision import VisionModel
from visionagent.reporting.audit_report import render_audit_html, write_audit

logger = logging.getLogger(__name__)

# Runs one audit end to end: for each requested DeviceCondition, put the
# device into it, measure a cold start, crawl the app with the Explorer, and
# feed everything it sees into ONE Judge (so dedupe and learned conventions
# span the whole audit), always restoring the device afterwards. Then
# finalize the judge and write audit.json + audit.html.

DEFAULT_DENSITY_DPI = 420
POST_LAUNCH_WAIT_S = 1.5
WORST_TRANSITIONS = 5


# -- seams onto sibling audit modules (monkeypatched in tests) -----------------


def _builtin_rules() -> list[DesignRule]:
    from visionagent.audit.checks import BUILTIN_RULES

    return list(BUILTIN_RULES)


def _make_app_map(package: str) -> Any:
    from visionagent.audit.appmap import AppMapBuilder

    return AppMapBuilder(package)


def _make_navigator(vision: VisionModel) -> Any:
    from visionagent.audit.navigator import LLMNavigator

    return LLMNavigator(vision)


def _make_explorer(**kwargs: Any) -> Any:
    from visionagent.audit.explorer import Explorer

    return Explorer(**kwargs)


# -- helpers ---------------------------------------------------------------------


def merge_rules(base: list[DesignRule], *overlays: list[DesignRule]) -> list[DesignRule]:
    """Later lists override earlier ones by rule id; order is base order,
    then new ids in the order they first appear."""
    merged: dict[str, DesignRule] = {r.id: r for r in base}
    for overlay in overlays:
        for rule in overlay:
            merged[rule.id] = rule
    return list(merged.values())


def _redact(value: Any, secrets: list[tuple[str, str]]) -> Any:
    if isinstance(value, str):
        for key, secret in secrets:
            value = value.replace(secret, f"<{key}>")
        return value
    if isinstance(value, list):
        return [_redact(v, secrets) for v in value]
    if isinstance(value, dict):
        return {k: _redact(v, secrets) for k, v in value.items()}
    return value


def redact_report(report: AuditReport, credentials: dict[str, str] | None) -> AuditReport:
    """Safety net: no credential value may reach audit.json/audit.html, even
    if a repro step or input action echoed one."""
    secrets = sorted(
        ((k, v) for k, v in (credentials or {}).items() if v), key=lambda kv: len(kv[1]), reverse=True
    )
    if not secrets:
        return report
    return AuditReport.model_validate(_redact(report.model_dump(mode="json"), secrets))


def _perf_summary(
    cold_start_ms: int | None, memory: list[Any], transitions: list[Transition]
) -> PerfSummary:
    growth = memory[-1].total_pss_kb - memory[0].total_pss_kb if len(memory) >= 2 else None
    janky = [t for t in transitions if t.frame_stats is not None and t.frame_stats.total_frames > 0]
    janky.sort(key=lambda t: t.frame_stats.jank_ratio if t.frame_stats else 0.0, reverse=True)
    worst = [t.index for t in janky if t.frame_stats and t.frame_stats.jank_ratio > 0][:WORST_TRANSITIONS]
    settles = [t.settle_ms for t in transitions if t.settle_ms > 0]
    return PerfSummary(
        cold_start_ms=cold_start_ms,
        memory=list(memory),
        memory_growth_kb=growth,
        worst_transitions=worst,
        median_settle_ms=int(statistics.median(settles)) if settles else None,
    )


async def run_audit(
    *,
    driver: DeviceDriver,
    diagnostics: DeviceDiagnostics | None,
    config: AuditConfig,
    rules: list[DesignRule],
    audit_dir: Path,
    audit_id: str,
    judge_vision: VisionModel | None = None,
    navigator_vision: VisionModel | None = None,
    credentials: dict[str, str] | None = None,
    project_id: str | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> AuditReport:
    """`rules` are the team/project rules; they're merged over the built-in
    rules (same id => team rule wins). On cancellation (incl. Ctrl-C under
    asyncio.run) the device is restored, a partial report is written, and
    the CancelledError is re-raised."""
    audit_dir = Path(audit_dir)
    audit_dir.mkdir(parents=True, exist_ok=True)
    started_at = time.time()
    notes: list[str] = []

    def progress(message: str) -> None:
        logger.info("audit: %s", message)
        if on_progress is not None:
            on_progress(message)

    def note(message: str) -> None:
        notes.append(message)
        progress(message)

    effective_rules = merge_rules(_builtin_rules(), rules)
    evidence = EvidenceStore(audit_dir)
    package = config.package

    density = DEFAULT_DENSITY_DPI
    if diagnostics is None:
        note(f"No device diagnostics available: performance, crash and condition signals are off; "
             f"assuming {DEFAULT_DENSITY_DPI}dpi.")
    else:
        try:
            density = int(diagnostics.density_dpi())
        except Exception as e:  # noqa: BLE001 -- NotImplementedError included
            note(f"Couldn't read display density ({e or type(e).__name__}); assuming {DEFAULT_DENSITY_DPI}dpi.")

    try:
        device = driver.info().model_dump(mode="json")
    except Exception as e:  # noqa: BLE001
        device = {}
        note(f"Couldn't read device info: {e}")

    app_map = _make_app_map(package)
    navigator = _make_navigator(navigator_vision) if navigator_vision is not None else None
    judge = Judge(
        rules=effective_rules,
        evidence=evidence,
        density_dpi=density,
        app_map=app_map,
        vision=judge_vision,
        concurrency=config.judge_concurrency,
        instructions=config.instructions,
    )
    if judge_vision is None:
        notes.append("Model review was off (no judge model): deterministic and learned checks only.")

    crashes: list[CrashEvent] = []
    results: list[ConditionResult] = []

    def on_screen(screen: Screen, tree: UiTree, image: bytes) -> None:
        judge.submit_screen(screen, tree, image)
        progress(f"[{screen.condition.value}] new screen {screen.id}" + (f": {screen.title}" if screen.title else ""))

    def on_transition(transition: Transition, frames: list[bytes]) -> None:
        judge.submit_transition(transition, frames)

    def on_crash(event: CrashEvent, screen_id: str | None) -> None:
        crashes.append(event)
        judge.submit_crash(event, screen_id)
        progress(f"{event.kind.value.upper()} detected: {event.headline[:120]}")

    # drain_crashes' first call only records a baseline. Take it now, before
    # any cold start, so a crash during launch is reported, not swallowed
    # into the baseline by the explorer's first poll.
    if diagnostics is not None:
        try:
            await asyncio.to_thread(diagnostics.drain_crashes, config.package)
        except NotImplementedError:
            pass
        except Exception as e:  # noqa: BLE001
            logger.warning("crash baseline failed: %s", e)

    interrupted: BaseException | None = None
    try:
        for condition in config.conditions:
            judge.current_condition = condition
            results.append(
                await _run_condition(
                    condition=condition,
                    driver=driver,
                    diagnostics=diagnostics,
                    config=config,
                    app_map=app_map,
                    evidence=evidence,
                    navigator=navigator,
                    credentials=credentials,
                    on_screen=on_screen,
                    on_transition=on_transition,
                    on_crash=on_crash,
                    progress=progress,
                    note=note,
                )
            )
    except (asyncio.CancelledError, KeyboardInterrupt) as e:
        interrupted = e
        notes.append("Audit was interrupted before it finished: this is a partial report.")
        judge.cancel_pending()

    # finalize() also groups findings by root cause, verifies model/animation
    # findings with a second adversarial model call, and ranks by impact.
    progress("Judging: waiting for reviews, learning conventions, grouping and verifying findings...")
    try:
        await judge.finalize(model_passes=interrupted is None)
    except (asyncio.CancelledError, KeyboardInterrupt) as e:
        # A (second) interrupt while judging must still leave a report.
        interrupted = interrupted or e
        notes.append("Audit was interrupted while judging: findings weren't verified or annotated.")
        judge.finalize_fast()

    report = AuditReport(
        audit_id=audit_id,
        project_id=project_id,
        package=package,
        device=device,
        config=config,
        started_at=started_at,
        finished_at=time.time(),
        rules=effective_rules,
        app_map=app_map.map,
        findings=judge.findings,
        learned_rules=judge.learned_rules,
        crashes=crashes,
        conditions=results,
        notes=[*notes, *judge.notes],
    )
    report = redact_report(report, credentials)
    write_audit(report, audit_dir)
    try:
        render_audit_html(audit_dir)
    except Exception as e:
        logger.exception("rendering audit.html failed")
        report.notes.append(f"audit.html couldn't be rendered: {e}")
        write_audit(report, audit_dir)

    if interrupted is not None:
        raise interrupted
    return report


async def _run_condition(
    *,
    condition: DeviceCondition,
    driver: DeviceDriver,
    diagnostics: DeviceDiagnostics | None,
    config: AuditConfig,
    app_map: Any,
    evidence: EvidenceStore,
    navigator: Any,
    credentials: dict[str, str] | None,
    on_screen: Callable[[Screen, UiTree, bytes], None],
    on_transition: Callable[[Transition, list[bytes]], None],
    on_crash: Callable[[CrashEvent, str | None], None],
    progress: Callable[[str], None],
    note: Callable[[str], None],
) -> ConditionResult:
    package = config.package
    progress(f"[{condition.value}] starting")
    try:
        # DEFAULT means "the device as it is" -- nothing to apply.
        if condition != DeviceCondition.DEFAULT:
            if diagnostics is None:
                return ConditionResult(
                    condition=condition, status="skipped", reason="no device diagnostics to apply it"
                )
            try:
                await asyncio.to_thread(diagnostics.apply_condition, condition, package)
            except (ConditionUnsupported, NotImplementedError) as e:
                reason = str(e) or "not supported on this device"
                note(f"[{condition.value}] skipped: {reason}")
                return ConditionResult(condition=condition, status="skipped", reason=reason)

        cold_start_ms: int | None = None
        launched = False
        if diagnostics is not None:
            try:
                cold_start_ms = await asyncio.to_thread(diagnostics.cold_start_ms, package)
                launched = True
            except NotImplementedError:
                pass
            except Exception as e:  # noqa: BLE001
                note(f"[{condition.value}] cold-start measurement failed: {e}")
        if not launched:
            await asyncio.to_thread(driver.stop_app, package)
            result = await asyncio.to_thread(driver.launch_app, package)
            if not result.ok:
                reason = f"couldn't launch {package}: {result.message}"
                note(f"[{condition.value}] aborted: {reason}")
                return ConditionResult(condition=condition, status="aborted", reason=reason)
        if cold_start_ms is not None:
            progress(f"[{condition.value}] cold start {cold_start_ms}ms")
        await asyncio.sleep(POST_LAUNCH_WAIT_S)

        explorer = _make_explorer(
            driver=driver,
            diagnostics=diagnostics,
            config=config,
            condition=condition,
            app_map=app_map,
            evidence=evidence,
            navigator=navigator,
            credentials=credentials,
            on_screen=on_screen,
            on_transition=on_transition,
            on_crash=on_crash,
        )
        try:
            explored = await explorer.run()
        except Exception as e:
            logger.exception("explorer failed under %s", condition.value)
            note(f"[{condition.value}] exploration failed: {e}")
            return ConditionResult(
                condition=condition,
                status="aborted",
                reason=f"exploration failed: {e}",
                perf=PerfSummary(cold_start_ms=cold_start_ms),
            )

        transitions = [t for t in app_map.map.transitions if t.condition == condition]
        perf = _perf_summary(cold_start_ms, list(explored.memory), transitions)
        progress(
            f"[{condition.value}] {explored.status}: {len(explored.screens)} screens, "
            f"{explored.actions} actions in {explored.duration_s:.0f}s"
            + (f" ({explored.reason})" if explored.reason else "")
        )
        return ConditionResult(
            condition=condition,
            status=explored.status,
            reason=explored.reason,
            screens=len(explored.screens),
            actions=explored.actions,
            duration_s=explored.duration_s,
            perf=perf,
        )
    finally:
        if diagnostics is not None:
            try:
                diagnostics.restore_conditions(package)
            except Exception:
                logger.exception("restore_conditions raised")
