import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { listDevices, listProjects } from "../api";
import { conditionLabel, listAudits, SEVERITIES, type AuditSummary } from "../audits";
import { humanizePackage } from "../lib/packages";
import type { Project } from "../types";
import { Badge, Button } from "../umbra";
import { NewAuditDrawer } from "./NewAuditDrawer";

export function SeverityCounts({ counts }: { counts?: Partial<Record<string, number>> }) {
  if (!counts) return null;
  return (
    <span className="sev-counts">
      {SEVERITIES.map((s) =>
        counts[s] ? (
          <span key={s} className={`sev-pill sev-${s}`} title={`${counts[s]} ${s}`}>
            {counts[s]} {s}
          </span>
        ) : null,
      )}
      {SEVERITIES.every((s) => !counts[s]) && <span className="sev-pill sev-none">No findings</span>}
    </span>
  );
}

function formatDuration(totalS: number): string {
  const m = Math.floor(totalS / 60);
  const s = Math.round(totalS % 60);
  return m === 0 ? `${s}s` : `${m}m ${s.toString().padStart(2, "0")}s`;
}

export function AuditRow({ audit, project }: { audit: AuditSummary; project?: Project }) {
  const running = audit.status === "running";
  return (
    <li className="run-item">
      <Link to={`/app/audits/${audit.audit_id}`} className="run-item-main run-item-link">
        {running ? (
          <Badge tone="accent" dot>
            auditing
          </Badge>
        ) : audit.status === "aborted" ? (
          <Badge tone="warning" dot>
            partial
          </Badge>
        ) : null}
        <span className="audit-row-app">
          <span className="audit-row-name">{humanizePackage(audit.package)}</span>
          <span className="audit-row-pkg mono">{audit.package}</span>
        </span>
        {running ? (
          <span className="audit-row-live">{audit.last_message}</span>
        ) : (
          <SeverityCounts counts={audit.severity_counts} />
        )}
      </Link>
      <div className="run-item-meta">
        {project && <span>{project.name}</span>}
        {!running && (
          <span>
            {audit.screens} screens · {audit.conditions.map(conditionLabel).join(", ")}
          </span>
        )}
        {audit.finished_at != null && <span className="mono">{formatDuration(audit.finished_at - audit.started_at)}</span>}
        <span className="mono">{new Date(audit.started_at * 1000).toLocaleString()}</span>
      </div>
    </li>
  );
}

export function AuditsHome() {
  const [audits, setAudits] = useState<AuditSummary[] | null>(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [devices, setDevices] = useState<string[]>([]);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const refresh = useCallback(() => {
    listAudits()
      .then(setAudits)
      .catch(() => setAudits([]));
    listProjects()
      .then(setProjects)
      .catch(() => {});
    listDevices()
      .then(setDevices)
      .catch(() => setDevices([]));
  }, []);

  useEffect(() => {
    refresh();
    const interval = setInterval(refresh, 5000);
    return () => clearInterval(interval);
  }, [refresh]);

  const projectById = new Map(projects.map((p) => [p.id, p]));
  const running = (audits ?? []).filter((a) => a.status === "running");
  const done = (audits ?? []).filter((a) => a.status !== "running");

  return (
    <>
      <div className="page-header">
        <div>
          <h1 className="page-title">Audits</h1>
          <p className="page-subtitle">
            The agent explores your app on its own and reports what's wrong: broken design rules, accessibility,
            janky animations, slow screens and crashes.
          </p>
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: "var(--space-md)" }}>
          <span className={`device-chip ${devices.length > 0 ? "device-chip--online" : "device-chip--offline"}`}>
            <span className="verdict-dot" />
            {devices.length > 0
              ? `${devices.length} device${devices.length === 1 ? "" : "s"} attached`
              : "no device attached"}
          </span>
          <Button variant="primary" icon="scan-search" onClick={() => setDrawerOpen(true)}>
            New audit
          </Button>
        </div>
      </div>

      {running.length > 0 && (
        <section>
          <p className="section-eyebrow">Running now</p>
          <ul className="run-list">
            {running.map((a) => (
              <AuditRow key={a.audit_id} audit={a} project={a.project_id ? projectById.get(a.project_id) : undefined} />
            ))}
          </ul>
        </section>
      )}

      {audits === null ? null : done.length === 0 ? (
        <div className="empty-state">
          <p>
            No audits yet. Pick an app on the attached device and the agent will map its screens, then review every
            one of them.
          </p>
          <Button variant="primary" icon="scan-search" onClick={() => setDrawerOpen(true)}>
            Run your first audit
          </Button>
        </div>
      ) : (
        <section>
          <p className="section-eyebrow">Past audits</p>
          <ul className="run-list">
            {done.map((a) => (
              <AuditRow key={a.audit_id} audit={a} project={a.project_id ? projectById.get(a.project_id) : undefined} />
            ))}
          </ul>
        </section>
      )}

      {drawerOpen && <NewAuditDrawer onClose={() => setDrawerOpen(false)} />}
    </>
  );
}
