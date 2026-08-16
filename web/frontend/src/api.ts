import type { Credential, Project, RunDetail, RunSummary } from "./types";

export interface StartRunRequest {
  // Required unless project_id is given (the project's long_term_goal is
  // used as the default -- see RunManager.start's effective_goal).
  goal?: string | null;
  device?: string | null;
  app?: string | null;
  max_turns?: number | null;
  project_id?: string | null;
}

export interface StartRunResponse {
  run_id: string;
}

export interface ProjectCreateRequest {
  name: string;
  long_term_goal: string;
  app_package?: string;
  instructions?: string;
  credentials?: Credential[];
  device_serial?: string | null;
  max_turns?: number | null;
}

export type ProjectUpdateRequest = Partial<ProjectCreateRequest>;

class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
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

export function listPackages(serial: string): Promise<string[]> {
  return request(`/api/packages?serial=${encodeURIComponent(serial)}`);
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

export function listProjectRuns(projectId: string): Promise<RunSummary[]> {
  return request(`/api/projects/${encodeURIComponent(projectId)}/runs`);
}

export { ApiError };

function wsUrl(path: string): string {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}${path}`;
}

export function runEventsWsUrl(runId: string): string {
  return wsUrl(`/api/runs/${encodeURIComponent(runId)}/events`);
}

export function liveVideoWsUrl(serial: string): string {
  return wsUrl(`/api/devices/${encodeURIComponent(serial)}/live`);
}
