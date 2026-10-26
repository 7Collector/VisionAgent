from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from visionagent.config import Settings
from visionagent.core.events import RunEvent, RunEventType
from visionagent.core.projects import ProjectStore, RunRecord, WorkflowNotFoundError
from visionagent.core.runner import PreparedRun, prepare_android_run
from visionagent.core.runner import discover_device as _real_discover_device
from visionagent.reporting.html import render_html
from visionagent.reporting.trace import TraceWriter
from visionagent.web.events import RunEventBus

# Callable[..., PreparedRun] rather than a precise signature -- prepare_android_run
# is always invoked with keyword args (settings=, api_key=, device=, app_package=,
# max_turns=, on_event=, project=, workflow=); tests substitute a fake with the
# same keyword surface.
PrepareRunFn = Callable[..., PreparedRun]
# (adb_path, requested_serial) -> resolved serial. Injectable for the same
# reason PrepareRunFn is: tests need to avoid a real `adb devices` call.
DiscoverDeviceFn = Callable[[str, str | None], str]

logger = logging.getLogger(__name__)


class RunNotFoundError(RuntimeError):
    pass


class MissingGoalError(RuntimeError):
    pass


class CannotCancelRunningRunError(RuntimeError):
    pass


class DeviceBusyError(RuntimeError):
    """The device is owned by something outside RunManager (an audit)."""


@dataclass
class RunHandle:
    """One not-yet-finished run, queued or running. Lives in RunManager only
    until it finishes -- after that, run.json/report.html on disk are the
    source of truth (see list_run_summaries), same as before this existed.
    The RunEventBus is created at enqueue time and reused across the
    queued->running transition, so a client can open the run's event stream
    the moment it's created and just see it go quiet until promoted."""

    run_id: str
    goal: str
    serial: str
    bus: RunEventBus
    project_id: str | None = None
    workflow_id: str | None = None
    status: Literal["queued", "running"] = "queued"
    queued_at: float = field(default_factory=time.time)
    started_at: float | None = None
    task: asyncio.Task[None] | None = None
    # Raw start params, needed to actually prepare_android_run once promoted
    # out of a device's queue.
    device: str | None = None
    app: str | None = None
    max_turns: int | None = None
    model: str | None = None
    # Live-only (see ARCHITECTURE.md's core/session.py paragraph): a user-queued
    # message rides along on the next tool-response round trip via
    # AgentSession's drain_messages hook. Not persisted into TraceEntry/
    # run.json/report.html.
    message_queue: asyncio.Queue[str] = field(default_factory=asyncio.Queue)


def list_run_summaries(settings: Settings) -> list[dict]:
    """Finished runs, read straight from the same runs_dir TraceWriter writes
    to -- covers runs started from either the CLI or the web UI."""
    runs_dir = Path(settings.runs_dir)
    if not runs_dir.is_dir():
        return []
    summaries = []
    for run_json_path in runs_dir.glob("*/run.json"):
        try:
            payload = json.loads(run_json_path.read_text())
        except (OSError, json.JSONDecodeError):
            logger.warning("Skipping unreadable run.json: %s", run_json_path, exc_info=True)
            continue
        summaries.append(
            {
                "run_id": payload["run_id"],
                "project_id": payload.get("project_id"),
                "workflow_id": payload.get("workflow_id"),
                "goal": payload["goal"],
                "status": "finished",
                "verdict": payload["outcome"]["verdict"],
                "started_at": payload["started_at"],
                "finished_at": payload["finished_at"],
            }
        )
    return sorted(summaries, key=lambda s: s["started_at"], reverse=True)


def live_summary(handle: RunHandle, queue_position: int | None) -> dict:
    return {
        "run_id": handle.run_id,
        "project_id": handle.project_id,
        "workflow_id": handle.workflow_id,
        "goal": handle.goal,
        "status": handle.status,
        "verdict": None,
        "started_at": handle.started_at or handle.queued_at,
        "finished_at": None,
        "queue_position": queue_position,
        # Only meaningful once running -- lets the dashboard's "active now"
        # strip open a live thumbnail without a second round-trip.
        "serial": handle.serial if handle.status == "running" else None,
    }


class RunManager:
    """Orchestrates runs with the lock scoped to *device serial*, not global:
    two runs on two different devices proceed in parallel; two runs wanting
    the same device serialize, with the later one queued (visible position,
    not a blunt 409) rather than rejected outright. Once a run finishes, its
    data lives on disk (run.json/report.html, via TraceWriter/render_html) --
    this class only tracks not-yet-finished runs in memory.
    """

    # Overridden by web/app.py so a run can't start on a device an audit holds.
    @staticmethod
    def is_device_busy(serial: str) -> bool:
        return False

    def __init__(
        self,
        settings: Settings,
        api_key: str,
        prepare_run: PrepareRunFn = prepare_android_run,
        project_store: ProjectStore | None = None,
        discover_device: DiscoverDeviceFn = _real_discover_device,
    ) -> None:
        self._settings = settings
        self._api_key = api_key
        self._prepare_run = prepare_run
        self._project_store = project_store or ProjectStore(settings.projects_dir)
        # Injectable for the same reason prepare_run is -- resolving the
        # target serial has to happen before prepare_run so the per-device
        # lock can be checked, so it can't just live inside the fake
        # prepare_run the way it used to.
        self._discover_device = discover_device
        self._runs: dict[str, RunHandle] = {}
        self._active_by_serial: dict[str, str] = {}
        self._queue_by_serial: dict[str, list[str]] = {}

    def list_live(self) -> list[RunHandle]:
        """Every not-yet-finished run (queued or running), across every device."""
        return list(self._runs.values())

    def queue_position(self, run_id: str) -> int | None:
        handle = self._runs.get(run_id)
        if handle is None or handle.status != "queued":
            return None
        queue = self._queue_by_serial.get(handle.serial, [])
        return queue.index(run_id) + 1 if run_id in queue else None

    def get_live(self, run_id: str) -> RunHandle:
        handle = self._runs.get(run_id)
        if handle is None:
            raise RunNotFoundError(run_id)
        return handle

    def cancel(self, run_id: str) -> None:
        handle = self._runs.get(run_id)
        if handle is None:
            raise RunNotFoundError(run_id)
        if handle.status != "queued":
            raise CannotCancelRunningRunError(run_id)
        queue = self._queue_by_serial.get(handle.serial, [])
        if run_id in queue:
            queue.remove(run_id)
        del self._runs[run_id]
        handle.bus.close()

    def send_message(self, run_id: str, text: str) -> None:
        """Queues a message for the running agent's next tool-response round
        trip (see AgentSession._drain_messages / GeminiClient.run_turn's
        drain_messages hook) and publishes it to the event bus immediately --
        so it shows up in the live feed right away, regardless of when the
        agent's next round trip happens to drain the queue. Live-only: never
        persisted into TraceEntry/run.json/report.html."""
        handle = self._runs.get(run_id)
        if handle is None:
            raise RunNotFoundError(run_id)
        handle.message_queue.put_nowait(text)
        handle.bus.publish(RunEvent(type=RunEventType.USER_MESSAGE, data={"text": text}))

    async def start(
        self,
        goal: str | None,
        device: str | None,
        app: str | None,
        max_turns: int | None,
        *,
        project_id: str | None = None,
        workflow_id: str | None = None,
        model_override: str | None = None,
    ) -> RunHandle:
        # ProjectNotFoundError propagates to the caller (web/app.py maps it to
        # 404) if project_id doesn't resolve.
        project = self._project_store.get(project_id) if project_id is not None else None
        workflow = None
        if project is not None:
            if workflow_id is not None:
                workflow = next((w for w in project.workflows if w.id == workflow_id), None)
                if workflow is None:
                    raise WorkflowNotFoundError(workflow_id)
            elif project.workflows:
                workflow = project.workflows[0]

        effective_goal = goal or (workflow.goal if workflow else None)
        if not effective_goal:
            raise MissingGoalError("goal is required unless project_id resolves to a project with a workflow")

        # Device discovery does a blocking `adb devices` call -- keep it off
        # the event loop, same reasoning as the prepare_android_run offload
        # below.
        loop = asyncio.get_event_loop()
        serial = await loop.run_in_executor(
            None,
            lambda: self._discover_device(
                self._settings.adb_path, device or (project.device_serial if project else None)
            ),
        )

        if self.is_device_busy(serial):
            raise DeviceBusyError(f"device {serial} is busy with an audit")

        run_id = f"{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
        handle = RunHandle(
            run_id=run_id,
            goal=effective_goal,
            serial=serial,
            bus=RunEventBus(),
            project_id=project_id,
            workflow_id=workflow.id if workflow else None,
            device=device,
            app=app,
            max_turns=max_turns,
            model=model_override,
        )
        self._runs[run_id] = handle

        if serial in self._active_by_serial:
            self._queue_by_serial.setdefault(serial, []).append(run_id)
        else:
            try:
                await self._launch(handle)
            except Exception:
                self._runs.pop(run_id, None)
                raise
        return handle

    async def _launch(self, handle: RunHandle) -> None:
        project = self._project_store.get(handle.project_id) if handle.project_id is not None else None
        workflow = None
        if project is not None and handle.workflow_id is not None:
            workflow = next((w for w in project.workflows if w.id == handle.workflow_id), None)

        # prepare_android_run does blocking adb calls (+ a settle sleep after
        # --app launch); keep it off the event loop so other requests/WS
        # traffic aren't stalled while it runs.
        loop = asyncio.get_event_loop()
        prepared = await loop.run_in_executor(
            None,
            lambda: self._prepare_run(
                settings=self._settings,
                api_key=self._api_key,
                device=handle.serial,
                app_package=handle.app,
                max_turns=handle.max_turns,
                on_event=handle.bus.publish,
                project=project,
                workflow=workflow,
                message_queue=handle.message_queue,
                model_override=handle.model,
            ),
        )

        handle.status = "running"
        handle.started_at = time.time()
        self._active_by_serial[handle.serial] = handle.run_id
        handle.task = asyncio.create_task(self._run_and_finish(handle, prepared))

    async def _run_and_finish(self, handle: RunHandle, prepared: PreparedRun) -> None:
        try:
            result = await prepared.session.run(handle.goal)
            finished_at = time.time()
            writer = TraceWriter(self._settings.runs_dir)
            run_dir = writer.write(
                goal=handle.goal,
                model=handle.model or self._settings.model,
                device=prepared.driver.info(),
                result=result,
                started_at=handle.started_at or finished_at,
                finished_at=finished_at,
                run_id=handle.run_id,
                project_id=handle.project_id,
                workflow_id=handle.workflow_id,
            )
            render_html(run_dir)

            if handle.project_id is not None and handle.workflow_id is not None:
                record = RunRecord(
                    run_id=handle.run_id,
                    started_at=handle.started_at or finished_at,
                    verdict=result.outcome.verdict,
                    summary=result.outcome.summary,
                    findings=result.findings,
                    notes=result.notes,
                    plan=result.plan,
                )
                self._project_store.append_run_record(handle.project_id, handle.workflow_id, record)
        except Exception:
            logger.exception("Run %s crashed", handle.run_id)
        finally:
            handle.bus.close()
            self._runs.pop(handle.run_id, None)
            self._active_by_serial.pop(handle.serial, None)
            await self._promote_next(handle.serial)

    async def _promote_next(self, serial: str) -> None:
        queue = self._queue_by_serial.get(serial)
        if not queue:
            return
        next_run_id = queue.pop(0)
        next_handle = self._runs.get(next_run_id)
        if next_handle is None:
            # Cancelled while it was waiting -- move on to whatever's next.
            await self._promote_next(serial)
            return
        try:
            await self._launch(next_handle)
        except Exception:
            logger.exception("Failed to launch queued run %s", next_handle.run_id)
            self._runs.pop(next_handle.run_id, None)
            next_handle.bus.close()
            await self._promote_next(serial)
