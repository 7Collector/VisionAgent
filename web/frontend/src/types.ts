export type RunEventType =
  | "run_started"
  | "model_text"
  | "tool_call_started"
  | "tool_call_finished"
  | "finding"
  | "run_finished";

export interface RunEvent {
  type: RunEventType;
  timestamp: number;
  data: Record<string, unknown>;
}

export type RunStatus = "running" | "finished";
export type Verdict = "pass" | "fail" | "inconclusive";

export interface RunSummary {
  run_id: string;
  goal: string;
  status: RunStatus;
  verdict: Verdict | null;
  started_at: number;
  finished_at: number | null;
}

export interface Finding {
  severity: "low" | "medium" | "high" | "critical";
  summary: string;
  detail: string;
}

export interface TimelineEntry {
  index: number;
  toolName: string;
  args?: Record<string, unknown>;
  ok?: boolean;
  message?: string;
  frame?: string | null; // base64 jpeg
}
