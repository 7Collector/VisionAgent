from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from visionagent.audit.models import DesignRule
from visionagent.core.models import Finding, Verdict

# A Project is a standing testing effort against one app: shared app package,
# device, and credentials, holding one or more Workflows -- named missions
# ("Checkout", "Onboarding", "Search") that each carry their own goal,
# standing instructions, and accumulated cross-session memory. Sessions are
# still bounded (see core/session.py's guards) -- a Workflow is what lets many
# of them add up to something instead of each starting from zero. Stored as
# one JSON file per project under settings.projects_dir, mirroring how runs/
# is a directory-per-run; see reporting/trace.py for the analogous pattern.


class ProjectNotFoundError(RuntimeError):
    pass


class WorkflowNotFoundError(RuntimeError):
    pass


class Credential(BaseModel):
    key: str
    value: str


class PlanStep(BaseModel):
    description: str
    status: Literal["pending", "active", "done", "blocked"] = "pending"


class RunRecord(BaseModel):
    """What one session contributed to a workflow's memory -- enough for the
    next session's brief to pick up where this one left off, without
    replaying the full trace."""

    run_id: str
    started_at: float
    verdict: Verdict
    summary: str
    findings: list[Finding] = []
    notes: list[str] = []
    plan: list[PlanStep] = []


class Workflow(BaseModel):
    """A single named mission within a Project -- its own goal, standing
    instructions, and capped run memory. Shares the parent Project's app,
    device, and credentials."""

    id: str
    name: str
    goal: str
    instructions: str = ""
    memory: list[RunRecord] = []
    created_at: float
    updated_at: float


class Project(BaseModel):
    id: str
    name: str
    app_package: str = ""
    credentials: list[Credential] = []
    device_serial: str | None = None
    max_turns: int | None = None
    created_at: float
    updated_at: float
    workflows: list[Workflow] = []
    # Audit configuration (`visionagent audit --project`): team design rules,
    # merged over the built-in rules by id, and extra labels the explorer must
    # never tap on top of AuditConfig's defaults.
    design_rules: list[DesignRule] = []
    avoid_labels: list[str] = []


# How many past sessions' RunRecords are kept per workflow -- and therefore
# how many show up in a brief. Older ones are dropped rather than summarized
# further, so the brief stays bounded no matter how long a mission runs.
_MEMORY_CAP = 10


class ProjectStore:
    """JSON-file CRUD for Projects, one `<projects_dir>/<id>.json` per
    project. No database -- consistent with runs/ already being the
    machine-readable source of truth on disk for this tool."""

    def __init__(self, projects_dir: str | Path) -> None:
        self.projects_dir = Path(projects_dir)

    def _path(self, project_id: str) -> Path:
        return self.projects_dir / f"{project_id}.json"

    def _save(self, project: Project) -> None:
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        self._path(project.id).write_text(project.model_dump_json(indent=2))

    @staticmethod
    def _migrate_legacy(raw: dict[str, object]) -> dict[str, object]:
        """Pre-Workflow projects kept a single goal/instructions/memory
        directly on the project. Folds those into one "Main" workflow so an
        existing projects/*.json on disk keeps working after this upgrade --
        one-time, and the migrated shape is written straight back to disk so
        subsequent loads skip this branch entirely."""
        now = raw.get("updated_at", time.time())
        workflow: dict[str, object] = {
            "id": uuid.uuid4().hex[:12],
            "name": "Main",
            "goal": raw.pop("long_term_goal", ""),
            "instructions": raw.pop("instructions", ""),
            "memory": raw.pop("memory", []),
            "created_at": raw.get("created_at", now),
            "updated_at": now,
        }
        raw["workflows"] = [workflow]
        return raw

    def _load(self, path: Path) -> Project:
        raw = json.loads(path.read_text())
        if "workflows" not in raw:
            raw = self._migrate_legacy(raw)
            path.write_text(json.dumps(raw, indent=2))
        return Project.model_validate(raw)

    def list(self) -> list[Project]:
        if not self.projects_dir.is_dir():
            return []
        projects = [self._load(p) for p in self.projects_dir.glob("*.json")]
        return sorted(projects, key=lambda p: p.updated_at, reverse=True)

    def get(self, project_id: str) -> Project:
        path = self._path(project_id)
        if not path.is_file():
            raise ProjectNotFoundError(project_id)
        return self._load(path)

    def get_workflow(self, project_id: str, workflow_id: str) -> tuple[Project, Workflow]:
        project = self.get(project_id)
        for workflow in project.workflows:
            if workflow.id == workflow_id:
                return project, workflow
        raise WorkflowNotFoundError(workflow_id)

    def create(
        self,
        *,
        name: str,
        workflow_name: str = "Main",
        workflow_goal: str,
        workflow_instructions: str = "",
        app_package: str = "",
        credentials: list[Credential] | None = None,
        device_serial: str | None = None,
        max_turns: int | None = None,
    ) -> Project:
        now = time.time()
        workflow = Workflow(
            id=uuid.uuid4().hex[:12],
            name=workflow_name,
            goal=workflow_goal,
            instructions=workflow_instructions,
            created_at=now,
            updated_at=now,
        )
        project = Project(
            id=uuid.uuid4().hex[:12],
            name=name,
            app_package=app_package,
            credentials=credentials or [],
            device_serial=device_serial,
            max_turns=max_turns,
            created_at=now,
            updated_at=now,
            workflows=[workflow],
        )
        self._save(project)
        return project

    def update(self, project_id: str, **fields: object) -> Project:
        project = self.get(project_id)
        updated = project.model_copy(update={**fields, "updated_at": time.time()})
        self._save(updated)
        return updated

    def delete(self, project_id: str) -> None:
        path = self._path(project_id)
        if not path.is_file():
            raise ProjectNotFoundError(project_id)
        path.unlink()

    def add_workflow(self, project_id: str, *, name: str, goal: str, instructions: str = "") -> Project:
        project = self.get(project_id)
        now = time.time()
        workflow = Workflow(
            id=uuid.uuid4().hex[:12], name=name, goal=goal, instructions=instructions, created_at=now, updated_at=now
        )
        updated = project.model_copy(update={"workflows": [*project.workflows, workflow], "updated_at": now})
        self._save(updated)
        return updated

    def _replace_workflow(self, project_id: str, workflow_id: str, transform: Callable[[Workflow], Workflow]) -> Project:
        project = self.get(project_id)
        found = False
        workflows = []
        for workflow in project.workflows:
            if workflow.id == workflow_id:
                found = True
                workflow = transform(workflow)
            workflows.append(workflow)
        if not found:
            raise WorkflowNotFoundError(workflow_id)
        updated = project.model_copy(update={"workflows": workflows, "updated_at": time.time()})
        self._save(updated)
        return updated

    def update_workflow(self, project_id: str, workflow_id: str, **fields: object) -> Project:
        now = time.time()
        return self._replace_workflow(
            project_id, workflow_id, lambda wf: wf.model_copy(update={**fields, "updated_at": now})
        )

    def delete_workflow(self, project_id: str, workflow_id: str) -> Project:
        project = self.get(project_id)
        workflows = [wf for wf in project.workflows if wf.id != workflow_id]
        if len(workflows) == len(project.workflows):
            raise WorkflowNotFoundError(workflow_id)
        updated = project.model_copy(update={"workflows": workflows, "updated_at": time.time()})
        self._save(updated)
        return updated

    def append_run_record(self, project_id: str, workflow_id: str, record: RunRecord) -> Project:
        def _append(wf: Workflow) -> Workflow:
            memory = [*wf.memory, record][-_MEMORY_CAP:]
            return wf.model_copy(update={"memory": memory, "updated_at": time.time()})

        return self._replace_workflow(project_id, workflow_id, _append)


def render_brief(project: Project, workflow: Workflow) -> str:
    """The context block injected ahead of the per-session goal (see
    llm/gemini.py's send_goal `brief` param). Sections with nothing to
    say are omitted so a fresh workflow's first session gets a short prompt."""

    sections = [f"MISSION: {workflow.goal}"]

    if workflow.instructions.strip():
        sections.append(f"STANDING INSTRUCTIONS:\n  {workflow.instructions.strip()}")

    if project.credentials:
        cred_lines = "\n".join(f"  {c.key}: {c.value}" for c in project.credentials)
        sections.append(f"CREDENTIALS:\n{cred_lines}")

    if workflow.memory:
        session_lines = []
        for i, record in enumerate(workflow.memory, start=1):
            lines = [f"  - [session {i}, {record.verdict.value}] {record.summary}"]
            if record.notes:
                lines.append(f"    notes: {'; '.join(record.notes)}")
            if record.findings:
                open_findings = "; ".join(f.summary for f in record.findings)
                lines.append(f"    open findings: {open_findings}")
            session_lines.append("\n".join(lines))
        sections.append("WHAT PREVIOUS SESSIONS ESTABLISHED:\n" + "\n".join(session_lines))

        latest_plan = workflow.memory[-1].plan
        if latest_plan:
            plan_lines = "\n".join(f"  - [{step.status}] {step.description}" for step in latest_plan)
            sections.append(f"CARRIED-OVER PLAN:\n{plan_lines}")

    return "\n\n".join(sections)
