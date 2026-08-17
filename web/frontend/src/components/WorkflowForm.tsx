import { useState, type FormEvent } from "react";
import type { Workflow } from "../types";

export interface WorkflowFormValues {
  name: string;
  goal: string;
  instructions: string;
}

function toValues(workflow?: Workflow): WorkflowFormValues {
  return {
    name: workflow?.name ?? "Main",
    goal: workflow?.goal ?? "",
    instructions: workflow?.instructions ?? "",
  };
}

interface Props {
  initial?: Workflow;
  submitLabel: string;
  submitting?: boolean;
  error?: string | null;
  onSubmit: (values: WorkflowFormValues) => void;
  secondaryAction?: { label: string; onClick: () => void; danger?: boolean };
}

/** One workflow's mission: name, long-term goal, standing instructions. */
export function WorkflowForm({ initial, submitLabel, submitting, error, onSubmit, secondaryAction }: Props) {
  const [values, setValues] = useState<WorkflowFormValues>(() => toValues(initial));

  const set = <K extends keyof WorkflowFormValues>(key: K, value: WorkflowFormValues[K]) =>
    setValues((prev) => ({ ...prev, [key]: value }));

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!values.name.trim() || !values.goal.trim()) return;
    onSubmit({ ...values, name: values.name.trim(), goal: values.goal.trim() });
  };

  return (
    <form className="form-grid u-card" onSubmit={handleSubmit}>
      <div className="u-field">
        <label className="u-label" htmlFor="wf-name">
          Workflow name
        </label>
        <input
          id="wf-name"
          className="u-input"
          type="text"
          placeholder="Checkout"
          value={values.name}
          onChange={(e) => set("name", e.target.value)}
        />
      </div>

      <div className="u-field">
        <label className="u-label" htmlFor="wf-goal">
          Long-term goal
        </label>
        <textarea
          id="wf-goal"
          className="u-input u-input--textarea"
          placeholder="Thoroughly test the checkout flow end to end, including edge cases like expired promo codes, out-of-stock items, and payment failures."
          rows={4}
          value={values.goal}
          onChange={(e) => set("goal", e.target.value)}
        />
        <span className="u-hint">The mission this workflow pursues across many sessions -- not what one run needs to finish.</span>
      </div>

      <div className="u-field">
        <label className="u-label" htmlFor="wf-instructions">
          Standing instructions
        </label>
        <textarea
          id="wf-instructions"
          className="u-input u-input--textarea"
          placeholder="Always use the staging build. Skip the onboarding tutorial if it appears."
          rows={3}
          value={values.instructions}
          onChange={(e) => set("instructions", e.target.value)}
        />
      </div>

      <div className="form-actions">
        <button
          type="submit"
          className="u-btn u-btn--primary u-btn--md"
          disabled={submitting || !values.name.trim() || !values.goal.trim()}
        >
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
