import type { Turn } from "../lib/turns";
import { Icon } from "../umbra";
import { ActionChip } from "./ActionChip";
import { FindingInset } from "./FindingInset";

function formatElapsed(turnMs: number, startedAtMs: number): string {
  const totalSeconds = Math.max(0, Math.floor((turnMs - startedAtMs) / 1000));
  const m = Math.floor(totalSeconds / 60)
    .toString()
    .padStart(2, "0");
  const s = (totalSeconds % 60).toString().padStart(2, "0");
  return `${m}:${s}`;
}

interface Props {
  turn: Turn;
  /** The run's started_at, in epoch milliseconds (same unit as turn.timestamp). */
  runStartedAt: number;
}

/** One feed entry: a burst of model commentary plus the tool calls it made
 * (see core/session.py's `_step`) -- the unit the redesigned feed groups by,
 * instead of one row per raw tool call. */
export function TurnCard({ turn, runStartedAt }: Props) {
  const actionChips = turn.chips.filter((c) => c.toolName !== "report_finding");
  const findings = turn.chips.filter((c) => c.toolName === "report_finding");

  return (
    <div className="u-card turn-card">
      <div className="turn-card-head">
        <span className="turn-card-avatar">
          <Icon name="bot" size={12} />
        </span>
        <span className="turn-card-meta">
          turn {turn.step} · {formatElapsed(turn.timestamp, runStartedAt)}
        </span>
      </div>
      {turn.text && <p className="turn-card-text">{turn.text}</p>}
      {actionChips.length > 0 && (
        <div className="chip-row">
          {actionChips.map((chip) => (
            <ActionChip key={chip.index} chip={chip} />
          ))}
        </div>
      )}
      {findings.map((chip) => (
        <FindingInset
          key={chip.index}
          severity={(chip.args.severity as "low" | "medium" | "high" | "critical") ?? "medium"}
          summary={String(chip.args.summary ?? "")}
          detail={chip.args.detail ? String(chip.args.detail) : undefined}
        />
      ))}
    </div>
  );
}
