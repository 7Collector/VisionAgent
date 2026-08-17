import { useEffect, useState, type FormEvent } from "react";
import { listDevices } from "../api";
import type { Credential, Project } from "../types";
import { AppCombobox } from "./AppCombobox";

export interface ProjectFormValues {
  name: string;
  app_package: string;
  credentials: Credential[];
  device_serial: string | null;
  max_turns: number | null;
}

function toValues(project?: Project): ProjectFormValues {
  return {
    name: project?.name ?? "",
    app_package: project?.app_package ?? "",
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

/** Project-level settings shared across all of its workflows: name, app,
 * device, credentials. Mission goals live on Workflow (see WorkflowForm). */
export function ProjectForm({ initial, submitLabel, submitting, error, onSubmit, secondaryAction }: Props) {
  const [values, setValues] = useState<ProjectFormValues>(() => toValues(initial));
  const [devices, setDevices] = useState<string[]>([]);

  useEffect(() => {
    listDevices()
      .then(setDevices)
      .catch(() => setDevices([]));
  }, []);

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
    if (!values.name.trim()) return;
    onSubmit({
      ...values,
      name: values.name.trim(),
      credentials: values.credentials.filter((c) => c.key.trim() && c.value),
    });
  };

  return (
    <form className="form-grid u-card" onSubmit={handleSubmit}>
      <div className="u-field">
        <label className="u-label" htmlFor="pf-name">
          Project name
        </label>
        <input
          id="pf-name"
          className="u-input"
          type="text"
          placeholder="Acme Shopping"
          value={values.name}
          onChange={(e) => set("name", e.target.value)}
        />
      </div>

      <div className="u-field">
        <label className="u-label" htmlFor="pf-device">
          Default device
        </label>
        <select
          id="pf-device"
          className="u-input u-select"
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

      <AppCombobox
        serial={values.device_serial}
        value={values.app_package}
        onChange={(packageId) => set("app_package", packageId)}
      />

      <div className="u-field">
        <span className="u-label">Login info</span>
        <div className="credential-list">
          {values.credentials.map((cred, i) => (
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
        <span className="u-hint">
          Stored locally in plain text and given to the model in-context so it can log in. Values are redacted out
          of saved run reports.
        </span>
      </div>

      <div className="u-field">
        <label className="u-label" htmlFor="pf-max-turns">
          Max tool calls per session (optional)
        </label>
        <input
          id="pf-max-turns"
          className="u-input"
          type="number"
          min={1}
          placeholder="Defaults to the server setting"
          value={values.max_turns ?? ""}
          onChange={(e) => set("max_turns", e.target.value ? Number(e.target.value) : null)}
        />
      </div>

      <div className="form-actions">
        <button type="submit" className="u-btn u-btn--primary u-btn--md" disabled={submitting || !values.name.trim()}>
          {submitting ? "Saving…" : submitLabel}
        </button>
        {secondaryAction && (
          <button
            type="button"
            className={`u-btn u-btn--md ${secondaryAction.danger ? "u-btn--danger" : "u-btn--tertiary"}`}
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
