import { useMemo } from "react";
import type { PlanStep, RunEvent } from "../types";

interface Props {
  events: RunEvent[];
}

function latestPlan(events: RunEvent[]): PlanStep[] | null {
  for (let i = events.length - 1; i >= 0; i--) {
    const event = events[i];
    if (event.type === "plan_updated") {
      return (event.data.plan as PlanStep[]) ?? [];
    }
  }
  return null;
}

export function PlanPanel({ events }: Props) {
  const plan = useMemo(() => latestPlan(events), [events]);

  if (plan === null) return null;

  return (
    <div className="card">
      <div className="card-title">Mission plan</div>
      {plan.length === 0 ? (
        <p className="field-hint">No steps yet.</p>
      ) : (
        <ul className="plan-list">
          {plan.map((step, i) => (
            <li key={i} className={`plan-step status-${step.status}`}>
              <span className={`plan-step-status status-${step.status}`}>{step.status}</span>
              <span className="plan-step-description">{step.description}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
