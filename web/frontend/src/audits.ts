import { useEffect, useState } from "react";
import { request, wsUrl } from "./api";
import type { DesignRule, RunEvent, Severity } from "./types";

// Types mirror src/visionagent/audit/models.py (audit.json is a dump of
// AuditReport). Fields added later by the backend are optional here so older
// audit.json files keep rendering.

export const SEVERITIES: Severity[] = ["critical", "high", "medium", "low"];

export type FindingSource =
  | "deterministic"
  | "learned"
  | "model"
  | "animation"
  | "consistency"
  | "performance"
  | "crash";

export const SOURCE_LABEL: Record<FindingSource, string> = {
  deterministic: "Design rule",
  learned: "App convention",
  model: "Visual review",
  animation: "Animation",
  consistency: "Consistency",
  performance: "Performance",
  crash: "Crash",
};

export interface Rect {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

/** One place a grouped finding occurs (FindingLocation in models.py), worst first. */
export interface FindingLocation {
  screen_id: string | null;
  transition_index: number | null;
  bbox: Rect | null;
  evidence: string; // relative path
  condition: string;
  label: string;
  detail: string; // e.g. "3.82:1" or "22×24dp"
  occurrences: number;
}

export interface AuditFinding {
  id: string;
  source: FindingSource;
  severity: Severity;
  title: string;
  detail: string;
  rule_id: string | null;
  screen_id: string | null;
  transition_index: number | null;
  bbox: Rect | null;
  evidence: string[];
  repro_steps: string[];
  condition: string;
  confidence: number | null;
  occurrences: number;
  // Grouping / verification / ranking (newer reports)
  group_key?: string;
  locations?: FindingLocation[];
  element_key?: string;
  metrics?: Record<string, unknown>;
  verified?: boolean | null; // true = a second model pass confirmed it
  verification_note?: string;
  impact?: number | null; // 0..1
  impact_reason?: string;
  base_severity?: Severity | null; // set only when impact moved the severity
}

export interface AuditScreen {
  id: string;
  title: string;
  activity: string;
  screenshot: string;
  width: number;
  height: number;
  visits: number;
  condition: string;
}

export interface AuditTransition {
  index: number;
  from_screen: string;
  to_screen: string;
  action: { kind: string; element?: { label?: string; role?: string } | null; text?: string; direction?: string };
  frames: string[];
  frame_times_ms: number[];
  settle_ms: number;
  frame_stats?: { total_frames: number; janky_frames: number; p90_ms: number | null } | null;
  condition: string;
}

export interface PerfSummary {
  cold_start_ms: number | null;
  memory: { timestamp: number; total_pss_kb: number }[];
  memory_growth_kb: number | null;
  worst_transitions: number[];
  median_settle_ms: number | null;
}

export interface ConditionResult {
  condition: string;
  status: string; // "completed" | "budget" | "skipped" | "aborted" | ...  (explorer statuses pass through)
  reason: string;
  screens: number;
  actions: number;
  duration_s: number;
  perf: PerfSummary;
}

export interface LearnedRule {
  id: string;
  description: string;
  role: string;
  attribute: string;
  majority_value: string;
  support: number;
  samples: number;
  outliers: number;
}

export interface CrashEvent {
  kind: string;
  package: string;
  timestamp: number;
  headline: string;
  log_excerpt: string;
}

export interface AuditReport {
  status: "finished";
  audit_id: string;
  project_id: string | null;
  package: string;
  device: Record<string, unknown>;
  config: { conditions: string[]; judge_model: string | null; max_actions: number; allow_state_changes: boolean };
  started_at: number;
  finished_at: number;
  rules: DesignRule[];
  app_map: { package: string; root_screen: string; screens: AuditScreen[]; transitions: AuditTransition[] };
  findings: AuditFinding[];
  learned_rules: LearnedRule[];
  crashes: CrashEvent[];
  conditions: ConditionResult[];
  notes: string[];
}

export interface LiveAudit {
  status: "running";
  audit_id: string;
  project_id: string | null;
  package: string;
  serial: string;
  started_at: number;
  conditions: string[];
  last_message: string;
}

export interface AuditSummary {
  audit_id: string;
  project_id: string | null;
  package: string;
  status: "running" | "finished" | "aborted";
  started_at: number;
  finished_at: number | null;
  conditions: string[];
  screens?: number;
  transitions?: number;
  findings?: number;
  severity_counts?: Record<Severity, number>;
  crashes?: number;
  serial?: string;
  last_message?: string;
}

export interface StartAuditRequest {
  app?: string | null;
  device?: string | null;
  project_id?: string | null;
  conditions: string[];
  judge_model?: string | null;
  max_actions?: number | null;
  allow_state_changes?: boolean;
}

export function listAudits(projectId?: string): Promise<AuditSummary[]> {
  const q = projectId ? `?project_id=${encodeURIComponent(projectId)}` : "";
  return request(`/api/audits${q}`);
}

export function getAudit(auditId: string): Promise<AuditReport | LiveAudit> {
  return request(`/api/audits/${encodeURIComponent(auditId)}`);
}

export function startAudit(req: StartAuditRequest): Promise<{ audit_id: string }> {
  return request("/api/audits", { method: "POST", body: JSON.stringify(req) });
}

export function cancelAudit(auditId: string): Promise<void> {
  return request(`/api/audits/${encodeURIComponent(auditId)}`, { method: "DELETE" });
}

export function listConditions(): Promise<string[]> {
  return request("/api/conditions");
}

/** URL of an evidence file (screenshot, burst frame, annotated crop). */
export function evidenceUrl(auditId: string, relPath: string): string {
  return `/audits/${encodeURIComponent(auditId)}/${relPath.split("/").map(encodeURIComponent).join("/")}`;
}

export const CONDITION_LABEL: Record<string, string> = {
  default: "Default",
  dark_mode: "Dark mode",
  font_large: "Large font",
  font_huge: "Huge font",
  small_screen: "Small screen",
  tablet: "Tablet",
  rtl: "Right-to-left",
  locale_de: "German",
  locale_ar: "Arabic",
  slow_network: "Slow network",
  low_memory: "Low memory",
};

export function conditionLabel(c: string): string {
  return CONDITION_LABEL[c] ?? c;
}

/** Live progress of a running audit; `finished` flips when the server says so. */
export function useAuditEvents(auditId: string | null, enabled: boolean) {
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [finished, setFinished] = useState<RunEvent | null>(null);

  useEffect(() => {
    setEvents([]);
    setFinished(null);
    if (!auditId || !enabled) return;
    const ws = new WebSocket(wsUrl(`/api/audits/${encodeURIComponent(auditId)}/events`));
    ws.onmessage = (message: MessageEvent<string>) => {
      const event = JSON.parse(message.data) as RunEvent;
      if (event.type === "run_finished") setFinished(event);
      setEvents((prev) => [...prev.slice(-400), event]);
    };
    return () => ws.close();
  }, [auditId, enabled]);

  return { events, finished };
}
