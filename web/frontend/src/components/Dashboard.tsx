import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { listDevices, listProjects, listRuns } from "../api";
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

function formatDuration(totalS: number): string {
  const m = Math.floor(totalS / 60);
  const s = Math.round(totalS % 60);
  if (m === 0) return `${s}s`;
  if (m < 60) return `${m}m ${s.toString().padStart(2, "0")}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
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
  const queued = run.status === "queued";
  return (
    <Link to={`/app/runs/${run.run_id}`} className="active-now-card">
      {run.serial && !queued ? <ActiveNowThumb serial={run.serial} /> : <div className="active-now-thumb" />}
      <div className="active-now-body">
        <div className="active-now-goal">{run.goal}</div>
        <div className="active-now-meta">
          {project ? project.name : "Quick run"} · started {new Date(run.started_at * 1000).toLocaleTimeString()}
        </div>
      </div>
      {queued ? (
        <Badge tone="neutral" dot>
          {run.queue_position != null ? `queued · ${run.queue_position} ahead` : "queued"}
        </Badge>
      ) : (
        <Badge tone="accent" dot>
          running
        </Badge>
      )}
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
          {project.workflows.length === 1 ? project.workflows[0].goal : `${project.workflows.length} workflows`}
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
  const [devices, setDevices] = useState<string[]>([]);

  const refresh = useCallback(() => {
    listProjects().then(setProjects).catch(() => {});
    listRuns().then(setRuns).catch(() => {});
    listDevices().then(setDevices).catch(() => setDevices([]));
  }, []);

  useEffect(() => {
    refresh();
    const interval = setInterval(refresh, 5000);
    return () => clearInterval(interval);
  }, [refresh]);

  const live = runs.filter((r) => r.status === "running" || r.status === "queued");
  const finished = runs.filter((r) => r.status === "finished");
  const recent = finished.slice(0, 5);
  const projectById = new Map(projects.map((p) => [p.id, p]));

  return (
    <>
      <div className="page-header">
        <div>
          <h1 className="page-title">Projects</h1>
          <p className="page-subtitle">An app plus everything the agent should know about it: your design rules, test credentials and goal workflows.</p>
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: "var(--space-md)" }}>
          <span className={`device-chip ${devices.length > 0 ? "device-chip--online" : "device-chip--offline"}`}>
            <span className="verdict-dot" />
            {devices.length > 0
              ? `${devices.length} device${devices.length === 1 ? "" : "s"} attached`
              : "no device attached"}
          </span>
          <Link to="/app/projects/new" className="u-btn u-btn--primary u-btn--md">
            New project
          </Link>
        </div>
      </div>

      {live.length > 0 && (
        <div className="active-now-strip">
          <p className="section-eyebrow">Active now</p>
          {live.map((run) => (
            <ActiveNowCard
              key={run.run_id}
              run={run}
              project={run.project_id ? projectById.get(run.project_id) : undefined}
            />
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
          {finished.length > 5 && (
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
                <Link to={`/app/runs/${run.run_id}`} className="run-item-main run-item-link">
                  <VerdictBadge status={run.status} verdict={run.verdict} />
                  <span className="run-goal" title={run.goal}>
                    {run.goal}
                  </span>
                </Link>
                <div className="run-item-meta">
                  {run.finished_at != null && (
                    <span className="mono">{formatDuration(run.finished_at - run.started_at)}</span>
                  )}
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
