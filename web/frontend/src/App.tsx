import { useCallback, useEffect, useMemo, useState } from "react";
import "./App.css";
import { ApiError, listDevices, listRuns, startRun } from "./api";
import { LiveScreen } from "./components/LiveScreen";
import { Sidebar } from "./components/Sidebar";
import { Timeline } from "./components/Timeline";
import { VerdictBanner } from "./components/VerdictBanner";
import { useRunEvents } from "./hooks/useRunEvents";
import type { RunSummary } from "./types";

function App() {
  const [devices, setDevices] = useState<string[]>([]);
  const [selectedDevice, setSelectedDevice] = useState<string | null>(null);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const { events } = useRunEvents(activeRunId);
  const finishedEvent = useMemo(() => events.find((e) => e.type === "run_finished") ?? null, [events]);

  const refreshRuns = useCallback(async () => {
    try {
      const data = await listRuns();
      setRuns(data);
      const running = data.find((r) => r.status === "running");
      if (running) {
        setActiveRunId((current) => current ?? running.run_id);
      }
    } catch {
      // best-effort refresh; keep whatever list we already had
    }
  }, []);

  useEffect(() => {
    listDevices()
      .then((list) => {
        setDevices(list);
        setSelectedDevice((current) => current ?? list[0] ?? null);
      })
      .catch(() => setDevices([]));
    refreshRuns();
  }, [refreshRuns]);

  useEffect(() => {
    if (!finishedEvent) return;
    // give the backend a beat to finish writing run.json before refetching
    const timer = setTimeout(refreshRuns, 500);
    return () => clearTimeout(timer);
  }, [finishedEvent, refreshRuns]);

  const handleStartRun = useCallback(
    async (goal: string, appPackage: string) => {
      setStarting(true);
      setError(null);
      try {
        const response = await startRun({
          goal,
          device: selectedDevice,
          app: appPackage || null,
        });
        setActiveRunId(response.run_id);
        refreshRuns();
      } catch (err) {
        setError(err instanceof ApiError ? err.message : "Failed to start run");
      } finally {
        setStarting(false);
      }
    },
    [selectedDevice, refreshRuns],
  );

  const runInFlight = Boolean(activeRunId) && !finishedEvent;

  return (
    <div className="app-shell">
      <Sidebar
        devices={devices}
        selectedDevice={selectedDevice}
        onSelectDevice={setSelectedDevice}
        runs={runs}
        onStartRun={handleStartRun}
        starting={starting}
        error={error}
        disabled={!selectedDevice || runInFlight}
      />
      <main className="main-panel">
        <LiveScreen serial={selectedDevice} />
        <VerdictBanner finishedEvent={finishedEvent} />
      </main>
      <aside className="timeline-panel">
        <Timeline events={events} />
      </aside>
    </div>
  );
}

export default App;
