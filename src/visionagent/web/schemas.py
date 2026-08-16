from __future__ import annotations

from pydantic import BaseModel

from visionagent.core.projects import Credential


class StartRunRequest(BaseModel):
    # Required unless project_id is given, in which case the project's
    # long_term_goal is used -- see RunManager.start's effective_goal.
    goal: str | None = None
    device: str | None = None
    app: str | None = None
    max_turns: int | None = None
    project_id: str | None = None


class StartRunResponse(BaseModel):
    run_id: str


class RunSummary(BaseModel):
    run_id: str
    project_id: str | None = None
    goal: str
    status: str  # "running" | "finished"
    verdict: str | None = None
    started_at: float
    finished_at: float | None = None


class ProjectCreateRequest(BaseModel):
    name: str
    long_term_goal: str
    app_package: str = ""
    instructions: str = ""
    credentials: list[Credential] = []
    device_serial: str | None = None
    max_turns: int | None = None


class ProjectUpdateRequest(BaseModel):
    name: str | None = None
    long_term_goal: str | None = None
    app_package: str | None = None
    instructions: str | None = None
    credentials: list[Credential] | None = None
    device_serial: str | None = None
    max_turns: int | None = None
