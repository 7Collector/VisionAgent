import type { RunEvent, TraceEntry } from "../types";

export interface TurnChip {
  index: number;
  toolName: string;
  args: Record<string, unknown>;
  ok?: boolean;
  message?: string;
  frameUrl?: string | null;
  finished: boolean;
  noVisibleChange?: boolean;
  hint?: string;
}

export interface Turn {
  step: number;
  timestamp: number;
  text: string;
  chips: TurnChip[];
}

function ensureTurn(turns: Map<number, Turn>, step: number, timestamp: number): Turn {
  let turn = turns.get(step);
  if (!turn) {
    turn = { step, timestamp, text: "", chips: [] };
    turns.set(step, turn);
  }
  return turn;
}

/** Builds the turn-grouped feed from a live run's event stream (see
 * core/session.py's `_step`: a new turn opens each time model commentary
 * resumes after at least one tool call). */
export function buildTurnsFromEvents(events: RunEvent[]): Turn[] {
  const turns = new Map<number, Turn>();
  const chipsByIndex = new Map<number, TurnChip>();

  for (const event of events) {
    const step = typeof event.data.step === "number" ? event.data.step : 0;
    const timestampMs = event.timestamp * 1000;
    switch (event.type) {
      case "model_text": {
        const turn = ensureTurn(turns, step, timestampMs);
        turn.text += String(event.data.text ?? "");
        break;
      }
      case "tool_call_started": {
        const turn = ensureTurn(turns, step, timestampMs);
        const index = Number(event.data.index);
        const chip: TurnChip = {
          index,
          toolName: String(event.data.tool_name ?? ""),
          args: (event.data.args as Record<string, unknown>) ?? {},
          finished: false,
        };
        chipsByIndex.set(index, chip);
        turn.chips.push(chip);
        break;
      }
      case "tool_call_finished": {
        const index = Number(event.data.index);
        const chip = chipsByIndex.get(index);
        if (chip) {
          chip.ok = Boolean(event.data.result_ok);
          chip.message = String(event.data.result_message ?? "");
          const frame = event.data.frame as string | null;
          chip.frameUrl = frame ? `data:image/jpeg;base64,${frame}` : null;
          chip.noVisibleChange = Boolean(event.data.no_visible_change);
          chip.hint = (event.data.hint as string | null) ?? undefined;
          chip.finished = true;
        }
        break;
      }
      default:
        break;
    }
  }

  return [...turns.values()].sort((a, b) => a.step - b.step);
}

export interface UserMessage {
  key: string;
  timestamp: number;
  text: string;
}

export type FeedItem = { key: string; timestamp: number; kind: "turn"; turn: Turn } | { key: string; timestamp: number; kind: "message"; message: UserMessage };

/** Merges the turn-grouped feed with queued user messages (see
 * web/runs.py's RunManager.send_message) into one timestamp-sorted list for
 * the live chat pane. Messages aren't tied to a step the way tool calls are,
 * so they're kept as standalone items rather than folded into a Turn. */
export function buildFeedItems(events: RunEvent[]): FeedItem[] {
  const turns = buildTurnsFromEvents(events);
  const items: FeedItem[] = turns.map((turn) => ({
    key: `turn-${turn.step}`,
    timestamp: turn.timestamp,
    kind: "turn" as const,
    turn,
  }));

  events.forEach((event, i) => {
    if (event.type !== "user_message") return;
    const timestamp = event.timestamp * 1000;
    items.push({
      key: `message-${i}`,
      timestamp,
      kind: "message" as const,
      message: { key: `message-${i}`, timestamp, text: String(event.data.text ?? "") },
    });
  });

  return items.sort((a, b) => a.timestamp - b.timestamp);
}

/** Same grouping, reconstructed from a finished run's persisted trace
 * (TraceEntry.step/.preceding_text) -- so a finished run's view and
 * report.html read as the same product as the live feed. */
export function buildTurnsFromTrace(trace: TraceEntry[], runId: string): Turn[] {
  const turns = new Map<number, Turn>();

  for (const entry of trace) {
    const turn = ensureTurn(turns, entry.step, entry.timestamp * 1000);
    if (entry.preceding_text && !turn.text) {
      turn.text = entry.preceding_text;
    }
    const frame = (entry as TraceEntry & { frame?: string | null }).frame;
    turn.chips.push({
      index: entry.index,
      toolName: entry.tool_name,
      args: entry.args,
      ok: entry.result_ok,
      message: entry.result_message,
      frameUrl: frame ? `/runs/${runId}/${frame}` : null,
      finished: true,
      noVisibleChange: entry.no_visible_change,
      hint: entry.hint || undefined,
    });
  }

  return [...turns.values()].sort((a, b) => a.step - b.step);
}
