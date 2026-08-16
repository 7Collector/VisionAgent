export type RunEventType =
  | "run_started"
  | "model_text"
  | "tool_call_started"
  | "tool_call_finished"
  | "finding"
  | "plan_updated"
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
  project_id: string | null;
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

export type PlanStepStatus = "pending" | "active" | "done" | "blocked";

export interface PlanStep {
  description: string;
  status: PlanStepStatus;
}

export interface Credential {
  key: string;
  value: string;
}

export interface RunRecord {
  run_id: string;
  started_at: number;
  verdict: Verdict;
  summary: string;
  findings: Finding[];
  notes: string[];
  plan: PlanStep[];
}

export interface Project {
  id: string;
  name: string;
  long_term_goal: string;
  app_package: string;
  instructions: string;
  credentials: Credential[];
  device_serial: string | null;
  max_turns: number | null;
  created_at: number;
  updated_at: number;
  memory: RunRecord[];
}

export interface DeviceInfo {
  serial: string;
  platform: string;
  model: string;
  os_version: string;
  screen_width: number;
  screen_height: number;
}

export interface RunOutcome {
  verdict: Verdict;
  summary: string;
}

export interface TraceEntry {
  index: number;
  tool_name: string;
  args: Record<string, unknown>;
  result_ok: boolean;
  result_message: string;
  ui_hierarchy_digest: string;
  timestamp: number;
  frame: string | null;
}

export interface RunDetail {
  run_id: string;
  project_id: string | null;
  goal: string;
  status: RunStatus;
  serial?: string; // present while status is "running"; use device.serial once finished
  model?: string;
  device?: DeviceInfo;
  started_at: number;
  finished_at?: number;
  duration_s?: number;
  outcome?: RunOutcome;
  findings?: Finding[];
  aborted_reason?: string | null;
  tool_calls_used?: number;
  trace?: TraceEntry[];
}
