import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { listProjects, listRuns } from "../api";
import { useLiveVideo } from "../hooks/useLiveVideo";
import type { Project, RunSummary } from "../types";
import { Badge, Card } from "../umbra";

function VerdictBadge({ status, verdict }: { status: string; verdict: string | null }) {
  const label = status === "finished" ? (verdict ?? "unknown") : status;
  return (
    <span className={`verdict-badge verdict-${label}`}>
      <span className="verdict-dot" />
      {label}
    </span>
  );
}

function ActiveNowThumb({ serial }: { serial: string }) {
  const { frameUrl } = useLiveVideo(serial);
  return frameUrl ? (
    <img className="active-now-thumb" src={frameUrl} alt="" />
  ) : (
    <div className="active-now-thumb" />
  );
}

function ActiveNowCard({ run, project }: { run: RunSummary; project: Project | undefined }) {
  return (
    <Link to={`/app/runs/${run.run_id}`} className="active-now-card">
      {run.serial ? <ActiveNowThumb serial={run.serial} /> : <div className="active-now-thumb" />}
      <div className="active-now-body">
        <div className="active-now-goal">{run.goal}</div>
        <div className="active-now-meta">
          {project ? project.name : "Quick run"} · started {new Date(run.started_at * 1000).toLocaleTimeString()}
        </div>
      </div>
      <Badge tone="accent" dot>
        running
      </Badge>
    </Link>
  );
}

function ProjectCard({ project, runs }: { project: Project; runs: RunSummary[] }) {
  const latest = runs.find((r) => r.project_id === project.id);
  const sessionCount = project.workflows.reduce((n, w) => n + w.memory.length, 0);
  return (
    <Link to={`/app/projects/${project.id}`} className="project-card">
      <Card interactive>
        <div className="project-card-title">{project.name}</div>
        <div className="project-card-mission">
          {project.workflows.length === 1
            ? project.workflows[0].goal
            : `${project.workflows.length} workflows`}
        </div>
        <div className="project-card-meta">
          <span>
            {sessionCount} session{sessionCount === 1 ? "" : "s"}
          </span>
          {latest ? <VerdictBadge status={latest.status} verdict={latest.verdict} /> : <span>Never run</span>}
        </div>
      </Card>
    </Link>
  );
}

export function Dashboard() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [runs, setRuns] = useState<RunSummary[]>([]);

  const refresh = useCallback(() => {
    listProjects().then(setProjects).catch(() => {});
    listRuns().then(setRuns).catch(() => {});
  }, []);

  useEffect(() => {
    refresh();
    const interval = setInterval(refresh, 5000);
    return () => clearInterval(interval);
  }, [refresh]);

  const active = runs.filter((r) => r.status === "running");
  const recent = runs.filter((r) => r.status === "finished").slice(0, 3);
  const projectById = new Map(projects.map((p) => [p.id, p]));

  return (
    <>
      <div className="page-header">
        <div>
          <h1 className="page-title">Projects</h1>
          <p className="page-subtitle">Standing missions the agent works across many sessions.</p>
        </div>
        <Link to="/app/projects/new" className="u-btn u-btn--primary u-btn--md">
          New project
        </Link>
      </div>

      {active.length > 0 && (
        <div className="active-now-strip">
          <p className="section-eyebrow">Active now</p>
          {active.map((run) => (
            <ActiveNowCard key={run.run_id} run={run} project={run.project_id ? projectById.get(run.project_id) : undefined} />
          ))}
        </div>
      )}

      {projects.length === 0 ? (
        <div className="empty-state">
          <p>No projects yet. A project is a long-term goal the agent keeps making progress on, run after run.</p>
          <Link to="/app/projects/new" className="u-btn u-btn--primary u-btn--md">
            Create your first project
          </Link>
        </div>
      ) : (
        <div className="project-grid">
          {projects.map((p) => (
            <ProjectCard key={p.id} project={p} runs={runs} />
          ))}
        </div>
      )}

      <div>
        <div className="page-header" style={{ marginBottom: "var(--space-md)" }}>
          <p className="section-eyebrow" style={{ margin: 0 }}>
            Recent runs
          </p>
          {runs.filter((r) => r.status === "finished").length > 3 && (
            <Link to="/app/runs" className="breadcrumb" style={{ margin: 0 }}>
              View all →
            </Link>
          )}
        </div>
        {recent.length === 0 ? (
          <p className="page-subtitle">No runs yet.</p>
        ) : (
          <ul className="run-list">
            {recent.map((run) => (
              <li key={run.run_id} className="run-item">
                <div className="run-item-main">
                  <VerdictBadge status={run.status} verdict={run.verdict} />
                  <span className="run-goal" title={run.goal}>
                    {run.goal}
                  </span>
                </div>
                <div className="run-item-meta">
                  <span className="mono">{new Date(run.started_at * 1000).toLocaleString()}</span>
                  <a href={`/runs/${run.run_id}/report.html`} target="_blank" rel="noreferrer">
                    Report ↗
                  </a>
                </div>
              </li>
            ))}
          </ul>
        )}
      </div>
    </>
  );
}
