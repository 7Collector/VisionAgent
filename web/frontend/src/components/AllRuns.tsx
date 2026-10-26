import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { listRuns } from "../api";
import type { RunSummary } from "../types";

function VerdictBadge({ status, verdict }: { status: string; verdict: string | null }) {
  const label = status === "finished" ? (verdict ?? "unknown") : status;
  return (
    <span className={`verdict-badge verdict-${label}`}>
      <span className="verdict-dot" />
      {label}
    </span>
  );
}

export function AllRuns() {
  const [runs, setRuns] = useState<RunSummary[]>([]);

  useEffect(() => {
    listRuns()
      .then(setRuns)
      .catch(() => {});
  }, []);

  return (
    <>
      <div className="page-header">
        <div>
          <Link to="/app/projects" className="breadcrumb">
            ← Projects
          </Link>
          <h1 className="page-title">All runs</h1>
          <p className="page-subtitle">Every run started from this console, quick or project-scoped.</p>
        </div>
      </div>

      {runs.length === 0 ? (
        <p className="u-hint">No runs yet.</p>
      ) : (
        <ul className="run-list">
          {runs.map((run) => (
            <li key={run.run_id} className="run-item">
              <div className="run-item-main">
                <VerdictBadge status={run.status} verdict={run.verdict} />
                <span className="run-goal" title={run.goal}>
                  {run.goal}
                </span>
              </div>
              <div className="run-item-meta">
                <span className="mono">{new Date(run.started_at * 1000).toLocaleString()}</span>
                {run.status === "finished" ? (
                  <a href={`/runs/${run.run_id}/report.html`} target="_blank" rel="noreferrer">
                    Report ↗
                  </a>
                ) : (
                  <Link to={`/app/runs/${run.run_id}`}>Watch ↗</Link>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}
