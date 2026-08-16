import type { RunSummary } from "./types";

export interface StartRunRequest {
  goal: string;
  device?: string | null;
  app?: string | null;
  max_turns?: number | null;
}

export interface StartRunResponse {
  run_id: string;
}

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
  return response.json() as Promise<T>;
}

export function listDevices(): Promise<string[]> {
  return request("/api/devices");
}

export function listRuns(): Promise<RunSummary[]> {
  return request("/api/runs");
}

export function getRun(runId: string): Promise<Record<string, unknown>> {
  return request(`/api/runs/${encodeURIComponent(runId)}`);
}

export function startRun(req: StartRunRequest): Promise<StartRunResponse> {
  return request("/api/runs", {
    method: "POST",
    body: JSON.stringify(req),
  });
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
