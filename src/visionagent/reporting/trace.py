from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from visionagent.core.models import DeviceInfo
from visionagent.core.session import SessionResult


class TraceWriter:
    """Writes one run's JSON trace + frame JPEGs to `<runs_dir>/<run_id>/`.
    run.json is the machine-readable source of truth (CI-facing); reporting/html.py
    turns it into a human-facing report.html.
    """

    def __init__(self, runs_dir: str | Path) -> None:
        self.runs_dir = Path(runs_dir)

    def write(
        self,
        *,
        goal: str,
        model: str,
        device: DeviceInfo,
        result: SessionResult,
        started_at: float,
        finished_at: float,
        run_id: str | None = None,
        project_id: str | None = None,
        workflow_id: str | None = None,
    ) -> Path:
        run_id = run_id or f"{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
        run_dir = self.runs_dir / run_id
        frames_dir = run_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)

        entries: list[dict[str, object]] = []
        for entry, frame in zip(result.trace, result.frames, strict=True):
            frame_path: str | None = None
            if frame is not None:
                filename = f"{entry.index:04d}_{entry.tool_name}.jpg"
                (frames_dir / filename).write_bytes(frame)
                frame_path = f"frames/{filename}"
            entries.append({**entry.model_dump(), "frame": frame_path})

        payload = {
            "run_id": run_id,
            "project_id": project_id,
            "workflow_id": workflow_id,
            "goal": goal,
            "model": model,
            "device": device.model_dump(),
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_s": finished_at - started_at,
            "outcome": result.outcome.model_dump(),
            "findings": [f.model_dump() for f in result.findings],
            "aborted_reason": result.aborted_reason,
            "tool_calls_used": result.tool_calls_used,
            "trace": entries,
        }
        (run_dir / "run.json").write_text(json.dumps(payload, indent=2))
        return run_dir
