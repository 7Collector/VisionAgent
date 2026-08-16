import type { RunRecord } from "../types";

interface Props {
  memory: RunRecord[];
}

export function MemoryPanel({ memory }: Props) {
  return (
    <div className="card">
      <div className="card-title">What sessions have established</div>
      {memory.length === 0 ? (
        <p className="field-hint">No sessions yet -- start one to begin building this mission's memory.</p>
      ) : (
        <div className="memory-list">
          {[...memory].reverse().map((record) => (
            <div key={record.run_id} className="memory-record">
              <span className={`verdict-badge verdict-${record.verdict}`}>
                <span className="verdict-dot" />
                {record.verdict}
              </span>
              <div className="memory-record-summary">{record.summary}</div>
              {record.notes.length > 0 && (
                <div className="memory-record-notes">{record.notes.join(" · ")}</div>
              )}
              {record.findings.length > 0 && (
                <div className="memory-record-notes">
                  {record.findings.length} finding{record.findings.length === 1 ? "" : "s"}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
