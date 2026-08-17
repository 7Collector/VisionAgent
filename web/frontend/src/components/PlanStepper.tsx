import type { PlanStep } from "../types";
import { Icon } from "../umbra";

interface Props {
  plan: PlanStep[];
}

function StepIcon({ status }: { status: PlanStep["status"] }) {
  if (status === "done") return <Icon name="circle-check" size={14} className="plan-step-icon" />;
  if (status === "active") return <span className="plan-step-icon" />;
  return <Icon name="circle" size={14} className="plan-step-icon" />;
}

/** Checklist rendering of the mission plan -- done steps checked, the
 * current step ringed in accent, future steps muted. Replaces the old
 * plain-text PlanPanel. */
export function PlanStepper({ plan }: Props) {
  return (
    <div className="u-card">
      <p className="plan-stepper-eyebrow">Plan</p>
      {plan.length === 0 ? (
        <p className="u-hint">No plan yet.</p>
      ) : (
        plan.map((step, i) => (
          <div key={i} className={`plan-step-row status-${step.status}`}>
            <StepIcon status={step.status} />
            <span className="plan-step-description">{step.description}</span>
          </div>
        ))
      )}
    </div>
  );
}
