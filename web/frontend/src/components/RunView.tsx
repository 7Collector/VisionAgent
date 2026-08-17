import { useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent, KeyboardEvent } from "react";
import { Link, useParams } from "react-router-dom";
import { getRun, sendRunMessage } from "../api";
import { useRunEvents } from "../hooks/useRunEvents";
import { buildFeedItems, buildTurnsFromTrace, type FeedItem } from "../lib/turns";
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

  // The finished (non-live) branch stays a plain Turn[] -- it's out of scope
  // for the 3-column/message-queue redesign (no live device, no messages).
  const finishedTurns = useMemo(() => (run?.trace ? buildTurnsFromTrace(run.trace, runId ?? "") : []), [run, runId]);
  const feedItems: FeedItem[] = useMemo(() => (isLive ? buildFeedItems(events) : []), [isLive, events]);

  // Auto-scroll and JumpToLatest target the chat pane's own scroll
  // container now, not the page -- each of the 3 columns scrolls
  // independently (see .run-workspace in App.css).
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

  if (!runId) return null;
  if (!run) {
    return <p className="u-hint">Loading…</p>;
  }

  const liveSerial = run.serial ?? run.device?.serial ?? null;
  const plan = latestPlan(events);
  const effectiveStatus = run.status === "queued" && startedRunning ? "running" : run.status;
  const runStartedMs = (run.started_at ?? Date.now() / 1000) * 1000;
  const canSendMessage = isLive && startedRunning && !finishedEvent;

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
            <Link to={`/app/projects/${run.project_id}${run.workflow_id ? `?workflow=${run.workflow_id}` : ""}`} className="breadcrumb">
              ← Back to project
            </Link>
          ) : (
            <Link to="/app" className="breadcrumb">
              ← Projects
            </Link>
          )}
          <h1 className="page-title">
            {effectiveStatus === "running" ? "Run in progress" : effectiveStatus === "queued" ? "Queued" : "Run"}
          </h1>
          <p className="page-subtitle mono">{run.goal}</p>
        </div>
      </div>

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
                    acting…
                  </div>
                )}
              </div>
              {!autoScroll && (
                <JumpToLatest
                  onClick={() => chatScrollRef.current?.scrollTo({ top: chatScrollRef.current.scrollHeight, behavior: "smooth" })}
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
            <div className={`verdict-banner verdict-banner-${run.outcome.verdict}`} style={{ marginBottom: "var(--space-md)" }}>
              <span className="verdict-label">{run.outcome.verdict.toUpperCase()}</span>
              <span className="verdict-summary">{run.outcome.summary}</span>
              {run.aborted_reason && <span className="verdict-aborted">Aborted: {run.aborted_reason}</span>}
            </div>
          )}
          <div className="page-header" style={{ margin: "var(--space-lg) 0 var(--space-md)" }}>
            <p className="section-eyebrow" style={{ margin: 0 }}>
              Agent feed
            </p>
            <a className="u-btn u-btn--secondary u-btn--sm" href={`/runs/${run.run_id}/report.html`} target="_blank" rel="noreferrer">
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
