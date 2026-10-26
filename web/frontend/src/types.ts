export type RunEventType =
  | "run_started"
  | "model_text"
  | "tool_call_started"
  | "tool_call_finished"
  | "finding"
  | "plan_updated"
  | "run_finished"
  | "user_message";

export interface RunEvent {
  type: RunEventType;
  timestamp: number;
  data: Record<string, unknown>;
}

export type RunStatus = "running" | "queued" | "finished";
export type Verdict = "pass" | "fail" | "inconclusive";

export interface RunSummary {
  run_id: string;
  project_id: string | null;
  workflow_id: string | null;
  goal: string;
  status: RunStatus;
  verdict: Verdict | null;
  started_at: number;
  finished_at: number | null;
  queue_position?: number | null;
  serial?: string | null;
}

export type Severity = "low" | "medium" | "high" | "critical";

export interface Finding {
  severity: Severity;
  summary: string;
  detail: string;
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

export interface Workflow {
  id: string;
  name: string;
  goal: string;
  instructions: string;
  memory: RunRecord[];
  created_at: number;
  updated_at: number;
}

export interface Project {
  id: string;
  name: string;
  app_package: string;
  credentials: Credential[];
  device_serial: string | null;
  max_turns: number | null;
  created_at: number;
  updated_at: number;
  workflows: Workflow[];
  design_rules?: DesignRule[];
  avoid_labels?: string[];
}

export interface DesignRule {
  id: string;
  title: string;
  description: string;
  severity: Severity;
  check: string; // "model" for free-text rules; built-in check kinds otherwise
  params: Record<string, unknown>;
  enabled: boolean;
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
  step: number;
  preceding_text: string;
  no_visible_change: boolean;
  hint: string;
  frame: string | null;
}

export interface RunDetail {
  run_id: string;
  project_id: string | null;
  workflow_id: string | null;
  goal: string;
  status: RunStatus;
  serial?: string; // present while status is "running"/"queued"; use device.serial once finished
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
  queue_position?: number | null;
}

export interface AppPackage {
  package_id: string;
  label: string;
}
