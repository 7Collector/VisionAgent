import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { ApiError, deleteProject, getProject, listProjectRuns, startRun, updateProject } from "../api";
import type { Project, RunSummary } from "../types";
import { MemoryPanel } from "./MemoryPanel";
import { ProjectForm, type ProjectFormValues } from "./ProjectForm";

export function ProjectDetail() {
  const { projectId } = useParams<{ projectId: string }>();
  const navigate = useNavigate();
  const [project, setProject] = useState<Project | null>(null);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [saving, setSaving] = useState(false);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notFound, setNotFound] = useState(false);

  const refresh = useCallback(() => {
    if (!projectId) return;
    getProject(projectId)
      .then(setProject)
      .catch(() => setNotFound(true));
    listProjectRuns(projectId)
      .then(setRuns)
      .catch(() => {});
  }, [projectId]);

  useEffect(refresh, [refresh]);

  const activeRun = runs.find((r) => r.status === "running");

  const handleSave = async (values: ProjectFormValues) => {
    if (!projectId) return;
    setSaving(true);
    setError(null);
    try {
      const updated = await updateProject(projectId, values);
      setProject(updated);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to save project");
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!projectId) return;
    if (!window.confirm("Delete this project? Its mission memory will be lost. Past runs stay on disk.")) return;
    await deleteProject(projectId);
    navigate("/app");
  };

  const handleStartSession = async () => {
    if (!projectId) return;
    setStarting(true);
    setError(null);
    try {
      const response = await startRun({ project_id: projectId });
      navigate(`/app/runs/${response.run_id}`);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to start run");
      setStarting(false);
    }
  };

  if (notFound) {
    return (
      <div className="empty-state">
        <p>Project not found.</p>
        <Link to="/app" className="btn btn-secondary">
          Back to projects
        </Link>
      </div>
    );
  }

  if (!project) {
    return <p className="field-hint">Loading…</p>;
  }

  return (
    <>
      <div className="page-header">
        <div>
          <Link to="/app" className="breadcrumb">
            ← Projects
          </Link>
          <h1 className="page-title">{project.name}</h1>
          <p className="page-subtitle">{project.memory.length} session{project.memory.length === 1 ? "" : "s"} so far</p>
        </div>
        {activeRun ? (
          <Link to={`/app/runs/${activeRun.run_id}`} className="btn btn-primary">
            Watch run in progress ↗
          </Link>
        ) : (
          <button className="btn btn-primary" onClick={handleStartSession} disabled={starting}>
            {starting ? "Starting…" : "Start session"}
          </button>
        )}
      </div>

      <div className="project-detail-layout">
        <div className="project-detail-main">
          <ProjectForm
            initial={project}
            submitLabel="Save changes"
            submitting={saving}
            error={error}
            onSubmit={handleSave}
            secondaryAction={{ label: "Delete project", onClick: handleDelete, danger: true }}
          />
        </div>

        <div className="project-detail-side">
          <MemoryPanel memory={project.memory} />

          <div className="card">
            <div className="card-title">Run history</div>
            {runs.length === 0 ? (
              <p className="field-hint">No runs yet.</p>
            ) : (
              <ul className="run-list">
                {runs.map((run) => (
                  <li key={run.run_id} className="run-item">
                    <div className="run-item-main">
                      <span className={`verdict-badge verdict-${run.status === "running" ? "running" : run.verdict}`}>
                        <span className="verdict-dot" />
                        {run.status === "running" ? "running" : run.verdict}
                      </span>
                    </div>
                    <div className="run-item-meta">
                      <span>{new Date(run.started_at * 1000).toLocaleDateString()}</span>
                      <Link to={`/app/runs/${run.run_id}`}>View →</Link>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      </div>
    </>
  );
}
