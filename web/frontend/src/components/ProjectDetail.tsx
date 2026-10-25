import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import {
  ApiError,
  createWorkflow,
  deleteProject,
  deleteWorkflow,
  getProject,
  listModels,
  listWorkflowRuns,
  startRun,
  updateProject,
  updateWorkflow,
} from "../api";
import type { Project, RunSummary, Workflow } from "../types";
import { Dialog, Select } from "../umbra";
import { MemoryPanel } from "./MemoryPanel";
import { ProjectForm, type ProjectFormValues } from "./ProjectForm";
import { WorkflowForm, type WorkflowFormValues } from "./WorkflowForm";
import { WorkflowTabs } from "./WorkflowTabs";

export function ProjectDetail() {
  const { projectId } = useParams<{ projectId: string }>();
  const [searchParams, setSearchParams] = useSearchParams();
  const navigate = useNavigate();
  const [project, setProject] = useState<Project | null>(null);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [models, setModels] = useState<{ id: string; provider: string }[]>([]);
  const [model, setModel] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notFound, setNotFound] = useState(false);
  const [addingWorkflow, setAddingWorkflow] = useState(false);

  const activeWorkflowId = searchParams.get("workflow") ?? project?.workflows[0]?.id ?? "";
  const activeWorkflow: Workflow | undefined = project?.workflows.find((w) => w.id === activeWorkflowId);

  const refreshProject = useCallback(() => {
    if (!projectId) return;
    getProject(projectId)
      .then((p) => {
        setProject(p);
        if (!searchParams.get("workflow") && p.workflows[0]) {
          setSearchParams({ workflow: p.workflows[0].id }, { replace: true });
        }
      })
      .catch(() => setNotFound(true));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId]);

  useEffect(refreshProject, [refreshProject]);

  useEffect(() => {
    listModels()
      .then((list) => {
        setModels(list);
        setModel((current) => current ?? list[0]?.id ?? null);
      })
      .catch(() => setModels([]));
  }, []);

  useEffect(() => {
    if (!projectId || !activeWorkflowId) return;
    listWorkflowRuns(projectId, activeWorkflowId)
      .then(setRuns)
      .catch(() => {});
  }, [projectId, activeWorkflowId]);

  const activeRun = runs.find((r) => r.status === "running" || r.status === "queued");

  const handleSelectWorkflow = (id: string) => setSearchParams({ workflow: id });

  const handleSaveProject = async (values: ProjectFormValues) => {
    if (!projectId) return;
    setSaving(true);
    setError(null);
    try {
      setProject(await updateProject(projectId, values));
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to save project");
    } finally {
      setSaving(false);
    }
  };

  const handleSaveWorkflow = async (values: WorkflowFormValues) => {
    if (!projectId || !activeWorkflow) return;
    setSaving(true);
    setError(null);
    try {
      setProject(await updateWorkflow(projectId, activeWorkflow.id, values));
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to save workflow");
    } finally {
      setSaving(false);
    }
  };

  const handleAddWorkflow = async (values: WorkflowFormValues) => {
    if (!projectId) return;
    setSaving(true);
    setError(null);
    try {
      const updated = await createWorkflow(projectId, values);
      setProject(updated);
      const created = updated.workflows[updated.workflows.length - 1];
      setSearchParams({ workflow: created.id });
      setAddingWorkflow(false);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to add workflow");
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteWorkflow = async () => {
    if (!projectId || !activeWorkflow || !project) return;
    if (project.workflows.length <= 1) return;
    if (!window.confirm(`Delete workflow "${activeWorkflow.name}"? Its memory will be lost.`)) return;
    const updated = await deleteWorkflow(projectId, activeWorkflow.id).then(() => getProject(projectId));
    setProject(updated);
    setSearchParams({ workflow: updated.workflows[0].id });
  };

  const handleDeleteProject = async () => {
    if (!projectId) return;
    if (!window.confirm("Delete this project? All of its workflows and mission memory will be lost. Past runs stay on disk.")) return;
    await deleteProject(projectId);
    navigate("/app");
  };

  const handleStartSession = async () => {
    if (!projectId || !activeWorkflow) return;
    setStarting(true);
    setError(null);
    try {
      const response = await startRun({ project_id: projectId, workflow_id: activeWorkflow.id, model });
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
        <Link to="/app" className="u-btn u-btn--secondary u-btn--md">
          Back to projects
        </Link>
      </div>
    );
  }

  if (!project) {
    return <p className="u-hint">Loading…</p>;
  }

  const sessionCount = activeWorkflow?.memory.length ?? 0;

  return (
    <>
      <div className="page-header">
        <div>
          <Link to="/app" className="breadcrumb">
            ← Projects
          </Link>
          <h1 className="page-title">{project.name}</h1>
          <p className="page-subtitle">
            {sessionCount} session{sessionCount === 1 ? "" : "s"} on this workflow
          </p>
        </div>
        {activeRun ? (
          <Link to={`/app/runs/${activeRun.run_id}`} className="u-btn u-btn--primary u-btn--md">
            {activeRun.status === "queued" ? "View queued run" : "Watch run in progress"} ↗
          </Link>
        ) : (
          <div style={{ display: "flex", gap: "12px", alignItems: "flex-end" }}>
            <Select
              label="Model"
              value={model ?? ""}
              onChange={(e) => setModel(e.target.value)}
              options={models.map((m) => ({ value: m.id, label: m.id }))}
            />
            <button
              className="u-btn u-btn--primary u-btn--md"
              onClick={handleStartSession}
              disabled={starting || !activeWorkflow}
            >
              {starting ? "Starting…" : "Start session"}
            </button>
          </div>
        )}
      </div>

      <WorkflowTabs
        workflows={project.workflows}
        activeId={activeWorkflowId}
        onSelect={handleSelectWorkflow}
        onAdd={() => setAddingWorkflow(true)}
      />

      <div className="project-detail-layout">
        <div className="project-detail-main">
          {activeWorkflow && (
            <div style={{ marginBottom: "var(--space-lg)" }}>
              <WorkflowForm
                key={activeWorkflow.id}
                initial={activeWorkflow}
                submitLabel="Save workflow"
                submitting={saving}
                error={error}
                onSubmit={handleSaveWorkflow}
                secondaryAction={
                  project.workflows.length > 1
                    ? { label: "Delete workflow", onClick: handleDeleteWorkflow, danger: true }
                    : undefined
                }
              />
            </div>
          )}
          <ProjectForm
            initial={project}
            submitLabel="Save project settings"
            submitting={saving}
            onSubmit={handleSaveProject}
            secondaryAction={{ label: "Delete project", onClick: handleDeleteProject, danger: true }}
          />
        </div>

        <div className="project-detail-side">
          <MemoryPanel memory={activeWorkflow?.memory ?? []} />

          <div className="u-card">
            <div className="u-card__eyebrow">Run history</div>
            {runs.length === 0 ? (
              <p className="u-hint">No runs yet.</p>
            ) : (
              <ul className="run-list">
                {runs.map((run) => (
                  <li key={run.run_id} className="run-item">
                    <div className="run-item-main">
                      <span
                        className={`verdict-badge verdict-${run.status === "finished" ? run.verdict : run.status}`}
                      >
                        <span className="verdict-dot" />
                        {run.status === "finished" ? run.verdict : run.status}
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

      {addingWorkflow && (
        <Dialog title="Add workflow" onClose={() => setAddingWorkflow(false)}>
          <WorkflowForm submitLabel="Add workflow" submitting={saving} error={error} onSubmit={handleAddWorkflow} />
        </Dialog>
      )}
    </>
  );
}
