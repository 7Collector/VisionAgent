import { useMemo } from "react";
import type { RunEvent } from "../types";

interface ToolCallItem {
  kind: "tool_call";
  index: number;
  toolName: string;
  args: Record<string, unknown>;
  ok?: boolean;
  message?: string;
  frame?: string | null;
  finished: boolean;
}

interface TextItem {
  kind: "text";
  key: string;
  text: string;
}

interface FindingItem {
  kind: "finding";
  key: string;
  severity: string;
  summary: string;
  detail: string;
}

type Item = ToolCallItem | TextItem | FindingItem;

function buildTimeline(events: RunEvent[]): Item[] {
  const items: Item[] = [];
  const toolCalls = new Map<number, ToolCallItem>();
  let textBuffer = "";
  let textKeyCounter = 0;

  const flushText = () => {
    if (textBuffer.trim()) {
      items.push({ kind: "text", key: `text-${textKeyCounter++}`, text: textBuffer });
    }
    textBuffer = "";
  };

  for (const event of events) {
    switch (event.type) {
      case "model_text":
        textBuffer += String(event.data.text ?? "");
        break;
      case "tool_call_started": {
        flushText();
        const index = Number(event.data.index);
        const item: ToolCallItem = {
          kind: "tool_call",
          index,
          toolName: String(event.data.tool_name ?? ""),
          args: (event.data.args as Record<string, unknown>) ?? {},
          finished: false,
        };
        toolCalls.set(index, item);
        items.push(item);
        break;
      }
      case "tool_call_finished": {
        const index = Number(event.data.index);
        const item = toolCalls.get(index);
        if (item) {
          item.ok = Boolean(event.data.result_ok);
          item.message = String(event.data.result_message ?? "");
          item.frame = (event.data.frame as string | null) ?? null;
          item.finished = true;
        }
        break;
      }
      case "finding":
        flushText();
        items.push({
          kind: "finding",
          key: `finding-${items.length}`,
          severity: String(event.data.severity ?? "medium"),
          summary: String(event.data.summary ?? ""),
          detail: String(event.data.detail ?? ""),
        });
        break;
      case "run_finished":
        flushText();
        break;
      default:
        break;
    }
  }
  flushText();
  return items;
}

interface Props {
  events: RunEvent[];
}

export function Timeline({ events }: Props) {
  const items = useMemo(() => buildTimeline(events), [events]);

  if (items.length === 0) {
    return <div className="timeline-empty">Start a run to see it act here.</div>;
  }

  return (
    <div className="timeline">
      {items.map((item) => {
        if (item.kind === "text") {
          return (
            <div key={item.key} className="timeline-text">
              {item.text}
            </div>
          );
        }
        if (item.kind === "finding") {
          return (
            <div key={item.key} className={`timeline-finding severity-${item.severity}`}>
              <div className="finding-head">
                <span className="finding-severity">{item.severity.toUpperCase()}</span>
                <span className="finding-summary">{item.summary}</span>
              </div>
              {item.detail && <p className="finding-detail">{item.detail}</p>}
            </div>
          );
        }
        return (
          <div
            key={item.index}
            className={`timeline-tool-call ${item.finished ? (item.ok ? "ok" : "fail") : "pending"}`}
          >
            {item.frame && <img className="timeline-frame" src={`data:image/jpeg;base64,${item.frame}`} alt="" />}
            <div className="timeline-tool-body">
              <div className="timeline-tool-name">
                <span>
                  {item.index + 1}. {item.toolName}
                </span>
                {item.finished && (
                  <span className={`tool-status ${item.ok ? "ok" : "fail"}`}>{item.ok ? "ok" : "failed"}</span>
                )}
              </div>
              {Object.keys(item.args).length > 0 && (
                <code className="timeline-args">{JSON.stringify(item.args)}</code>
              )}
              {item.message && <div className="timeline-message">{item.message}</div>}
            </div>
          </div>
        );
      })}
    </div>
  );
}
