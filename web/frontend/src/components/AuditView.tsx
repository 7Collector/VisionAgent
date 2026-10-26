import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import {
  cancelAudit,
  conditionLabel,
  evidenceUrl,
  getAudit,
  SEVERITIES,
  SOURCE_LABEL,
  useAuditEvents,
  type AuditFinding,
  type AuditReport,
  type AuditScreen,
  type AuditTransition,
  type FindingSource,
  type LiveAudit,
} from "../audits";
import { useLiveVideo } from "../hooks/useLiveVideo";
import { humanizePackage } from "../lib/packages";
import type { Severity } from "../types";
import { Badge, Button, Tabs } from "../umbra";
import { SeverityCounts } from "./AuditsHome";
import { NewAuditDrawer } from "./NewAuditDrawer";

function formatDuration(totalS: number): string {
  const m = Math.floor(totalS / 60);
  const s = Math.round(totalS % 60);
  return m === 0 ? `${s}s` : `${m}m ${s.toString().padStart(2, "0")}s`;
}

const STATUS_LABEL: Record<string, string> = {
  completed: "Explored fully",
  budget: "Budget reached",
  aborted: "Aborted",
  skipped: "Skipped",
};

const SEVERITY_TONE: Record<Severity, "danger" | "warning" | "neutral" | "accent"> = {
  critical: "danger",
  high: "danger",
  medium: "warning",
  low: "neutral",
};

// -- live ---------------------------------------------------------------------

function LiveAuditView({ audit, onFinished }: { audit: LiveAudit; onFinished: () => void }) {
  const { events, finished } = useAuditEvents(audit.audit_id, true);
  const { frameUrl } = useLiveVideo(audit.serial);
  const [cancelling, setCancelling] = useState(false);
  const logRef = useRef<HTMLOListElement>(null);

  useEffect(() => {
    if (finished) {
      const t = setTimeout(onFinished, 600);
      return () => clearTimeout(t);
    }
  }, [finished, onFinished]);

  useEffect(() => {
    logRef.current?.scrollTo({ top: logRef.current.scrollHeight });
  }, [events.length]);

  const messages = events.filter((e) => e.type === "model_text");
  const screens = messages.filter((e) => String(e.data.text).includes("new screen")).length;

  return (
    <>
      <div className="page-header">
        <div>
          <Link to="/app" className="breadcrumb">
            ← Audits
          </Link>
          <h1 className="page-title">Auditing {humanizePackage(audit.package)}</h1>
          <p className="page-subtitle">
            <span className="mono">{audit.package}</span> on <span className="mono">{audit.serial}</span> ·{" "}
            {audit.conditions.map(conditionLabel).join(", ")}
          </p>
        </div>
        <Button
          variant="secondary"
          icon="square"
          disabled={cancelling}
          onClick={() => {
            setCancelling(true);
            cancelAudit(audit.audit_id).catch(() => setCancelling(false));
          }}
        >
          {cancelling ? "Stopping…" : "Stop & write partial report"}
        </Button>
      </div>

      <div className="audit-live">
        <div className="audit-live-screen">
          {frameUrl ? <img src={frameUrl} alt="Live device screen" /> : <div className="audit-live-placeholder" />}
        </div>
        <div className="audit-live-side">
          <div className="stat-row">
            <div className="stat">
              <span className="stat-value">{screens}</span>
              <span className="stat-label">screens found</span>
            </div>
            <div className="stat">
              <span className="stat-value mono">
                {formatDuration(Math.max(0, Date.now() / 1000 - audit.started_at))}
              </span>
              <span className="stat-label">elapsed</span>
            </div>
          </div>
          <p className="section-eyebrow">Progress</p>
          <ol className="audit-log" ref={logRef}>
            {messages.length === 0 && <li className="audit-log-empty">{audit.last_message || "Starting…"}</li>}
            {messages.map((e, i) => (
              <li key={i}>
                <span className="mono audit-log-time">{String(e.data.elapsed_s ?? "")}s</span>
                {String(e.data.text)}
              </li>
            ))}
          </ol>
          {finished?.data.status === "failed" && <p className="form-error">Audit failed: {String(finished.data.error)}</p>}
        </div>
      </div>
    </>
  );
}

// -- findings -------------------------------------------------------------------

function Evidence({ auditId, finding, transition }: { auditId: string; finding: AuditFinding; transition?: AuditTransition }) {
  const [locIdx, setLocIdx] = useState(0);
  useEffect(() => setLocIdx(0), [finding.id]);
  const locations = finding.locations && finding.locations.length > 0 ? finding.locations : null;
  // Location 0 is the finding's own (annotated) evidence; others are their own screenshots.
  const primary = locIdx > 0 && locations?.[locIdx]?.evidence ? locations[locIdx].evidence : finding.evidence[0];

  return (
    <div className="evidence">
      {transition && transition.frames.length > 1 ? (
        <div className="filmstrip">
          {transition.frames.map((f, i) => (
            <figure key={f}>
              <img src={evidenceUrl(auditId, f)} alt={`Frame ${i + 1}`} loading="lazy" />
              <figcaption className="mono">{transition.frame_times_ms[i] ?? "?"}ms</figcaption>
            </figure>
          ))}
        </div>
      ) : null}
      {primary && (
        <a href={evidenceUrl(auditId, primary)} target="_blank" rel="noreferrer" className="evidence-main">
          <img src={evidenceUrl(auditId, primary)} alt="Annotated screenshot" />
        </a>
      )}
      {locations && locations.length > 1 && (
        <div className="evidence-locations">
          <span className="u-hint">Seen in {locations.length} places:</span>
          {locations.map((loc, i) => (
            <button
              type="button"
              key={i}
              className={`chip-toggle${i === locIdx ? " chip-toggle--on" : ""}`}
              onClick={() => setLocIdx(i)}
            >
              {loc.label || loc.screen_id || `transition ${loc.transition_index}`}
              {loc.detail ? ` · ${loc.detail}` : ""}
              {loc.condition && loc.condition !== "default" ? ` · ${conditionLabel(loc.condition)}` : ""}
              {loc.occurrences > 1 ? ` ×${loc.occurrences}` : ""}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

function FindingDetail({
  report,
  finding,
  screenById,
}: {
  report: AuditReport;
  finding: AuditFinding;
  screenById: Map<string, AuditScreen>;
}) {
  const transition =
    finding.transition_index != null
      ? report.app_map.transitions.find((t) => t.index === finding.transition_index)
      : undefined;
  const rule = report.rules.find((r) => r.id === finding.rule_id);
  const screen = finding.screen_id ? screenById.get(finding.screen_id) : undefined;

  return (
    <article className="finding-detail">
      <div className="finding-detail-badges">
        <Badge tone={SEVERITY_TONE[finding.severity]} dot>
          {finding.severity}
        </Badge>
        <Badge tone="neutral">{SOURCE_LABEL[finding.source] ?? finding.source}</Badge>
        {finding.rule_id && <span className="u-tag u-tag--mono">{finding.rule_id}</span>}
        {finding.condition !== "default" && <Badge tone="neutral">{conditionLabel(finding.condition)}</Badge>}
        {finding.verified === true && (
          <Badge tone="success" dot>
            verified
          </Badge>
        )}
        {finding.occurrences > 1 && <Badge tone="neutral">×{finding.occurrences}</Badge>}
        <span className="mono finding-id">{finding.id}</span>
      </div>
      <h2 className="finding-detail-title">{finding.title}</h2>
      {screen && (
        <p className="u-hint">
          On <strong>{screen.title || screen.id}</strong>
          {transition && ` · after "${transition.action.element?.label || transition.action.kind}" (settled in ${transition.settle_ms}ms)`}
        </p>
      )}
      {finding.detail && <p className="finding-detail-text">{finding.detail}</p>}
      {rule && (
        <div className="finding-rule">
          <span className="section-eyebrow">Rule</span>
          <p>
            <strong>{rule.title}</strong>
            {rule.description ? ` — ${rule.description}` : ""}
          </p>
        </div>
      )}
      {finding.impact_reason && (
        <p className="u-hint">
          Why this ranks here: {finding.impact_reason}
          {finding.base_severity && finding.base_severity !== finding.severity
            ? ` (${SEVERITIES.indexOf(finding.severity) < SEVERITIES.indexOf(finding.base_severity) ? "raised" : "lowered"} from ${finding.base_severity})`
            : ""}
        </p>
      )}
      {finding.verification_note && <p className="u-hint">Verification: {finding.verification_note}</p>}

      <Evidence auditId={report.audit_id} finding={finding} transition={transition} />

      {finding.repro_steps.length > 0 && (
        <div>
          <p className="section-eyebrow">Steps to reproduce</p>
          <ol className="repro-steps">
            {finding.repro_steps.map((s, i) => (
              <li key={i}>{s}</li>
            ))}
          </ol>
        </div>
      )}
    </article>
  );
}

function FindingsTab({
  report,
  screenFilter,
  clearScreenFilter,
}: {
  report: AuditReport;
  screenFilter: string | null;
  clearScreenFilter: () => void;
}) {
  const [severities, setSeverities] = useState<Severity[]>([]);
  const [sources, setSources] = useState<FindingSource[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const screenById = useMemo(() => new Map(report.app_map.screens.map((s) => [s.id, s])), [report]);

  const presentSources = useMemo(
    () => Array.from(new Set(report.findings.map((f) => f.source))),
    [report],
  );
  const filtered = report.findings.filter(
    (f) =>
      (severities.length === 0 || severities.includes(f.severity)) &&
      (sources.length === 0 || sources.includes(f.source)) &&
      (!screenFilter || f.screen_id === screenFilter || f.locations?.some((l) => l.screen_id === screenFilter)),
  );
  const current = filtered.find((f) => f.id === selected) ?? filtered[0];

  const toggle = <T,>(list: T[], v: T, set: (x: T[]) => void) =>
    set(list.includes(v) ? list.filter((x) => x !== v) : [...list, v]);

  if (report.findings.length === 0) {
    return <div className="empty-state">No findings. Every screen passed the rules that were checked.</div>;
  }

  return (
    <>
      <div className="filter-bar">
        {SEVERITIES.map((s) => (
          <button
            type="button"
            key={s}
            className={`chip-toggle sev-chip sev-${s}${severities.includes(s) ? " chip-toggle--on" : ""}`}
            onClick={() => toggle(severities, s, setSeverities)}
          >
            {s} · {report.findings.filter((f) => f.severity === s).length}
          </button>
        ))}
        <span className="filter-sep" />
        {presentSources.map((s) => (
          <button
            type="button"
            key={s}
            className={`chip-toggle${sources.includes(s) ? " chip-toggle--on" : ""}`}
            onClick={() => toggle(sources, s, setSources)}
          >
            {SOURCE_LABEL[s] ?? s}
          </button>
        ))}
        {screenFilter && (
          <button type="button" className="chip-toggle chip-toggle--on" onClick={clearScreenFilter}>
            Screen: {screenById.get(screenFilter)?.title || screenFilter} ✕
          </button>
        )}
      </div>

      <div className="findings-split">
        <ul className="findings-list">
          {filtered.map((f) => (
            <li key={f.id}>
              <button
                type="button"
                className={`finding-item${current?.id === f.id ? " finding-item--active" : ""}`}
                onClick={() => setSelected(f.id)}
              >
                <span className={`sev-dot sev-${f.severity}`} title={f.severity} />
                <span className="finding-item-body">
                  <span className="finding-item-title">{f.title}</span>
                  <span className="finding-item-meta">
                    {SOURCE_LABEL[f.source] ?? f.source}
                    {f.screen_id ? ` · ${screenById.get(f.screen_id)?.title || f.screen_id}` : ""}
                    {f.occurrences > 1 ? ` · ×${f.occurrences}` : ""}
                  </span>
                </span>
              </button>
            </li>
          ))}
          {filtered.length === 0 && <li className="u-hint" style={{ padding: "var(--space-md)" }}>No findings match these filters.</li>}
        </ul>
        {current && <FindingDetail report={report} finding={current} screenById={screenById} />}
      </div>
    </>
  );
}

// -- screens / performance / rules ------------------------------------------------

function ScreensTab({ report, onPick }: { report: AuditReport; onPick: (screenId: string) => void }) {
  const counts = new Map<string, number>();
  for (const f of report.findings) {
    const ids = new Set([f.screen_id, ...(f.locations ?? []).map((l) => l.screen_id)].filter(Boolean) as string[]);
    for (const id of ids) counts.set(id, (counts.get(id) ?? 0) + 1);
  }
  return (
    <div className="screen-grid">
      {report.app_map.screens.map((s) => (
        <button type="button" key={s.id} className="screen-card" onClick={() => onPick(s.id)}>
          {s.screenshot ? <img src={evidenceUrl(report.audit_id, s.screenshot)} alt={s.title} loading="lazy" /> : <div />}
          <span className="screen-card-title">{s.title || s.id}</span>
          <span className="screen-card-meta">
            <span className="mono">{s.id}</span>
            {s.condition !== "default" && ` · ${conditionLabel(s.condition)}`}
            {` · ${counts.get(s.id) ?? 0} finding${counts.get(s.id) === 1 ? "" : "s"}`}
          </span>
        </button>
      ))}
    </div>
  );
}

function PerformanceTab({ report }: { report: AuditReport }) {
  const byIndex = new Map(report.app_map.transitions.map((t) => [t.index, t]));
  return (
    <div className="perf-tab">
      <table className="data-table">
        <thead>
          <tr>
            <th>Condition</th>
            <th>Status</th>
            <th>Screens</th>
            <th>Actions</th>
            <th>Cold start</th>
            <th>Median settle</th>
            <th>Memory growth</th>
            <th>Duration</th>
          </tr>
        </thead>
        <tbody>
          {report.conditions.map((c) => (
            <tr key={c.condition}>
              <td>{conditionLabel(c.condition)}</td>
              <td>
                {STATUS_LABEL[c.status] ?? c.status}
                {c.reason ? <span className="u-hint"> — {c.reason}</span> : null}
              </td>
              <td className="mono">{c.screens}</td>
              <td className="mono">{c.actions}</td>
              <td className="mono">{c.perf.cold_start_ms != null ? `${c.perf.cold_start_ms}ms` : "—"}</td>
              <td className="mono">{c.perf.median_settle_ms != null ? `${c.perf.median_settle_ms}ms` : "—"}</td>
              <td className="mono">
                {c.perf.memory_growth_kb != null ? `${(c.perf.memory_growth_kb / 1024).toFixed(1)} MB` : "—"}
              </td>
              <td className="mono">{formatDuration(c.duration_s)}</td>
            </tr>
          ))}
        </tbody>
      </table>

      {report.conditions.some((c) => c.perf.worst_transitions.length > 0) && (
        <>
          <p className="section-eyebrow">Jankiest transitions</p>
          <table className="data-table">
            <thead>
              <tr>
                <th>Action</th>
                <th>Janky frames</th>
                <th>p90 frame time</th>
                <th>Settle</th>
              </tr>
            </thead>
            <tbody>
              {report.conditions.flatMap((c) =>
                c.perf.worst_transitions.slice(0, 5).map((idx) => {
                  const t = byIndex.get(idx);
                  if (!t) return null;
                  const fs = t.frame_stats;
                  return (
                    <tr key={`${c.condition}-${idx}`}>
                      <td>
                        {t.action.kind} {t.action.element?.label ? `"${t.action.element.label}"` : ""}{" "}
                        <span className="u-hint">
                          {t.from_screen} → {t.to_screen}
                        </span>
                      </td>
                      <td className="mono">{fs ? `${fs.janky_frames}/${fs.total_frames}` : "—"}</td>
                      <td className="mono">{fs?.p90_ms != null ? `${fs.p90_ms}ms` : "—"}</td>
                      <td className="mono">{t.settle_ms}ms</td>
                    </tr>
                  );
                }),
              )}
            </tbody>
          </table>
        </>
      )}

      <p className="section-eyebrow">Crashes & ANRs</p>
      {report.crashes.length === 0 ? (
        <p className="u-hint">None detected during the audit.</p>
      ) : (
        report.crashes.map((c, i) => (
          <details key={i} className="crash">
            <summary>
              <Badge tone="danger" dot>
                {c.kind}
              </Badge>{" "}
              {c.headline}
            </summary>
            <pre className="mono">{c.log_excerpt}</pre>
          </details>
        ))
      )}
    </div>
  );
}

function RulesTab({ report }: { report: AuditReport }) {
  const hits = new Map<string, number>();
  for (const f of report.findings) if (f.rule_id) hits.set(f.rule_id, (hits.get(f.rule_id) ?? 0) + 1);
  return (
    <div className="perf-tab">
      <p className="section-eyebrow">Rules checked</p>
      <table className="data-table">
        <thead>
          <tr>
            <th>Rule</th>
            <th>Title</th>
            <th>Severity</th>
            <th>Findings</th>
          </tr>
        </thead>
        <tbody>
          {report.rules.map((r) => (
            <tr key={r.id} className={r.enabled ? "" : "row-disabled"}>
              <td className="mono">{r.id}</td>
              <td>
                {r.title}
                {r.description && <div className="u-hint">{r.description}</div>}
              </td>
              <td>{r.severity}</td>
              <td className="mono">{hits.get(r.id) ?? 0}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {report.learned_rules.length > 0 && (
        <>
          <p className="section-eyebrow">Conventions learned from the app</p>
          <table className="data-table">
            <thead>
              <tr>
                <th>Id</th>
                <th>Convention</th>
                <th>Followed by</th>
                <th>Outliers</th>
              </tr>
            </thead>
            <tbody>
              {report.learned_rules.map((r) => (
                <tr key={r.id}>
                  <td className="mono">{r.id}</td>
                  <td>{r.description}</td>
                  <td className="mono">{Math.round(r.support * 100)}%</td>
                  <td className="mono">{r.outliers}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
      {report.notes.length > 0 && (
        <>
          <p className="section-eyebrow">Notes</p>
          <ul className="audit-notes">
            {report.notes.map((n, i) => (
              <li key={i}>{n}</li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

// -- report ---------------------------------------------------------------------

function ReportView({ report }: { report: AuditReport }) {
  const [tab, setTab] = useState("findings");
  const [screenFilter, setScreenFilter] = useState<string | null>(null);
  const [rerunOpen, setRerunOpen] = useState(false);
  const counts = Object.fromEntries(
    SEVERITIES.map((s) => [s, report.findings.filter((f) => f.severity === s).length]),
  );
  const coldStarts = report.conditions.map((c) => c.perf.cold_start_ms).filter((v): v is number => v != null);
  const partial = report.conditions.some((c) => c.status === "aborted" || c.status === "skipped");

  return (
    <div className="audit-page">
      <div className="page-header">
        <div>
          <Link to="/app" className="breadcrumb">
            ← Audits
          </Link>
          <h1 className="page-title">{humanizePackage(report.package)}</h1>
          <p className="page-subtitle">
            <span className="mono">{report.package}</span> · {new Date(report.started_at * 1000).toLocaleString()} ·{" "}
            {formatDuration(report.finished_at - report.started_at)} ·{" "}
            {report.conditions.map((c) => conditionLabel(c.condition)).join(", ")}
            {partial && " · partial"}
          </p>
        </div>
        <div style={{ display: "flex", gap: "var(--space-sm)" }}>
          <a
            className="u-btn u-btn--secondary u-btn--md"
            href={evidenceUrl(report.audit_id, "audit.html")}
            target="_blank"
            rel="noreferrer"
          >
            Shareable report ↗
          </a>
          <Button variant="primary" icon="rotate-cw" onClick={() => setRerunOpen(true)}>
            Audit again
          </Button>
        </div>
      </div>

      <div className="stat-row stat-row--wide">
        <div className="stat">
          <span className="stat-value">{report.findings.length}</span>
          <span className="stat-label">
            findings <SeverityCounts counts={counts} />
          </span>
        </div>
        <div className="stat">
          <span className="stat-value">{report.app_map.screens.length}</span>
          <span className="stat-label">screens mapped</span>
        </div>
        <div className="stat">
          <span className="stat-value">{report.app_map.transitions.length}</span>
          <span className="stat-label">transitions recorded</span>
        </div>
        <div className="stat">
          <span className="stat-value mono">{coldStarts.length ? `${Math.max(...coldStarts)}ms` : "—"}</span>
          <span className="stat-label">cold start</span>
        </div>
        <div className="stat">
          <span className={`stat-value${report.crashes.length ? " stat-value--danger" : ""}`}>{report.crashes.length}</span>
          <span className="stat-label">crashes / ANRs</span>
        </div>
      </div>

      <Tabs
        variant="underline"
        value={tab}
        onChange={setTab}
        items={[
          { value: "findings", label: `Findings (${report.findings.length})` },
          { value: "screens", label: `Screens (${report.app_map.screens.length})` },
          { value: "performance", label: "Performance" },
          { value: "rules", label: "Rules" },
        ]}
      />
      <div className="tab-body">
        {tab === "findings" && (
          <FindingsTab report={report} screenFilter={screenFilter} clearScreenFilter={() => setScreenFilter(null)} />
        )}
        {tab === "screens" && (
          <ScreensTab
            report={report}
            onPick={(id) => {
              setScreenFilter(id);
              setTab("findings");
            }}
          />
        )}
        {tab === "performance" && <PerformanceTab report={report} />}
        {tab === "rules" && <RulesTab report={report} />}
      </div>
      {rerunOpen && <NewAuditDrawer projectId={report.project_id ?? undefined} onClose={() => setRerunOpen(false)} />}
    </div>
  );
}

export function AuditView() {
  const { auditId } = useParams<{ auditId: string }>();
  const [audit, setAudit] = useState<AuditReport | LiveAudit | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [version, setVersion] = useState(0);

  useEffect(() => {
    if (!auditId) return;
    getAudit(auditId)
      .then(setAudit)
      .catch((e) => setError(e instanceof Error ? e.message : "Failed to load audit"));
  }, [auditId, version]);

  if (error) return <div className="empty-state">{error}</div>;
  if (!audit) return <p className="page-subtitle">Loading…</p>;
  if (audit.status === "running") return <LiveAuditView audit={audit} onFinished={() => setVersion((v) => v + 1)} />;
  return <ReportView report={audit} />;
}
