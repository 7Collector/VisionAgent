import { useEffect, useState } from "react";
import { runEventsWsUrl } from "../api";
import type { RunEvent } from "../types";

// Sessions can now run up to max_turns=120 tool calls, each producing a
// handful of events -- cap how many we keep in state so a long run's
// per-message [...prev, event] copy stays bounded instead of growing with
// the whole run's history. The full, uncapped record always lives in
// run.json/report.html once the run finishes.
const MAX_EVENTS = 500;

export function useRunEvents(runId: string | null): { events: RunEvent[]; connected: boolean } {
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [connected, setConnected] = useState(false);

  useEffect(() => {
    setEvents([]);
    if (!runId) {
      setConnected(false);
      return;
    }

    const ws = new WebSocket(runEventsWsUrl(runId));
    ws.onopen = () => setConnected(true);
    ws.onclose = () => setConnected(false);
    ws.onerror = () => setConnected(false);
    ws.onmessage = (message: MessageEvent<string>) => {
      const event = JSON.parse(message.data) as RunEvent;
      setEvents((prev) => {
        const base = prev.length >= MAX_EVENTS ? prev.slice(prev.length - MAX_EVENTS + 1) : prev;
        return [...base, event];
      });
    };

    return () => ws.close();
  }, [runId]);

  return { events, connected };
}
