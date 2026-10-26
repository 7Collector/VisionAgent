import { useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent, KeyboardEvent } from "react";
import { Link, useParams } from "react-router-dom";
import { getRun, sendRunMessage } from "../api";
import { useRunEvents } from "../hooks/useRunEvents";
import { buildFeedItems, buildTurnsFromTrace, type FeedItem, type TurnChip } from "../lib/turns";
import type { PlanStep, RunDetail } from "../types";
import { Button, Input } from "../umbra";
import { LiveScreen } from "./LiveScreen";
import { PlanStepper } from "./PlanStepper";
import { JumpToLatest } from "./JumpToLatest";
import { TurnCard } from "./TurnCard";
import { UserMessageBubble } from "./UserMessageBubble";
import { VerdictBanner } from "./VerdictBanner";

function latestPlan(events: { type: string; data: Record<string, unknown> }[]): PlanStep[] {
  for (let i = events.length - 1; i >= 0; i--) {
    if (events[i].type === "plan_updated") return (events[i].data.plan as PlanStep[]) ?? [];
  }
  return [];
}

function formatDuration(totalS: number): string {
  const m = Math.floor(totalS / 60);
  const s = Math.round(totalS % 60);
  if (m === 0) return `${s}s`;
  if (m < 60) return `${m}m ${s.toString().padStart(2, "0")}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

/** Ticks once per second while `active` -- drives the live elapsed clock. */
function useElapsed(startedMs: number | null, active: boolean): number | null {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [active]);
  if (!startedMs || Number.isNaN(startedMs)) return null;
  return Math.max(0, (now - startedMs) / 1000);
}

function describeAction(chip: TurnChip | undefined): string {
  if (!chip) return "acting…";
  const args = chip.args ?? {};
  const target =
    args.element_id != null
      ? `element ${args.element_id}`
      : args.direction != null
        ? String(args.direction)
        : args.key != null
          ? String(args.key)
          : args.package != null
            ? String(args.package)
            : "";
  const suffix = target ? ` · ${target}` : "";
  return `${chip.toolName}${suffix}…`;
}

export function RunView() {
  const { runId } = useParams<{ runId: string }>();
  const [run, setRun] = useState<RunDetail | null>(null);
  const [autoScroll, setAutoScroll] = useState(true);
  const [messageText, setMessageText] = useState("");
  const [sending, setSending] = useState(false);
  const chatScrollRef = useRef<HTMLDivElement | null>(null);

  const isLive = run?.status === "running" || run?.status === "queued";
  const { events } = useRunEvents(isLive ? (runId ?? null) : null);
  const startedRunning = useMemo(() => events.some((e) => e.type === "run_started"), [events]);
  const finishedEvent = useMemo(() => events.find((e) => e.type === "run_finished") ?? null, [events]);

  useEffect(() => {
    if (!runId) return;
    getRun(runId)
      .then(setRun)
      .catch(() => setRun(null));
  }, [runId]);

  // Poll while queued so the "N waiting ahead" position stays current, and
  // so we notice promotion even before the first event arrives.
  useEffect(() => {
    if (!runId || run?.status !== "queued") return;
    const interval = setInterval(() => getRun(runId).then(setRun).catch(() => {}), 3000);
    return () => clearInterval(interval);
  }, [runId, run?.status]);

  useEffect(() => {
    if (!finishedEvent || !runId) return;
    const timer = setTimeout(() => getRun(runId).then(setRun).catch(() => {}), 500);
    return () => clearTimeout(timer);
  }, [finishedEvent, runId]);

  const finishedTurns = useMemo(
    () => (run?.trace && !isLive ? buildTurnsFromTrace(run.trace, runId ?? "") : []),
    [run, runId, isLive]
  );
  const feedItems: FeedItem[] = useMemo(() => (isLive ? buildFeedItems(events) : []), [isLive, events]);

  useEffect(() => {
    const el = chatScrollRef.current;
    if (!el) return;
    function onScroll() {
      const distanceFromBottom = el!.scrollHeight - el!.scrollTop - el!.clientHeight;
      setAutoScroll(distanceFromBottom < 80);
    }
    el.addEventListener("scroll", onScroll, { passive: true });
    return () => el.removeEventListener("scroll", onScroll);
  }, [isLive]);

  useEffect(() => {
    const el = chatScrollRef.current;
    if (autoScroll && el) el.scrollTo({ top: el.scrollHeight });
  }, [feedItems, autoScroll]);

  // Hooks must run unconditionally -- derive nullable values instead of
  // bailing out before them.
  const isLiveRun = Boolean(run && (run.status === "running" || run.status === "queued"));
  const runStartedMs = ((run?.started_at ?? Date.now() / 1000) as number) * 1000;
  const elapsedS = useElapsed(runStartedMs, isLiveRun);

  if (!runId) return null;
  if (!run) {
    return <p className="u-hint">Loading…</p>;
  }

  const liveSerial = run.serial ?? run.device?.serial ?? null;
  const plan = latestPlan(events);
  const effectiveStatus = run.status === "queued" && startedRunning ? "running" : run.status;
  const canSendMessage = isLive && startedRunning && !finishedEvent;

  // Live stats
  const liveToolCalls = events.filter((e) => e.type === "tool_call_started").length;
  const liveFindings = events.filter((e) => e.type === "finding").length;
  const lastStartedAction = [...events].reverse().find((e) => e.type === "tool_call_started");
  const lastChip = lastStartedAction
    ? feedItems
        .flatMap((it) => (it.kind === "turn" ? it.turn.chips : []))
        .find((c) => c.index === Number(lastStartedAction.data.index))
    : undefined;

  async function handleSendMessage(e: FormEvent) {
    e.preventDefault();
    const text = messageText.trim();
    if (!runId || !text || sending) return;
    setSending(true);
    try {
      await sendRunMessage(runId, text);
      setMessageText("");
    } catch {
      // Best-effort -- leave the draft in place so the user can retry.
    } finally {
      setSending(false);
    }
  }

  function handleMessageKeyDown(e: KeyboardEvent<HTMLTextAreaElement | HTMLInputElement>) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      handleSendMessage(e as unknown as FormEvent);
    }
  }

  return (
    <>
      <div className="page-header">
        <div>
          {run.project_id ? (
            <Link
              to={`/app/projects/${run.project_id}${run.workflow_id ? `?workflow=${run.workflow_id}` : ""}`}
              className="breadcrumb"
            >
              ← Back to project
            </Link>
          ) : (
            <Link to="/app/runs" className="breadcrumb">
              ← Goal runs
            </Link>
          )}
          <h1 className="page-title">
            {effectiveStatus === "running" ? "Run in progress" : effectiveStatus === "queued" ? "Queued" : "Run"}
          </h1>
          <p className="page-subtitle mono">{run.goal}</p>
        </div>
      </div>

      {(isLive || run.outcome) && (
        <div className="run-stats-strip">
          {elapsedS != null && (
            <span className="run-stat">
              <span className={`run-stat-value ${isLive && !finishedEvent ? "mono" : ""}`}>
                {finishedEvent || !isLive ? formatDuration(run.duration_s ?? elapsedS) : formatDuration(elapsedS)}
              </span>
              <span className="run-stat-label">{isLive && !finishedEvent ? "elapsed" : "duration"}</span>
            </span>
          )}
          <span className="run-stat">
            <span className="run-stat-value mono">
              {isLive && !finishedEvent ? liveToolCalls : (run.tool_calls_used ?? finishedTurns.reduce((n, t) => n + t.chips.length, 0))}
            </span>
            <span className="run-stat-label">actions</span>
          </span>
          <span className={`run-stat${(isLive && !finishedEvent ? liveFindings : (run.findings?.length ?? 0)) > 0 ? " run-stat--accent" : ""}`}>
            <span className="run-stat-value mono">
              {isLive && !finishedEvent ? liveFindings : (run.findings?.length ?? 0)}
            </span>
            <span className="run-stat-label">findings</span>
          </span>
          {run.model && (
            <span className="run-stat">
              <span className="run-stat-value run-stat-value--soft mono">{run.model}</span>
              <span className="run-stat-label">model</span>
            </span>
          )}
          {liveSerial && (
            <span className="run-stat">
              <span className="run-stat-value run-stat-value--soft mono">{liveSerial}</span>
              <span className="run-stat-label">device</span>
            </span>
          )}
        </div>
      )}

      {run.status === "queued" && !startedRunning && (
        <div className="verdict-banner" style={{ marginBottom: "var(--space-lg)" }}>
          <span className="verdict-label" style={{ background: "var(--surface-3)", color: "var(--ink-subtle)" }}>
            QUEUED
          </span>
          <span className="verdict-summary">
            {run.queue_position != null
              ? `${run.queue_position} run${run.queue_position === 1 ? "" : "s"} ahead of this one on this device.`
              : "Waiting for the device to free up."}
          </span>
        </div>
      )}

      {isLive ? (
        <div className="run-workspace">
          <div className="run-workspace-chat">
            <div className="run-workspace-chat-scroll" ref={chatScrollRef}>
              <VerdictBanner finishedEvent={finishedEvent} />
              <div className="agent-feed" style={{ marginTop: finishedEvent ? "var(--space-md)" : 0 }}>
                {feedItems.length === 0 ? (
                  <div className="feed-empty">Waiting for the agent to act…</div>
                ) : (
                  feedItems.map((item) =>
                    item.kind === "turn" ? (
                      <TurnCard key={item.key} turn={item.turn} runStartedAt={runStartedMs} />
                    ) : (
                      <UserMessageBubble key={item.key} message={item.message} />
                    )
                  )
                )}
                {!finishedEvent && startedRunning && (
                  <div className="feed-status-row">
                    <span className="status-dot status-live" />
                    {describeAction(lastChip)}
                  </div>
                )}
              </div>
              {!autoScroll && (
                <JumpToLatest
                  onClick={() =>
                    chatScrollRef.current?.scrollTo({ top: chatScrollRef.current.scrollHeight, behavior: "smooth" })
                  }
                />
              )}
            </div>
            {canSendMessage && (
              <form className="run-workspace-message-box" onSubmit={handleSendMessage}>
                <Input
                  multiline
                  placeholder="Send a message to the agent…"
                  value={messageText}
                  onChange={(e) => setMessageText(e.target.value)}
                  onKeyDown={handleMessageKeyDown}
                  disabled={sending}
                />
                <Button type="submit" variant="secondary" size="sm" disabled={sending || !messageText.trim()}>
                  Send
                </Button>
              </form>
            )}
          </div>
          <div className="run-workspace-canvas">
            <LiveScreen serial={liveSerial} className="run-workspace-live-screen" />
          </div>
          <div className="run-workspace-plan">
            <PlanStepper plan={plan} />
          </div>
        </div>
      ) : (
        <div>
          {run.outcome && (
            <div
              className={`verdict-banner verdict-banner-${run.outcome.verdict}`}
              style={{ marginBottom: "var(--space-md)" }}
            >
              <span className="verdict-label">{run.outcome.verdict.toUpperCase()}</span>
              <span className="verdict-summary">{run.outcome.summary}</span>
              {run.aborted_reason && <span className="verdict-aborted">Aborted: {run.aborted_reason}</span>}
            </div>
          )}
          <div className="page-header" style={{ margin: "var(--space-lg) 0 var(--space-md)" }}>
            <p className="section-eyebrow" style={{ margin: 0 }}>
              Agent feed
            </p>
            <a
              className="u-btn u-btn--secondary u-btn--sm"
              href={`/runs/${run.run_id}/report.html`}
              target="_blank"
              rel="noreferrer"
            >
              Open full report ↗
            </a>
          </div>
          <div className="agent-feed">
            {finishedTurns.length === 0 ? (
              <div className="feed-empty">No steps recorded.</div>
            ) : (
              finishedTurns.map((turn) => <TurnCard key={turn.step} turn={turn} runStartedAt={runStartedMs} />)
            )}
          </div>
        </div>
      )}
    </>
  );
}
