from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from visionagent.audit.models import AuditConfig, AuditReport, DesignRule
from visionagent.audit.orchestrator import merge_rules, run_audit
from visionagent.config import GeminiSettings, Settings
from visionagent.core.diagnostics import DeviceCondition, DeviceDiagnostics
from visionagent.core.events import RunEvent, RunEventType
from visionagent.core.projects import Project, ProjectStore
from visionagent.core.runner import PreparedAudit, prepare_android_audit
from visionagent.llm.vision import VisionModel, make_vision_model
from visionagent.web.events import RunEventBus

# The web counterpart of `visionagent audit`: same prepare_android_audit ->
# start_probe -> run_audit -> stop_probe sequence as cli.py, run as a
# background task with progress fanned out over a RunEventBus. Like
# RunManager, only the in-flight audit lives in memory; finished audits are
# read back from audits_dir (audit.json), whichever entrypoint wrote them.

logger = logging.getLogger(__name__)

PrepareAuditFn = Callable[..., PreparedAudit]
MakeVisionFn = Callable[..., VisionModel]


class AuditNotFoundError(RuntimeError):
    pass


class AuditBusyError(RuntimeError):
    pass


@dataclass
class AuditRequest:
    app: str | None = None
    device: str | None = None
    project_id: str | None = None
    conditions: list[DeviceCondition] = field(default_factory=lambda: [DeviceCondition.DEFAULT])
    judge_model: str | None = None  # None = settings default; "" = off
    navigator_model: str | None = None
    max_actions: int | None = None
    max_screens: int | None = None
    max_minutes: float | None = None
    allow_state_changes: bool = False
    use_probe: bool = True


@dataclass
class AuditHandle:
    audit_id: str
    package: str
    serial: str
    bus: RunEventBus
    project_id: str | None
    conditions: list[DeviceCondition]
    started_at: float = field(default_factory=time.time)
    task: asyncio.Task[None] | None = None
    last_message: str = ""


def _summary_from_report(report: dict[str, Any]) -> dict[str, Any]:
    counts = {s: 0 for s in ("critical", "high", "medium", "low")}
    for f in report.get("findings", []):
        sev = f.get("severity")
        if sev in counts:
            counts[sev] += 1
    app_map = report.get("app_map", {})
    statuses = [c.get("status") for c in report.get("conditions", [])]
    return {
        "audit_id": report.get("audit_id"),
        "project_id": report.get("project_id"),
        "package": report.get("package"),
        "status": "aborted" if "aborted" in statuses else "finished",
        "started_at": report.get("started_at"),
        "finished_at": report.get("finished_at"),
        "conditions": [c.get("condition") for c in report.get("conditions", [])],
        "screens": len(app_map.get("screens", [])),
        "transitions": len(app_map.get("transitions", [])),
        "findings": len(report.get("findings", [])),
        "severity_counts": counts,
        "crashes": len(report.get("crashes", [])),
    }


def list_audit_summaries(settings: Settings) -> list[dict[str, Any]]:
    root = Path(settings.audits_dir)
    if not root.is_dir():
        return []
    out = []
    for path in root.glob("*/audit.json"):
        try:
            out.append(_summary_from_report(json.loads(path.read_text())))
        except (OSError, ValueError):
            logger.warning("skipping unreadable %s", path)
    out.sort(key=lambda s: s.get("started_at") or 0, reverse=True)
    return out


def read_audit(settings: Settings, audit_id: str) -> dict[str, Any]:
    if not _valid_id(audit_id):
        raise AuditNotFoundError(audit_id)
    path = Path(settings.audits_dir) / audit_id / "audit.json"
    if not path.is_file():
        raise AuditNotFoundError(audit_id)
    return json.loads(path.read_text())


def _valid_id(audit_id: str) -> bool:
    return bool(audit_id) and all(c.isalnum() or c == "-" for c in audit_id) and len(audit_id) <= 64


class AuditManager:
    """At most one audit at a time (it owns the device for minutes and holds
    its UiAutomation connection via the probe). `is_device_busy` lets the
    caller veto starting on a device a goal-driven run is using."""

    def __init__(
        self,
        settings: Settings,
        keys: GeminiSettings,
        *,
        project_store: ProjectStore,
        prepare_audit: PrepareAuditFn = prepare_android_audit,
        make_vision: MakeVisionFn = make_vision_model,
        is_device_busy: Callable[[str], bool] = lambda serial: False,
        run_audit_fn: Callable[..., Any] = run_audit,
    ) -> None:
        self._settings = settings
        self._keys = keys
        self._projects = project_store
        self._prepare = prepare_audit
        self._make_vision = make_vision
        self._is_device_busy = is_device_busy
        self._run_audit = run_audit_fn
        self._active: AuditHandle | None = None

    @property
    def active(self) -> AuditHandle | None:
        return self._active

    def busy_serial(self) -> str | None:
        return self._active.serial if self._active else None

    def get_live(self, audit_id: str) -> AuditHandle:
        if self._active is None or self._active.audit_id != audit_id:
            raise AuditNotFoundError(audit_id)
        return self._active

    def live_summary(self) -> dict[str, Any] | None:
        h = self._active
        if h is None:
            return None
        return {
            "audit_id": h.audit_id,
            "project_id": h.project_id,
            "package": h.package,
            "serial": h.serial,
            "status": "running",
            "started_at": h.started_at,
            "finished_at": None,
            "conditions": [c.value for c in h.conditions],
            "last_message": h.last_message,
        }

    async def start(self, req: AuditRequest) -> AuditHandle:
        if self._active is not None:
            raise AuditBusyError("an audit is already running")
        project: Project | None = self._projects.get(req.project_id) if req.project_id else None
        judge_id = (self._settings.judge_model if req.judge_model is None else req.judge_model).strip()
        nav_id = (self._settings.navigator_model if req.navigator_model is None else req.navigator_model).strip()
        # ValueError (unknown/unsupported model) propagates -> 400.
        judge = self._vision(judge_id)
        navigator = self._vision(nav_id)

        loop = asyncio.get_running_loop()
        prepared: PreparedAudit = await loop.run_in_executor(
            None, lambda: self._prepare(self._settings, req.device, req.app, project)
        )
        if self._is_device_busy(prepared.serial):
            raise AuditBusyError(f"device {prepared.serial} is busy with a run")
        if self._active is not None:  # lost a race while preparing
            raise AuditBusyError("an audit is already running")

        config_fields: dict[str, Any] = {
            "package": prepared.package,
            "conditions": req.conditions or [DeviceCondition.DEFAULT],
            "judge_model": judge_id or None,
            "navigator_model": nav_id or None,
            "allow_state_changes": req.allow_state_changes,
        }
        if req.max_actions is not None:
            config_fields["max_actions"] = req.max_actions
        if req.max_screens is not None:
            config_fields["max_screens"] = req.max_screens
        if req.max_minutes is not None:
            config_fields["max_duration_s"] = int(req.max_minutes * 60)
        config = AuditConfig(**config_fields)
        if project and project.avoid_labels:
            config.avoid_labels = [*config.avoid_labels, *project.avoid_labels]
        rules: list[DesignRule] = merge_rules([], list(project.design_rules)) if project else []
        credentials = {c.key: c.value for c in project.credentials} if project else None

        audit_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        handle = AuditHandle(
            audit_id=audit_id,
            package=prepared.package,
            serial=prepared.serial,
            bus=RunEventBus(),
            project_id=project.id if project else None,
            conditions=list(config.conditions),
        )
        self._active = handle
        handle.task = asyncio.create_task(
            self._execute(handle, prepared, config, rules, credentials, judge, navigator, req.use_probe)
        )
        return handle

    def cancel(self, audit_id: str) -> None:
        handle = self.get_live(audit_id)
        if handle.task is not None:
            handle.task.cancel()

    def _vision(self, model_id: str) -> VisionModel | None:
        if not model_id:
            return None
        return self._make_vision(
            model_id, gemini_api_key=self._keys.gemini_api_key, openai_api_key=self._keys.openai_api_key
        )

    def _publish(self, handle: AuditHandle, type_: RunEventType, **data: Any) -> None:
        handle.bus.publish(RunEvent(type=type_, data=data))

    async def _execute(
        self,
        handle: AuditHandle,
        prepared: PreparedAudit,
        config: AuditConfig,
        rules: list[DesignRule],
        credentials: dict[str, str] | None,
        judge: VisionModel | None,
        navigator: VisionModel | None,
        use_probe: bool,
    ) -> None:
        audit_dir = Path(self._settings.audits_dir) / handle.audit_id
        driver = prepared.driver
        diagnostics = driver if isinstance(driver, DeviceDiagnostics) else None

        def on_progress(message: str) -> None:
            handle.last_message = message
            self._publish(handle, RunEventType.MODEL_TEXT, text=message, elapsed_s=round(time.time() - handle.started_at, 1))

        self._publish(
            handle,
            RunEventType.RUN_STARTED,
            audit_id=handle.audit_id,
            package=handle.package,
            serial=handle.serial,
            conditions=[c.value for c in config.conditions],
        )
        status, error = "finished", None
        try:
            if use_probe:
                probe_ok = await asyncio.to_thread(driver.start_probe)
                on_progress(
                    "On-device probe running (fast capture)."
                    if probe_ok
                    else "On-device probe unavailable; using uiautomator + screencap (slower)."
                )
            report: AuditReport = await self._run_audit(
                driver=driver,
                diagnostics=diagnostics,
                config=config,
                rules=rules,
                audit_dir=audit_dir,
                audit_id=handle.audit_id,
                judge_vision=judge,
                navigator_vision=navigator,
                credentials=credentials,
                project_id=handle.project_id,
                on_progress=on_progress,
            )
            if any(c.status == "aborted" for c in report.conditions):
                status = "aborted"
        except asyncio.CancelledError:
            status = "cancelled"
        except Exception as e:  # surface to the UI instead of dying silently in a task
            logger.exception("audit %s failed", handle.audit_id)
            status, error = "failed", str(e)
        finally:
            await asyncio.to_thread(getattr(driver, "stop_probe", lambda: None))
            for model in (judge, navigator):
                close = getattr(model, "close", None)
                if close is not None:
                    try:
                        await close()
                    except Exception:  # best effort
                        logger.debug("closing vision model failed", exc_info=True)
            self._publish(handle, RunEventType.RUN_FINISHED, status=status, error=error, audit_id=handle.audit_id)
            handle.bus.close()
            self._active = None
