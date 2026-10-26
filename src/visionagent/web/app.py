from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from visionagent.config import AVAILABLE_MODELS, GeminiSettings, Settings
from visionagent.core.diagnostics import DeviceCondition
from visionagent.core.projects import ProjectNotFoundError, ProjectStore, WorkflowNotFoundError
from visionagent.core.runner import (
    AppLaunchError,
    DeviceDiscoveryError,
    MissingApiKeyError,
    MissingAppError,
    list_device_serials,
)
from visionagent.drivers.android.adb import AdbClient, AdbError
from visionagent.web.audits import (
    AuditBusyError,
    AuditManager,
    AuditNotFoundError,
    AuditRequest,
    list_audit_summaries,
    read_audit,
)
from visionagent.web.runs import (
    CannotCancelRunningRunError,
    DeviceBusyError,
    MissingGoalError,
    RunManager,
    RunNotFoundError,
    list_run_summaries,
    live_summary,
)
from visionagent.web.schemas import (
    ProjectCreateRequest,
    ProjectUpdateRequest,
    SendMessageRequest,
    StartAuditRequest,
    StartRunRequest,
    StartRunResponse,
    WorkflowCreateRequest,
    WorkflowUpdateRequest,
)
from visionagent.web.video import VideoRegistry

logger = logging.getLogger(__name__)

settings = Settings()
gemini_settings = GeminiSettings()

app = FastAPI(title="VisionAgent")
project_store = ProjectStore(settings.projects_dir)
# Any key lets a run start -- the provider-specific check happens per-model in
# prepare_android_run (a GPT run must not be blocked just because only
# OPENAI_API_KEY is configured).
run_manager = RunManager(
    settings, gemini_settings.gemini_api_key or gemini_settings.openai_api_key, project_store=project_store
)
video_registry = VideoRegistry(settings.adb_path)
audit_manager = AuditManager(
    settings,
    gemini_settings,
    project_store=project_store,
    is_device_busy=lambda serial: any(h.serial == serial and h.status == "running" for h in run_manager.list_live()),
)
run_manager.is_device_busy = lambda serial: audit_manager.busy_serial() == serial


@app.get("/api/devices")
def get_devices() -> list[str]:
    return list_device_serials(settings.adb_path)


@app.get("/api/models")
def get_models() -> list[dict]:
    return AVAILABLE_MODELS


@app.get("/api/packages")
def get_packages(serial: str) -> list[dict]:
    try:
        client = AdbClient(serial=serial, adb_path=settings.adb_path, timeout_s=settings.action_timeout_s)
        return [{"package_id": p, "label": client.humanize_package(p)} for p in client.list_packages(third_party=True)]
    except AdbError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


@app.get("/api/packages/{package_id}/label")
def get_package_label(package_id: str, serial: str) -> dict:
    try:
        client = AdbClient(serial=serial, adb_path=settings.adb_path, timeout_s=settings.action_timeout_s)
        return {"package_id": package_id, "label": client.resolve_label(package_id)}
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
    # Validated objects, not model_dump() dicts: ProjectStore.update uses
    # model_copy(update=...), which doesn't re-validate.
    fields = {k: getattr(req, k) for k in req.model_fields_set if getattr(req, k) is not None}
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


@app.post("/api/projects/{project_id}/workflows", status_code=201)
def create_workflow(project_id: str, req: WorkflowCreateRequest) -> dict:
    try:
        return project_store.add_workflow(
            project_id, name=req.name, goal=req.goal, instructions=req.instructions
        ).model_dump()
    except ProjectNotFoundError as e:
        raise HTTPException(status_code=404, detail="project not found") from e


@app.patch("/api/projects/{project_id}/workflows/{workflow_id}")
def update_workflow(project_id: str, workflow_id: str, req: WorkflowUpdateRequest) -> dict:
    # Validated objects, not model_dump() dicts: ProjectStore.update uses
    # model_copy(update=...), which doesn't re-validate.
    fields = {k: getattr(req, k) for k in req.model_fields_set if getattr(req, k) is not None}
    try:
        return project_store.update_workflow(project_id, workflow_id, **fields).model_dump()
    except (ProjectNotFoundError, WorkflowNotFoundError) as e:
        raise HTTPException(status_code=404, detail="not found") from e


@app.delete("/api/projects/{project_id}/workflows/{workflow_id}", status_code=204)
def delete_workflow(project_id: str, workflow_id: str) -> None:
    try:
        project_store.delete_workflow(project_id, workflow_id)
    except (ProjectNotFoundError, WorkflowNotFoundError) as e:
        raise HTTPException(status_code=404, detail="not found") from e


@app.get("/api/projects/{project_id}/runs")
def get_project_runs(project_id: str) -> list[dict]:
    live = [
        live_summary(h, run_manager.queue_position(h.run_id))
        for h in run_manager.list_live()
        if h.project_id == project_id
    ]
    finished = [s for s in list_run_summaries(settings) if s.get("project_id") == project_id]
    return live + finished


@app.get("/api/projects/{project_id}/workflows/{workflow_id}/runs")
def get_workflow_runs(project_id: str, workflow_id: str) -> list[dict]:
    live = [
        live_summary(h, run_manager.queue_position(h.run_id))
        for h in run_manager.list_live()
        if h.project_id == project_id and h.workflow_id == workflow_id
    ]
    finished = [
        s
        for s in list_run_summaries(settings)
        if s.get("project_id") == project_id and s.get("workflow_id") == workflow_id
    ]
    return live + finished


@app.post("/api/runs", status_code=202)
async def start_run(req: StartRunRequest) -> StartRunResponse:
    try:
        handle = await run_manager.start(
            req.goal, req.device, req.app, req.max_turns, project_id=req.project_id, workflow_id=req.workflow_id, model_override=req.model
        )
    except MissingApiKeyError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except MissingGoalError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except (ProjectNotFoundError, WorkflowNotFoundError) as e:
        raise HTTPException(status_code=404, detail="project or workflow not found") from e
    except DeviceDiscoveryError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except AppLaunchError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    except DeviceBusyError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    return StartRunResponse(
        run_id=handle.run_id, status=handle.status, queue_position=run_manager.queue_position(handle.run_id)
    )


@app.delete("/api/runs/{run_id}", status_code=204)
def cancel_run(run_id: str) -> None:
    try:
        run_manager.cancel(run_id)
    except RunNotFoundError as e:
        raise HTTPException(status_code=404, detail="run not found") from e
    except CannotCancelRunningRunError as e:
        raise HTTPException(status_code=409, detail="run is already in progress, cannot cancel") from e


@app.post("/api/runs/{run_id}/messages", status_code=204)
def send_run_message(run_id: str, req: SendMessageRequest) -> None:
    try:
        run_manager.send_message(run_id, req.text)
    except RunNotFoundError as e:
        raise HTTPException(status_code=404, detail="run not found") from e


@app.get("/api/runs")
def get_runs() -> list[dict]:
    live = [live_summary(h, run_manager.queue_position(h.run_id)) for h in run_manager.list_live()]
    return live + list_run_summaries(settings)


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> dict:
    run_json_path = Path(settings.runs_dir) / run_id / "run.json"
    if run_json_path.is_file():
        payload = json.loads(run_json_path.read_text())
        payload.setdefault("status", "finished")
        return payload
    try:
        handle = run_manager.get_live(run_id)
    except RunNotFoundError as e:
        raise HTTPException(status_code=404, detail="run not found") from e
    return {
        "run_id": handle.run_id,
        "project_id": handle.project_id,
        "workflow_id": handle.workflow_id,
        "goal": handle.goal,
        "status": handle.status,
        "started_at": handle.started_at,
        "serial": handle.serial,
        "queue_position": run_manager.queue_position(run_id),
    }


@app.websocket("/api/runs/{run_id}/events")
async def run_events_ws(websocket: WebSocket, run_id: str) -> None:
    await websocket.accept()
    try:
        handle = run_manager.get_live(run_id)
    except RunNotFoundError:
        await websocket.close(code=4404, reason="run not found or already finished")
        return

    queue = handle.bus.subscribe()
    try:
        while True:
            event = await queue.get()
            if event is None:  # sentinel: the run finished, bus closed
                break
            await websocket.send_json(event.model_dump(mode="json"))
    except WebSocketDisconnect:
        pass
    finally:
        handle.bus.unsubscribe(queue)


@app.get("/api/conditions")
def get_conditions() -> list[str]:
    return [c.value for c in DeviceCondition]


@app.get("/api/audits")
def get_audits(project_id: str | None = None) -> list[dict]:
    live = audit_manager.live_summary()
    audits = ([live] if live else []) + list_audit_summaries(settings)
    if project_id is not None:
        audits = [a for a in audits if a.get("project_id") == project_id]
    return audits


@app.post("/api/audits", status_code=202)
async def start_audit(req: StartAuditRequest) -> dict:
    try:
        handle = await audit_manager.start(AuditRequest(**req.model_dump()))
    except AuditBusyError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ProjectNotFoundError as e:
        raise HTTPException(status_code=404, detail="project not found") from e
    except (DeviceDiscoveryError, MissingAppError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"audit_id": handle.audit_id, "status": "running"}


@app.get("/api/audits/{audit_id}")
def get_audit(audit_id: str) -> dict:
    try:
        return {"status": "finished", **read_audit(settings, audit_id)}
    except AuditNotFoundError:
        pass
    live = audit_manager.live_summary()
    if live and live["audit_id"] == audit_id:
        return live
    raise HTTPException(status_code=404, detail="audit not found")


@app.delete("/api/audits/{audit_id}", status_code=204)
def cancel_audit(audit_id: str) -> None:
    try:
        audit_manager.cancel(audit_id)
    except AuditNotFoundError as e:
        raise HTTPException(status_code=404, detail="audit not running") from e


@app.websocket("/api/audits/{audit_id}/events")
async def audit_events_ws(websocket: WebSocket, audit_id: str) -> None:
    await websocket.accept()
    try:
        handle = audit_manager.get_live(audit_id)
    except AuditNotFoundError:
        await websocket.close(code=4404, reason="audit not found or already finished")
        return
    queue = handle.bus.subscribe()
    try:
        while True:
            event = await queue.get()
            if event is None:
                break
            await websocket.send_json(event.model_dump(mode="json"))
    except WebSocketDisconnect:
        pass
    finally:
        handle.bus.unsubscribe(queue)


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
# Audit evidence (screenshots, bursts, annotated crops) and audit.html.
app.mount("/audits", StaticFiles(directory=settings.audits_dir, check_dir=False), name="audits")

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
        if request.url.path.startswith("/api") or request.url.path.startswith("/runs") or request.url.path.startswith("/audits"):
            raise exc
        return FileResponse(_FRONTEND_DIST / "index.html")
