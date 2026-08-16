from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from visionagent.core.models import Finding, Verdict

# A Project is a standing testing effort: a long-term goal, the app under
# test, standing instructions, credentials, and the accumulated memory of
# every session run against it. Sessions are still bounded (see
# core/session.py's guards) -- a Project is what lets many of them add up to
# something instead of each starting from zero. Stored as one JSON file per
# project under settings.projects_dir, mirroring how runs/ is a
# directory-per-run; see reporting/trace.py for the analogous pattern.


class ProjectNotFoundError(RuntimeError):
    pass


class Credential(BaseModel):
    key: str
    value: str


class PlanStep(BaseModel):
    description: str
    status: Literal["pending", "active", "done", "blocked"] = "pending"


class RunRecord(BaseModel):
    """What one session contributed to the project's memory -- enough for the
    next session's brief to pick up where this one left off, without
    replaying the full trace."""

    run_id: str
    started_at: float
    verdict: Verdict
    summary: str
    findings: list[Finding] = []
    notes: list[str] = []
    plan: list[PlanStep] = []


class Project(BaseModel):
    id: str
    name: str
    long_term_goal: str
    app_package: str = ""
    instructions: str = ""
    credentials: list[Credential] = []
    device_serial: str | None = None
    max_turns: int | None = None
    created_at: float
    updated_at: float
    memory: list[RunRecord] = []


# How many past sessions' RunRecords are kept -- and therefore how many show
# up in the brief. Older ones are dropped rather than summarized further, so
# the brief stays bounded without a second compaction pass.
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

    def list(self) -> list[Project]:
        if not self.projects_dir.is_dir():
            return []
        projects = [Project.model_validate_json(p.read_text()) for p in self.projects_dir.glob("*.json")]
        return sorted(projects, key=lambda p: p.updated_at, reverse=True)

    def get(self, project_id: str) -> Project:
        path = self._path(project_id)
        if not path.is_file():
            raise ProjectNotFoundError(project_id)
        return Project.model_validate_json(path.read_text())

    def create(
        self,
        *,
        name: str,
        long_term_goal: str,
        app_package: str = "",
        instructions: str = "",
        credentials: list[Credential] | None = None,
        device_serial: str | None = None,
        max_turns: int | None = None,
    ) -> Project:
        now = time.time()
        project = Project(
            id=uuid.uuid4().hex[:12],
            name=name,
            long_term_goal=long_term_goal,
            app_package=app_package,
            instructions=instructions,
            credentials=credentials or [],
            device_serial=device_serial,
            max_turns=max_turns,
            created_at=now,
            updated_at=now,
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

    def append_run_record(self, project_id: str, record: RunRecord) -> Project:
        project = self.get(project_id)
        memory = [*project.memory, record][-_MEMORY_CAP:]
        updated = project.model_copy(update={"memory": memory, "updated_at": time.time()})
        self._save(updated)
        return updated


def render_brief(project: Project) -> str:
    """The context block injected ahead of the per-session goal (see
    llm/gemini_live.py's send_goal `brief` param). Sections with nothing to
    say are omitted so a fresh project's first session gets a short prompt."""

    sections = [f"MISSION: {project.long_term_goal}"]

    if project.instructions.strip():
        sections.append(f"STANDING INSTRUCTIONS:\n  {project.instructions.strip()}")

    if project.credentials:
        cred_lines = "\n".join(f"  {c.key}: {c.value}" for c in project.credentials)
        sections.append(f"CREDENTIALS:\n{cred_lines}")

    if project.memory:
        session_lines = []
        for i, record in enumerate(project.memory, start=1):
            lines = [f"  - [session {i}, {record.verdict.value}] {record.summary}"]
            if record.notes:
                lines.append(f"    notes: {'; '.join(record.notes)}")
            if record.findings:
                open_findings = "; ".join(f.summary for f in record.findings)
                lines.append(f"    open findings: {open_findings}")
            session_lines.append("\n".join(lines))
        sections.append("WHAT PREVIOUS SESSIONS ESTABLISHED:\n" + "\n".join(session_lines))

        latest_plan = project.memory[-1].plan
        if latest_plan:
            plan_lines = "\n".join(f"  - [{step.status}] {step.description}" for step in latest_plan)
            sections.append(f"CARRIED-OVER PLAN:\n{plan_lines}")

    return "\n\n".join(sections)
