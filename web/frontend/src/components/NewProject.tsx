import { useEffect, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ApiError, createProject, listDevices } from "../api";
import type { Credential } from "../types";
import { AppCombobox } from "./AppCombobox";

export function NewProject() {
  const navigate = useNavigate();
  const [devices, setDevices] = useState<string[]>([]);
  const [name, setName] = useState("");
  const [deviceSerial, setDeviceSerial] = useState<string | null>(null);
  const [appPackage, setAppPackage] = useState("");
  const [workflowGoal, setWorkflowGoal] = useState("");
  const [workflowInstructions, setWorkflowInstructions] = useState("");
  const [credentials, setCredentials] = useState<Credential[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    listDevices()
      .then(setDevices)
      .catch(() => setDevices([]));
  }, []);

  const setCredential = (index: number, field: keyof Credential, value: string) =>
    setCredentials((prev) => prev.map((c, i) => (i === index ? { ...c, [field]: value } : c)));
  const addCredential = () => setCredentials((prev) => [...prev, { key: "", value: "" }]);
  const removeCredential = (index: number) => setCredentials((prev) => prev.filter((_, i) => i !== index));

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!name.trim() || !workflowGoal.trim()) return;
    setSubmitting(true);
    setError(null);
    try {
      const project = await createProject({
        name: name.trim(),
        workflow_goal: workflowGoal.trim(),
        workflow_instructions: workflowInstructions,
        app_package: appPackage,
        device_serial: deviceSerial,
        credentials: credentials.filter((c) => c.key.trim() && c.value),
      });
      navigate(`/app/projects/${project.id}`);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to create project");
      setSubmitting(false);
    }
  };

  return (
    <>
      <div className="page-header">
        <div>
          <Link to="/app/projects" className="breadcrumb">
            ← Projects
          </Link>
          <h1 className="page-title">New project</h1>
          <p className="page-subtitle">Define a mission once -- every session run against it builds on the last.</p>
        </div>
      </div>

      <form className="form-grid u-card" onSubmit={handleSubmit}>
        <div className="u-field">
          <label className="u-label" htmlFor="np-name">
            Project name
          </label>
          <input
            id="np-name"
            className="u-input"
            type="text"
            placeholder="Acme Shopping"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </div>

        <div className="u-field">
          <label className="u-label" htmlFor="np-device">
            Default device
          </label>
          <select
            id="np-device"
            className="u-input u-select"
            value={deviceSerial ?? ""}
            onChange={(e) => setDeviceSerial(e.target.value || null)}
          >
            <option value="">Auto-detect at run time</option>
            {devices.map((d) => (
              <option key={d} value={d}>
                {d}
              </option>
            ))}
          </select>
        </div>

        <AppCombobox serial={deviceSerial} value={appPackage} onChange={setAppPackage} />

        <hr />

        <p className="section-eyebrow" style={{ margin: 0 }}>
          First workflow
        </p>

        <div className="u-field">
          <label className="u-label" htmlFor="np-goal">
            Long-term goal
          </label>
          <textarea
            id="np-goal"
            className="u-input u-input--textarea"
            placeholder="Thoroughly test the checkout flow end to end, including edge cases like expired promo codes, out-of-stock items, and payment failures."
            rows={4}
            value={workflowGoal}
            onChange={(e) => setWorkflowGoal(e.target.value)}
          />
          <span className="u-hint">
            The mission this workflow pursues across many sessions. You can add more workflows for other missions
            (e.g. Onboarding, Search) once the project exists.
          </span>
        </div>

        <div className="u-field">
          <label className="u-label" htmlFor="np-instructions">
            Standing instructions
          </label>
          <textarea
            id="np-instructions"
            className="u-input u-input--textarea"
            placeholder="Always use the staging build. Skip the onboarding tutorial if it appears."
            rows={3}
            value={workflowInstructions}
            onChange={(e) => setWorkflowInstructions(e.target.value)}
          />
        </div>

        <div className="u-field">
          <span className="u-label">Login info</span>
          <div className="credential-list">
            {credentials.map((cred, i) => (
              <div className="credential-row" key={i}>
                <input
                  className="u-input"
                  type="text"
                  placeholder="key (e.g. username)"
                  value={cred.key}
                  onChange={(e) => setCredential(i, "key", e.target.value)}
                />
                <input
                  className="u-input"
                  type="password"
                  placeholder="value"
                  value={cred.value}
                  onChange={(e) => setCredential(i, "value", e.target.value)}
                />
                <button type="button" className="u-btn u-btn--tertiary u-btn--sm" onClick={() => removeCredential(i)}>
                  Remove
                </button>
              </div>
            ))}
          </div>
          <button
            type="button"
            className="u-btn u-btn--secondary u-btn--sm"
            style={{ alignSelf: "flex-start" }}
            onClick={addCredential}
          >
            Add credential
          </button>
        </div>

        <div className="form-actions">
          <button type="submit" className="u-btn u-btn--primary u-btn--md" disabled={submitting || !name.trim() || !workflowGoal.trim()}>
            {submitting ? "Creating…" : "Create project"}
          </button>
          {error && <p className="form-error">{error}</p>}
        </div>
      </form>
    </>
  );
}
