from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from visionagent.config import GeminiSettings, Settings
from visionagent.core.projects import ProjectNotFoundError, ProjectStore
from visionagent.core.runner import (
    AppLaunchError,
    DeviceDiscoveryError,
    MissingApiKeyError,
    list_device_serials,
)
from visionagent.drivers.android.adb import AdbClient, AdbError
from visionagent.web.runs import (
    ActiveRunHandle,
    MissingGoalError,
    RunAlreadyActiveError,
    RunManager,
    RunNotFoundError,
    list_run_summaries,
)
from visionagent.web.schemas import (
    ProjectCreateRequest,
    ProjectUpdateRequest,
    StartRunRequest,
    StartRunResponse,
)
from visionagent.web.video import VideoRegistry

logger = logging.getLogger(__name__)

settings = Settings()
gemini_settings = GeminiSettings()

app = FastAPI(title="VisionAgent")
project_store = ProjectStore(settings.projects_dir)
run_manager = RunManager(settings, gemini_settings.gemini_api_key, project_store=project_store)
video_registry = VideoRegistry(settings.adb_path)


@app.get("/api/devices")
def get_devices() -> list[str]:
    return list_device_serials(settings.adb_path)


@app.get("/api/packages")
def get_packages(serial: str) -> list[str]:
    try:
        return AdbClient(serial=serial, adb_path=settings.adb_path, timeout_s=settings.action_timeout_s).list_packages()
    except AdbError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


@app.get("/api/projects")
def get_projects() -> list[dict]:
    return [p.model_dump() for p in project_store.list()]


@app.post("/api/projects", status_code=201)
def create_project(req: ProjectCreateRequest) -> dict:
    project = project_store.create(**req.model_dump())
    return project.model_dump()


@app.get("/api/projects/{project_id}")
def get_project(project_id: str) -> dict:
    try:
        return project_store.get(project_id).model_dump()
    except ProjectNotFoundError as e:
        raise HTTPException(status_code=404, detail="project not found") from e


@app.patch("/api/projects/{project_id}")
def update_project(project_id: str, req: ProjectUpdateRequest) -> dict:
    fields = {k: v for k, v in req.model_dump().items() if v is not None}
    try:
        return project_store.update(project_id, **fields).model_dump()
    except ProjectNotFoundError as e:
        raise HTTPException(status_code=404, detail="project not found") from e


@app.delete("/api/projects/{project_id}", status_code=204)
def delete_project(project_id: str) -> None:
    try:
        project_store.delete(project_id)
    except ProjectNotFoundError as e:
        raise HTTPException(status_code=404, detail="project not found") from e


@app.get("/api/projects/{project_id}/runs")
def get_project_runs(project_id: str) -> list[dict]:
    summaries = list_run_summaries(settings)
    active = run_manager.active
    if active is not None and active.project_id == project_id:
        summaries.insert(0, _active_summary(active))
    return [s for s in summaries if s.get("project_id") == project_id]


@app.post("/api/runs", status_code=202)
async def start_run(req: StartRunRequest) -> StartRunResponse:
    try:
        run_id = await run_manager.start(
            req.goal, req.device, req.app, req.max_turns, project_id=req.project_id
        )
    except RunAlreadyActiveError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except MissingApiKeyError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except MissingGoalError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ProjectNotFoundError as e:
        raise HTTPException(status_code=404, detail="project not found") from e
    except DeviceDiscoveryError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except AppLaunchError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    return StartRunResponse(run_id=run_id)


def _active_summary(active: ActiveRunHandle) -> dict:
    return {
        "run_id": active.run_id,
        "project_id": active.project_id,
        "goal": active.goal,
        "status": "running",
        "verdict": None,
        "started_at": active.started_at,
        "finished_at": None,
    }


@app.get("/api/runs")
def get_runs() -> list[dict]:
    summaries = list_run_summaries(settings)
    active = run_manager.active
    if active is not None:
        summaries.insert(0, _active_summary(active))
    return summaries


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> dict:
    run_json_path = Path(settings.runs_dir) / run_id / "run.json"
    if run_json_path.is_file():
        return json.loads(run_json_path.read_text())
    active = run_manager.active
    if active is not None and active.run_id == run_id:
        return {
            "run_id": run_id,
            "project_id": active.project_id,
            "goal": active.goal,
            "status": "running",
            "started_at": active.started_at,
            "serial": active.serial,
        }
    raise HTTPException(status_code=404, detail="run not found")


@app.websocket("/api/runs/{run_id}/events")
async def run_events_ws(websocket: WebSocket, run_id: str) -> None:
    await websocket.accept()
    try:
        active = run_manager.get_active(run_id)
    except RunNotFoundError:
        await websocket.close(code=4404, reason="run not found or already finished")
        return

    queue = active.bus.subscribe()
    try:
        while True:
            event = await queue.get()
            if event is None:  # sentinel: the run finished, bus closed
                break
            await websocket.send_json(event.model_dump(mode="json"))
    except WebSocketDisconnect:
        pass
    finally:
        active.bus.unsubscribe(queue)


@app.websocket("/api/devices/{serial}/live")
async def live_video_ws(websocket: WebSocket, serial: str) -> None:
    await websocket.accept()
    poller = video_registry.get(serial)
    queue = poller.subscribe()
    try:
        while True:
            frame = await queue.get()
            await websocket.send_bytes(frame)
    except WebSocketDisconnect:
        pass
    finally:
        poller.unsubscribe(queue)


# Past runs' report.html/frames/*.jpg, the same directory TraceWriter writes
# to -- lets the UI link straight to a finished run's report instead of
# re-rendering its timeline. check_dir=False: fine if runs_dir doesn't exist
# yet (e.g. a fresh checkout that hasn't run anything).
app.mount(
    "/runs", StaticFiles(directory=settings.runs_dir, check_dir=False), name="runs"
)

# Serves the built React app in production. In dev, run `npm run dev` in
# web/frontend/ instead -- its Vite dev server proxies /api and /ws here.
_FRONTEND_DIST = Path(__file__).resolve().parents[3] / "web" / "frontend" / "dist"
if _FRONTEND_DIST.is_dir():
    app.mount("/", StaticFiles(directory=_FRONTEND_DIST, html=True), name="frontend")

    # Client-side routes (/app, /app/projects/:id, ...) have no matching file
    # on disk -- StaticFiles' html=True only indexes directories, it doesn't
    # fall back to index.html for arbitrary paths. Without this, a hard
    # refresh or a direct link to any client-side route 404s in production
    # (the Vite dev server has its own history-fallback, so this only bites
    # the built dist/ this branch serves).
    @app.exception_handler(404)
    async def spa_fallback(request: Request, exc: Exception) -> FileResponse:
        if request.url.path.startswith("/api") or request.url.path.startswith("/runs"):
            raise exc
        return FileResponse(_FRONTEND_DIST / "index.html")
