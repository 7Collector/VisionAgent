from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from visionagent.config import Settings
from visionagent.core.projects import ProjectStore, RunRecord
from visionagent.core.runner import PreparedRun, prepare_android_run
from visionagent.reporting.html import render_html
from visionagent.reporting.trace import TraceWriter
from visionagent.web.events import RunEventBus

# Callable[..., PreparedRun] rather than a precise signature -- prepare_android_run
# is always invoked with keyword args (settings=, api_key=, device=, app_package=,
# max_turns=, on_event=, project=); tests substitute a fake with the same keyword
# surface.
PrepareRunFn = Callable[..., PreparedRun]

logger = logging.getLogger(__name__)


class RunAlreadyActiveError(RuntimeError):
    pass


class RunNotFoundError(RuntimeError):
    pass


class MissingGoalError(RuntimeError):
    pass


@dataclass
class ActiveRunHandle:
    run_id: str
    goal: str
    serial: str
    started_at: float
    bus: RunEventBus
    project_id: str | None = None
    task: asyncio.Task[None] | None = None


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
                "goal": payload["goal"],
                "status": "finished",
                "verdict": payload["outcome"]["verdict"],
                "started_at": payload["started_at"],
                "finished_at": payload["finished_at"],
            }
        )
    return sorted(summaries, key=lambda s: s["started_at"], reverse=True)


class RunManager:
    """Single-active-run orchestrator for the web UI. Once a run finishes, its
    data lives on disk (run.json/report.html, via TraceWriter/render_html) --
    this class only tracks the currently active run in memory.
    """

    def __init__(
        self,
        settings: Settings,
        api_key: str,
        prepare_run: PrepareRunFn = prepare_android_run,
        project_store: ProjectStore | None = None,
    ) -> None:
        self._settings = settings
        self._api_key = api_key
        self._prepare_run = prepare_run
        self._project_store = project_store or ProjectStore(settings.projects_dir)
        self._active: ActiveRunHandle | None = None

    @property
    def active(self) -> ActiveRunHandle | None:
        return self._active

    def get_active(self, run_id: str) -> ActiveRunHandle:
        if self._active is None or self._active.run_id != run_id:
            raise RunNotFoundError(run_id)
        return self._active

    async def start(
        self,
        goal: str | None,
        device: str | None,
        app: str | None,
        max_turns: int | None,
        *,
        project_id: str | None = None,
    ) -> str:
        if self._active is not None:
            raise RunAlreadyActiveError("A run is already in progress.")

        # ProjectNotFoundError propagates to the caller (web/app.py maps it to 404)
        # if project_id doesn't resolve.
        project = self._project_store.get(project_id) if project_id is not None else None
        effective_goal = goal or (project.long_term_goal if project else None)
        if not effective_goal:
            raise MissingGoalError("goal is required unless project_id resolves to a project")

        run_id = f"{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
        bus = RunEventBus()

        # prepare_android_run does blocking adb calls (+ a settle sleep after
        # --app launch); keep it off the event loop so other requests/WS
        # traffic aren't stalled while it runs.
        loop = asyncio.get_event_loop()
        prepared = await loop.run_in_executor(
            None,
            lambda: self._prepare_run(
                settings=self._settings,
                api_key=self._api_key,
                device=device,
                app_package=app,
                max_turns=max_turns,
                on_event=bus.publish,
                project=project,
            ),
        )

        active = ActiveRunHandle(
            run_id=run_id,
            goal=effective_goal,
            serial=prepared.serial,
            started_at=time.time(),
            bus=bus,
            project_id=project_id,
        )
        active.task = asyncio.create_task(self._run_and_finish(active, prepared))
        self._active = active
        return run_id

    async def _run_and_finish(self, active: ActiveRunHandle, prepared: PreparedRun) -> None:
        try:
            result = await prepared.session.run(active.goal)
            finished_at = time.time()
            writer = TraceWriter(self._settings.runs_dir)
            run_dir = writer.write(
                goal=active.goal,
                model=self._settings.model,
                device=prepared.driver.info(),
                result=result,
                started_at=active.started_at,
                finished_at=finished_at,
                run_id=active.run_id,
                project_id=active.project_id,
            )
            render_html(run_dir)

            if active.project_id is not None:
                record = RunRecord(
                    run_id=active.run_id,
                    started_at=active.started_at,
                    verdict=result.outcome.verdict,
                    summary=result.outcome.summary,
                    findings=result.findings,
                    notes=result.notes,
                    plan=result.plan,
                )
                self._project_store.append_run_record(active.project_id, record)
        except Exception:
            logger.exception("Run %s crashed", active.run_id)
        finally:
            active.bus.close()
            self._active = None
