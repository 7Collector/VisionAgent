import type { Severity } from "../types";
import { Icon } from "../umbra";

interface Props {
  severity: Severity;
  summary: string;
  detail?: string;
}

/** report_finding rendered inline inside the turn card it occurred in --
 * left-accent, amber or red by severity -- rather than a flat log row. */
export function FindingInset({ severity, summary, detail }: Props) {
  return (
    <div className={`finding-inset severity-${severity}`}>
      <Icon name="alert-triangle" size={14} className="finding-inset-icon" />
      <div>
        <p className="finding-inset-label">
          Finding <span className="finding-severity">· {severity.toUpperCase()}</span>
        </p>
        <p className="finding-inset-detail">{summary}</p>
        {detail && <p className="finding-inset-detail">{detail}</p>}
      </div>
    </div>
  );
}
