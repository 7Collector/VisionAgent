from __future__ import annotations

from pydantic import BaseModel


class StartRunRequest(BaseModel):
    goal: str
    device: str | None = None
    app: str | None = None
    max_turns: int | None = None


class StartRunResponse(BaseModel):
    run_id: str


class RunSummary(BaseModel):
    run_id: str
    goal: str
    status: str  # "running" | "finished"
    verdict: str | None = None
    started_at: float
    finished_at: float | None = None
