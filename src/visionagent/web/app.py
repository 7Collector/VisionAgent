from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles

from visionagent.config import GeminiSettings, Settings
from visionagent.core.runner import (
    AppLaunchError,
    DeviceDiscoveryError,
    MissingApiKeyError,
    list_device_serials,
)
from visionagent.web.runs import (
    RunAlreadyActiveError,
    RunManager,
    RunNotFoundError,
    list_run_summaries,
)
from visionagent.web.schemas import StartRunRequest, StartRunResponse
from visionagent.web.video import VideoRegistry

logger = logging.getLogger(__name__)

settings = Settings()
gemini_settings = GeminiSettings()

app = FastAPI(title="VisionAgent")
run_manager = RunManager(settings, gemini_settings.gemini_api_key)
video_registry = VideoRegistry(settings.adb_path)


@app.get("/api/devices")
def get_devices() -> list[str]:
    return list_device_serials(settings.adb_path)


@app.post("/api/runs", status_code=202)
async def start_run(req: StartRunRequest) -> StartRunResponse:
    try:
        run_id = await run_manager.start(req.goal, req.device, req.app, req.max_turns)
    except RunAlreadyActiveError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except MissingApiKeyError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except DeviceDiscoveryError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except AppLaunchError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    return StartRunResponse(run_id=run_id)


@app.get("/api/runs")
def get_runs() -> list[dict]:
    summaries = list_run_summaries(settings)
    active = run_manager.active
    if active is not None:
        summaries.insert(
            0,
            {
                "run_id": active.run_id,
                "goal": active.goal,
                "status": "running",
                "verdict": None,
                "started_at": active.started_at,
                "finished_at": None,
            },
        )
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
            "goal": active.goal,
            "status": "running",
            "started_at": active.started_at,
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
