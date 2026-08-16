import { useEffect, useMemo, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { getRun } from "../api";
import { useRunEvents } from "../hooks/useRunEvents";
import type { RunDetail } from "../types";
import { LiveScreen } from "./LiveScreen";
import { PlanPanel } from "./PlanPanel";
import { Timeline } from "./Timeline";
import { VerdictBanner } from "./VerdictBanner";

export function RunView() {
  const { runId } = useParams<{ runId: string }>();
  const [run, setRun] = useState<RunDetail | null>(null);

  const { events } = useRunEvents(run?.status === "running" ? (runId ?? null) : null);
  const finishedEvent = useMemo(() => events.find((e) => e.type === "run_finished") ?? null, [events]);

  useEffect(() => {
    if (!runId) return;
    getRun(runId)
      .then(setRun)
      .catch(() => setRun(null));
  }, [runId]);

  useEffect(() => {
    if (!finishedEvent || !runId) return;
    const timer = setTimeout(() => getRun(runId).then(setRun).catch(() => {}), 500);
    return () => clearTimeout(timer);
  }, [finishedEvent, runId]);

  if (!runId) return null;
  if (!run) {
    return <p className="field-hint">Loading…</p>;
  }

  const liveSerial = run.serial ?? run.device?.serial ?? null;

  return (
    <>
      <div className="page-header">
        <div>
          {run.project_id ? (
            <Link to={`/app/projects/${run.project_id}`} className="breadcrumb">
              ← Back to project
            </Link>
          ) : (
            <Link to="/app" className="breadcrumb">
              ← Projects
            </Link>
          )}
          <h1 className="page-title">{run.status === "running" ? "Run in progress" : "Run"}</h1>
          <p className="page-subtitle">{run.goal}</p>
        </div>
      </div>

      {run.status === "running" ? (
        <div className="run-view-layout">
          <div className="run-view-main">
            <LiveScreen serial={liveSerial} />
            <VerdictBanner finishedEvent={finishedEvent} />
          </div>
          <div className="project-detail-side">
            <PlanPanel events={events} />
            <div className="card">
              <div className="card-title">Timeline</div>
              <Timeline events={events} />
            </div>
          </div>
        </div>
      ) : (
        <div className="card">
          {run.outcome && (
            <div className={`verdict-banner verdict-banner-${run.outcome.verdict}`} style={{ marginBottom: "var(--sp-md)" }}>
              <span className="verdict-label">{run.outcome.verdict.toUpperCase()}</span>
              <span className="verdict-summary">{run.outcome.summary}</span>
              {run.aborted_reason && <span className="verdict-aborted">Aborted: {run.aborted_reason}</span>}
            </div>
          )}
          {run.findings && run.findings.length > 0 && (
            <div style={{ marginBottom: "var(--sp-md)" }}>
              <div className="card-title">Findings</div>
              {run.findings.map((f, i) => (
                <div key={i} className={`timeline-finding severity-${f.severity}`} style={{ marginBottom: "var(--sp-xs)" }}>
                  <div className="finding-head">
                    <span className="finding-severity">{f.severity.toUpperCase()}</span>
                    <span>{f.summary}</span>
                  </div>
                  {f.detail && <p className="finding-detail">{f.detail}</p>}
                </div>
              ))}
            </div>
          )}
          <a className="btn btn-secondary" href={`/runs/${run.run_id}/report.html`} target="_blank" rel="noreferrer">
            Open full report ↗
          </a>
        </div>
      )}
    </>
  );
}
