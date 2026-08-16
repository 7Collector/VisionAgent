import { useCallback, useEffect, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ApiError, listDevices, listProjects, listRuns, startRun } from "../api";
import type { Project, RunSummary } from "../types";

function VerdictBadge({ status, verdict }: { status: string; verdict: string | null }) {
  const label = status === "running" ? "running" : (verdict ?? "unknown");
  return (
    <span className={`verdict-badge verdict-${label}`}>
      <span className="verdict-dot" />
      {label}
    </span>
  );
}

function ProjectCard({ project, runs }: { project: Project; runs: RunSummary[] }) {
  const latest = runs.find((r) => r.project_id === project.id);
  return (
    <Link to={`/app/projects/${project.id}`} className="card project-card">
      <div className="project-card-title">{project.name}</div>
      <div className="project-card-mission">{project.long_term_goal}</div>
      <div className="project-card-meta">
        <span>{project.memory.length} session{project.memory.length === 1 ? "" : "s"}</span>
        {latest ? (
          <VerdictBadge status={latest.status} verdict={latest.verdict} />
        ) : (
          <span>Never run</span>
        )}
      </div>
    </Link>
  );
}

export function Dashboard() {
  const navigate = useNavigate();
  const [projects, setProjects] = useState<Project[]>([]);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [devices, setDevices] = useState<string[]>([]);
  const [selectedDevice, setSelectedDevice] = useState<string | null>(null);
  const [quickGoal, setQuickGoal] = useState("");
  const [quickApp, setQuickApp] = useState("");
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(() => {
    listProjects().then(setProjects).catch(() => {});
    listRuns().then(setRuns).catch(() => {});
  }, []);

  useEffect(() => {
    refresh();
    listDevices()
      .then((list) => {
        setDevices(list);
        setSelectedDevice((current) => current ?? list[0] ?? null);
      })
      .catch(() => setDevices([]));
  }, [refresh]);

  const handleQuickRun = async (e: FormEvent) => {
    e.preventDefault();
    if (!quickGoal.trim()) return;
    setStarting(true);
    setError(null);
    try {
      const response = await startRun({ goal: quickGoal.trim(), device: selectedDevice, app: quickApp.trim() || null });
      navigate(`/app/runs/${response.run_id}`);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to start run");
      setStarting(false);
    }
  };

  return (
    <>
      <div className="page-header">
        <div>
          <h1 className="page-title">Projects</h1>
          <p className="page-subtitle">Standing missions the agent works across many sessions.</p>
        </div>
        <Link to="/app/projects/new" className="btn btn-primary">
          New project
        </Link>
      </div>

      {projects.length === 0 ? (
        <div className="empty-state">
          <p>No projects yet. A project is a long-term goal the agent keeps making progress on, run after run.</p>
          <Link to="/app/projects/new" className="btn btn-primary">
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

      <div className="card quick-run-card">
        <div className="card-title">Quick run</div>
        <p className="field-hint">A one-off run with no project attached, for a short-lived goal.</p>
        <form className="form-grid" onSubmit={handleQuickRun}>
          <div className="field">
            <label className="field-label" htmlFor="qr-goal">
              Goal
            </label>
            <textarea
              id="qr-goal"
              rows={3}
              placeholder="e.g. log in and verify the profile screen shows the right email"
              value={quickGoal}
              onChange={(e) => setQuickGoal(e.target.value)}
            />
          </div>
          <div className="field">
            <label className="field-label" htmlFor="qr-device">
              Device
            </label>
            <select id="qr-device" value={selectedDevice ?? ""} onChange={(e) => setSelectedDevice(e.target.value)}>
              <option value="" disabled>
                {devices.length ? "Select a device" : "No devices attached"}
              </option>
              {devices.map((d) => (
                <option key={d} value={d}>
                  {d}
                </option>
              ))}
            </select>
          </div>
          <div className="field">
            <label className="field-label" htmlFor="qr-app">
              App package (optional)
            </label>
            <input
              id="qr-app"
              type="text"
              placeholder="com.example.app"
              value={quickApp}
              onChange={(e) => setQuickApp(e.target.value)}
            />
          </div>
          <div className="form-actions">
            <button type="submit" className="btn btn-secondary" disabled={starting || !selectedDevice || !quickGoal.trim()}>
              {starting ? "Starting…" : "Start run"}
            </button>
            {error && <p className="form-error">{error}</p>}
          </div>
        </form>
      </div>

      <div>
        <div className="card-title">Recent runs</div>
        {runs.length === 0 ? (
          <p className="field-hint">No runs yet.</p>
        ) : (
          <ul className="run-list">
            {runs.slice(0, 10).map((run) => (
              <li key={run.run_id} className="run-item">
                <div className="run-item-main">
                  <VerdictBadge status={run.status} verdict={run.verdict} />
                  <span className="run-goal" title={run.goal}>
                    {run.goal}
                  </span>
                </div>
                <div className="run-item-meta">
                  <span>{new Date(run.started_at * 1000).toLocaleString()}</span>
                  {run.status === "running" ? (
                    <Link to={`/app/runs/${run.run_id}`}>Watch live ↗</Link>
                  ) : (
                    <a href={`/runs/${run.run_id}/report.html`} target="_blank" rel="noreferrer">
                      Report ↗
                    </a>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}
      </div>
    </>
  );
}
