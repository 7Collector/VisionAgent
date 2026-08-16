import { useEffect, useState, type FormEvent } from "react";
import { listDevices, listPackages } from "../api";
import type { Credential, Project } from "../types";

export interface ProjectFormValues {
  name: string;
  long_term_goal: string;
  app_package: string;
  instructions: string;
  credentials: Credential[];
  device_serial: string | null;
  max_turns: number | null;
}

function toValues(project?: Project): ProjectFormValues {
  return {
    name: project?.name ?? "",
    long_term_goal: project?.long_term_goal ?? "",
    app_package: project?.app_package ?? "",
    instructions: project?.instructions ?? "",
    credentials: project?.credentials ?? [],
    device_serial: project?.device_serial ?? null,
    max_turns: project?.max_turns ?? null,
  };
}

interface Props {
  initial?: Project;
  submitLabel: string;
  submitting?: boolean;
  error?: string | null;
  onSubmit: (values: ProjectFormValues) => void;
  secondaryAction?: { label: string; onClick: () => void; danger?: boolean };
}

export function ProjectForm({ initial, submitLabel, submitting, error, onSubmit, secondaryAction }: Props) {
  const [values, setValues] = useState<ProjectFormValues>(() => toValues(initial));
  const [devices, setDevices] = useState<string[]>([]);
  const [packages, setPackages] = useState<string[]>([]);

  useEffect(() => {
    listDevices()
      .then(setDevices)
      .catch(() => setDevices([]));
  }, []);

  useEffect(() => {
    if (!values.device_serial) {
      setPackages([]);
      return;
    }
    listPackages(values.device_serial)
      .then(setPackages)
      .catch(() => setPackages([]));
    // Only re-fetch when the device changes, not on every keystroke elsewhere.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [values.device_serial]);

  const set = <K extends keyof ProjectFormValues>(key: K, value: ProjectFormValues[K]) =>
    setValues((prev) => ({ ...prev, [key]: value }));

  const setCredential = (index: number, field: keyof Credential, value: string) =>
    setValues((prev) => ({
      ...prev,
      credentials: prev.credentials.map((c, i) => (i === index ? { ...c, [field]: value } : c)),
    }));

  const addCredential = () =>
    setValues((prev) => ({ ...prev, credentials: [...prev.credentials, { key: "", value: "" }] }));

  const removeCredential = (index: number) =>
    setValues((prev) => ({ ...prev, credentials: prev.credentials.filter((_, i) => i !== index) }));

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!values.name.trim() || !values.long_term_goal.trim()) return;
    onSubmit({
      ...values,
      name: values.name.trim(),
      long_term_goal: values.long_term_goal.trim(),
      credentials: values.credentials.filter((c) => c.key.trim() && c.value),
    });
  };

  return (
    <form className="form-grid card" onSubmit={handleSubmit}>
      <div className="field">
        <label className="field-label" htmlFor="pf-name">
          Project name
        </label>
        <input
          id="pf-name"
          type="text"
          placeholder="Checkout flow"
          value={values.name}
          onChange={(e) => set("name", e.target.value)}
        />
      </div>

      <div className="field">
        <label className="field-label" htmlFor="pf-goal">
          Long-term goal
        </label>
        <textarea
          id="pf-goal"
          placeholder="Thoroughly test the checkout flow end to end, including edge cases like expired promo codes, out-of-stock items, and payment failures."
          rows={4}
          value={values.long_term_goal}
          onChange={(e) => set("long_term_goal", e.target.value)}
        />
        <span className="field-hint">
          The mission this project pursues across many sessions -- not what one run needs to finish.
        </span>
      </div>

      <div className="field">
        <label className="field-label" htmlFor="pf-device">
          Default device
        </label>
        <select
          id="pf-device"
          value={values.device_serial ?? ""}
          onChange={(e) => set("device_serial", e.target.value || null)}
        >
          <option value="">Auto-detect at run time</option>
          {devices.map((d) => (
            <option key={d} value={d}>
              {d}
            </option>
          ))}
        </select>
      </div>

      <div className="field">
        <label className="field-label" htmlFor="pf-app">
          App under test
        </label>
        {packages.length > 0 ? (
          <select id="pf-app" value={values.app_package} onChange={(e) => set("app_package", e.target.value)}>
            <option value="">Select a package</option>
            {packages.map((p) => (
              <option key={p} value={p}>
                {p}
              </option>
            ))}
          </select>
        ) : (
          <input
            id="pf-app"
            type="text"
            placeholder="com.example.app"
            value={values.app_package}
            onChange={(e) => set("app_package", e.target.value)}
          />
        )}
        <span className="field-hint">
          {values.device_serial ? "Picked from packages installed on the selected device." : "Select a device to pick from installed packages, or type one directly."}
        </span>
      </div>

      <div className="field">
        <label className="field-label" htmlFor="pf-instructions">
          Standing instructions
        </label>
        <textarea
          id="pf-instructions"
          placeholder="Always use the staging build. Skip the onboarding tutorial if it appears."
          rows={3}
          value={values.instructions}
          onChange={(e) => set("instructions", e.target.value)}
        />
      </div>

      <div className="field">
        <span className="field-label">Login info</span>
        <div className="credential-list">
          {values.credentials.map((cred, i) => (
            <div className="credential-row" key={i}>
              <input
                type="text"
                placeholder="key (e.g. username)"
                value={cred.key}
                onChange={(e) => setCredential(i, "key", e.target.value)}
              />
              <input
                type="password"
                placeholder="value"
                value={cred.value}
                onChange={(e) => setCredential(i, "value", e.target.value)}
              />
              <button type="button" className="btn btn-tertiary btn-sm" onClick={() => removeCredential(i)}>
                Remove
              </button>
            </div>
          ))}
        </div>
        <button type="button" className="btn btn-secondary btn-sm" style={{ alignSelf: "flex-start" }} onClick={addCredential}>
          Add credential
        </button>
        <span className="field-hint">
          Stored locally in plain text and given to the model in-context so it can log in. Values are redacted out of
          saved run reports.
        </span>
      </div>

      <div className="field">
        <label className="field-label" htmlFor="pf-max-turns">
          Max tool calls per session (optional)
        </label>
        <input
          id="pf-max-turns"
          type="number"
          min={1}
          placeholder="Defaults to the server setting"
          value={values.max_turns ?? ""}
          onChange={(e) => set("max_turns", e.target.value ? Number(e.target.value) : null)}
        />
      </div>

      <div className="form-actions">
        <button type="submit" className="btn btn-primary" disabled={submitting || !values.name.trim() || !values.long_term_goal.trim()}>
          {submitting ? "Saving…" : submitLabel}
        </button>
        {secondaryAction && (
          <button
            type="button"
            className={secondaryAction.danger ? "btn btn-danger" : "btn btn-tertiary"}
            onClick={secondaryAction.onClick}
          >
            {secondaryAction.label}
          </button>
        )}
        {error && <p className="form-error">{error}</p>}
      </div>
    </form>
  );
}
