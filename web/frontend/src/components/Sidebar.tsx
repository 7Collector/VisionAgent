import { useState, type FormEvent } from "react";
import type { RunSummary } from "../types";

interface Props {
  devices: string[];
  selectedDevice: string | null;
  onSelectDevice: (serial: string) => void;
  runs: RunSummary[];
  onStartRun: (goal: string, appPackage: string) => void;
  starting: boolean;
  error: string | null;
  disabled: boolean;
}

export function Sidebar({
  devices,
  selectedDevice,
  onSelectDevice,
  runs,
  onStartRun,
  starting,
  error,
  disabled,
}: Props) {
  const [goal, setGoal] = useState("");
  const [appPackage, setAppPackage] = useState("");

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!goal.trim()) return;
    onStartRun(goal.trim(), appPackage.trim());
  };

  return (
    <aside className="sidebar">
      <div className="sidebar-header">
        <span className="brand-mark" />
        <span className="brand">VisionAgent</span>
      </div>

      <div className="sidebar-section">
        <label className="field-label" htmlFor="device-select">
          Device
        </label>
        <select
          id="device-select"
          value={selectedDevice ?? ""}
          onChange={(e) => onSelectDevice(e.target.value)}
        >
          <option value="" disabled>
            {devices.length ? "Select a device" : "No devices attached"}
          </option>
          {devices.map((d) => (
            <option key={d} value={d}>
              {d}
            </option>
          ))}
        </select>
      </div>

      <form className="sidebar-section new-run-form" onSubmit={handleSubmit}>
        <label className="field-label" htmlFor="goal-input">
          Goal
        </label>
        <textarea
          id="goal-input"
          placeholder="e.g. log in and verify the profile screen shows the right email"
          value={goal}
          onChange={(e) => setGoal(e.target.value)}
          rows={4}
        />
        <label className="field-label" htmlFor="app-input">
          App package (optional)
        </label>
        <input
          id="app-input"
          type="text"
          placeholder="com.example.app"
          value={appPackage}
          onChange={(e) => setAppPackage(e.target.value)}
        />
        <button type="submit" className="btn-primary" disabled={disabled || starting || !goal.trim()}>
          {starting ? "Starting…" : "Start run"}
        </button>
        {error && <p className="form-error">{error}</p>}
      </form>

      <div className="sidebar-section runs-list">
        <span className="field-label">Runs</span>
        {runs.length === 0 && <p className="empty-hint">No runs yet.</p>}
        <ul>
          {runs.map((run) => (
            <li key={run.run_id} className="run-item">
              <div className="run-item-top">
                <span className={`verdict-dot verdict-${run.verdict ?? run.status}`} />
                <span className="run-goal" title={run.goal}>
                  {run.goal}
                </span>
              </div>
              <div className="run-item-meta">
                <span>{new Date(run.started_at * 1000).toLocaleString()}</span>
                {run.status === "finished" ? (
                  <a href={`/runs/${run.run_id}/report.html`} target="_blank" rel="noreferrer">
                    Report ↗
                  </a>
                ) : (
                  <span className="running-badge">Running…</span>
                )}
              </div>
            </li>
          ))}
        </ul>
      </div>
    </aside>
  );
}
