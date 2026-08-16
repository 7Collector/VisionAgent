import type { RunEvent } from "../types";

interface Props {
  finishedEvent: RunEvent | null;
}

export function VerdictBanner({ finishedEvent }: Props) {
  if (!finishedEvent) return null;

  const verdict = String(finishedEvent.data.verdict ?? "inconclusive");
  const summary = String(finishedEvent.data.summary ?? "");
  const abortedReason = finishedEvent.data.aborted_reason as string | null;

  return (
    <div className={`verdict-banner verdict-banner-${verdict}`}>
      <span className="verdict-label">{verdict.toUpperCase()}</span>
      <span className="verdict-summary">{summary}</span>
      {abortedReason && <span className="verdict-aborted">Aborted: {abortedReason}</span>}
    </div>
  );
}
