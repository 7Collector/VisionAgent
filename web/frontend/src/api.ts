import type { AppPackage, Credential, DesignRule, Project, RunDetail, RunStatus, RunSummary, Workflow } from "./types";

export interface StartRunRequest {
  // Required unless project_id resolves to a project with a workflow (that
  // workflow's goal is used -- see RunManager.start's effective_goal).
  goal?: string | null;
  device?: string | null;
  app?: string | null;
  max_turns?: number | null;
  model?: string | null;
  project_id?: string | null;
  workflow_id?: string | null;
}

export interface StartRunResponse {
  run_id: string;
  status: RunStatus;
  queue_position: number | null;
}

export interface ProjectCreateRequest {
  name: string;
  workflow_name?: string;
  workflow_goal: string;
  workflow_instructions?: string;
  app_package?: string;
  credentials?: Credential[];
  device_serial?: string | null;
  max_turns?: number | null;
}

export type ProjectUpdateRequest = Partial<
  Pick<ProjectCreateRequest, "name" | "app_package" | "credentials" | "device_serial" | "max_turns">
> & { design_rules?: DesignRule[]; avoid_labels?: string[] };

export interface WorkflowCreateRequest {
  name: string;
  goal: string;
  instructions?: string;
}

export type WorkflowUpdateRequest = Partial<WorkflowCreateRequest>;

class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new ApiError(response.status, body.detail ?? response.statusText);
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return response.json() as Promise<T>;
}

export function listDevices(): Promise<string[]> {
  return request("/api/devices");
}

export function listModels(): Promise<{ id: string; provider: string }[]> {
  return request("/api/models");
}

export function listPackages(serial: string): Promise<AppPackage[]> {
  return request(`/api/packages?serial=${encodeURIComponent(serial)}`);
}

export function resolvePackageLabel(serial: string, packageId: string): Promise<AppPackage> {
  return request(
    `/api/packages/${encodeURIComponent(packageId)}/label?serial=${encodeURIComponent(serial)}`
  );
}

export function listRuns(): Promise<RunSummary[]> {
  return request("/api/runs");
}

export function getRun(runId: string): Promise<RunDetail> {
  return request(`/api/runs/${encodeURIComponent(runId)}`);
}

export function startRun(req: StartRunRequest): Promise<StartRunResponse> {
  return request("/api/runs", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function cancelRun(runId: string): Promise<void> {
  return request(`/api/runs/${encodeURIComponent(runId)}`, { method: "DELETE" });
}

export function sendRunMessage(runId: string, text: string): Promise<void> {
  return request(`/api/runs/${encodeURIComponent(runId)}/messages`, {
    method: "POST",
    body: JSON.stringify({ text }),
  });
}

export function listProjects(): Promise<Project[]> {
  return request("/api/projects");
}

export function getProject(projectId: string): Promise<Project> {
  return request(`/api/projects/${encodeURIComponent(projectId)}`);
}

export function createProject(req: ProjectCreateRequest): Promise<Project> {
  return request("/api/projects", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function updateProject(projectId: string, req: ProjectUpdateRequest): Promise<Project> {
  return request(`/api/projects/${encodeURIComponent(projectId)}`, {
    method: "PATCH",
    body: JSON.stringify(req),
  });
}

export function deleteProject(projectId: string): Promise<void> {
  return request(`/api/projects/${encodeURIComponent(projectId)}`, { method: "DELETE" });
}

export function createWorkflow(projectId: string, req: WorkflowCreateRequest): Promise<Project> {
  return request(`/api/projects/${encodeURIComponent(projectId)}/workflows`, {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function updateWorkflow(
  projectId: string,
  workflowId: string,
  req: WorkflowUpdateRequest
): Promise<Project> {
  return request(`/api/projects/${encodeURIComponent(projectId)}/workflows/${encodeURIComponent(workflowId)}`, {
    method: "PATCH",
    body: JSON.stringify(req),
  });
}

export function deleteWorkflow(projectId: string, workflowId: string): Promise<void> {
  return request(`/api/projects/${encodeURIComponent(projectId)}/workflows/${encodeURIComponent(workflowId)}`, {
    method: "DELETE",
  });
}

export function listProjectRuns(projectId: string): Promise<RunSummary[]> {
  return request(`/api/projects/${encodeURIComponent(projectId)}/runs`);
}

export function listWorkflowRuns(projectId: string, workflowId: string): Promise<RunSummary[]> {
  return request(
    `/api/projects/${encodeURIComponent(projectId)}/workflows/${encodeURIComponent(workflowId)}/runs`
  );
}

export function extractWorkflow(project: Project, workflowId: string | null | undefined): Workflow | null {
  if (!workflowId) return project.workflows[0] ?? null;
  return project.workflows.find((w) => w.id === workflowId) ?? project.workflows[0] ?? null;
}

export { ApiError };

export function wsUrl(path: string): string {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}${path}`;
}

export function runEventsWsUrl(runId: string): string {
  return wsUrl(`/api/runs/${encodeURIComponent(runId)}/events`);
}

export function liveVideoWsUrl(serial: string): string {
  return wsUrl(`/api/devices/${encodeURIComponent(serial)}/live`);
}
