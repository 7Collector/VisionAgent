from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from visionagent.audit.models import DesignRule
from visionagent.core.diagnostics import DeviceCondition
from visionagent.core.projects import Credential


class StartRunRequest(BaseModel):
    # Required unless project_id resolves to a project with at least one
    # workflow, in which case that workflow's goal is used -- see
    # RunManager.start's effective_goal.
    goal: str | None = None
    device: str | None = None
    app: str | None = None
    max_turns: int | None = None
    model: str | None = None
    project_id: str | None = None
    # Required if project_id is given and the project has more than one
    # workflow; defaults to the project's first workflow otherwise.
    workflow_id: str | None = None


class StartRunResponse(BaseModel):
    run_id: str
    # "queued" when another run already owns the target device -- the
    # frontend can still open the run's event stream immediately either way,
    # since its RunEventBus exists from the moment it's queued.
    status: Literal["running", "queued"] = "running"
    queue_position: int | None = None


class SendMessageRequest(BaseModel):
    text: str


class RunSummary(BaseModel):
    run_id: str
    project_id: str | None = None
    workflow_id: str | None = None
    goal: str
    status: str  # "running" | "queued" | "finished"
    verdict: str | None = None
    started_at: float
    finished_at: float | None = None
    queue_position: int | None = None
    serial: str | None = None


class ProjectCreateRequest(BaseModel):
    name: str
    workflow_name: str = "Main"
    workflow_goal: str
    workflow_instructions: str = ""
    app_package: str = ""
    credentials: list[Credential] = []
    device_serial: str | None = None
    max_turns: int | None = None


class ProjectUpdateRequest(BaseModel):
    name: str | None = None
    app_package: str | None = None
    credentials: list[Credential] | None = None
    device_serial: str | None = None
    max_turns: int | None = None
    design_rules: list[DesignRule] | None = None
    avoid_labels: list[str] | None = None


class WorkflowCreateRequest(BaseModel):
    name: str
    goal: str
    instructions: str = ""


class WorkflowUpdateRequest(BaseModel):
    name: str | None = None
    goal: str | None = None
    instructions: str | None = None


class StartAuditRequest(BaseModel):
    app: str | None = None
    device: str | None = None
    project_id: str | None = None
    conditions: list[DeviceCondition] = [DeviceCondition.DEFAULT]
    judge_model: str | None = None  # None = server default, "" = model review off
    navigator_model: str | None = None
    max_actions: int | None = None
    max_screens: int | None = None
    max_minutes: float | None = None
    allow_state_changes: bool = False
    use_probe: bool = True
