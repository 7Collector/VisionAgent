import { useEffect, useState } from "react";
import { runEventsWsUrl } from "../api";
import type { RunEvent } from "../types";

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
      setEvents((prev) => [...prev, event]);
    };

    return () => ws.close();
  }, [runId]);

  return { events, connected };
}
