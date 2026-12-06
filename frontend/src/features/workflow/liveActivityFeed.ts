import { useEffect, useRef, useState } from "react";
import { api } from "../../api/api";

/** One readable step of the live protocol (GET /api/projects/{id}/activity). */
export type LiveEvent = {
  seq: number;
  at: number;
  level: "info" | "success" | "warning" | "error" | "stage" | "request";
  title: string;
  label?: string;
  target?: string;
  detail?: string;
  text?: string;
  text_length?: number;
  call_id?: string;
};

/** A model call that is still waiting, reasoning or answering. */
export type LiveCall = {
  id: string;
  label: string;
  target?: string | null;
  input?: string | null;
  started_at: number;
  attempt_started_at: number;
  last_event_at: number;
  phase: "waiting" | "reasoning" | "answering";
  attempt: number;
  drops: number;
  reasoning_chars: number;
  answer_chars: number;
  reasoning_tail: string;
  answer_tail: string;
};

/** How the run's Copilot client currently reaches the model. */
export type LiveTransport = {
  in_use: "websocket" | "http" | null;
  open_websockets?: number;
  last_pong_age_seconds?: number | null;
  fallback_reason?: string | null;
};

export type LiveSnapshot = {
  run_id: string | null;
  seq: number;
  now: number;
  started_at: number | null;
  finished_at: number | null;
  last_activity_at: number | null;
  missed: number;
  events: LiveEvent[];
  calls: LiveCall[];
  counters: Record<string, number>;
  transport?: LiveTransport | null;
};

export type LiveState = {
  runId: string | null;
  events: LiveEvent[];
  calls: LiveCall[];
  counters: Record<string, number>;
  lastActivity: number | null;
  finished: number | null;
  transport: LiveTransport | null;
  /** Server clock minus browser clock, so timers tick locally every second. */
  offset: number;
};

const MAX_EVENTS = 400;
const empty: LiveState = {
  runId: null, events: [], calls: [], counters: {}, lastActivity: null, finished: null, transport: null, offset: 0,
};

export function mergeSnapshot(state: LiveState, next: LiveSnapshot, receivedAt: number): LiveState {
  const sameRun = state.runId === next.run_id;
  const known = sameRun ? state.events : [];
  const seen = new Set(known.map(e => e.seq));
  const events = [...known, ...next.events.filter(e => !seen.has(e.seq))].slice(-MAX_EVENTS);
  return {
    runId: next.run_id,
    events,
    calls: next.calls,
    counters: next.counters,
    lastActivity: next.last_activity_at,
    finished: next.finished_at,
    transport: next.transport ?? null,
    offset: next.now - receivedAt,
  };
}

/** Poll the live protocol about once a second while the run is active. */
export function useLiveActivity(projectId: string, running: boolean, runId?: string | null) {
  const [state, setState] = useState<LiveState>(empty);
  const [now, setNow] = useState(() => Date.now());
  const latest = useRef(state);
  latest.current = state;
  useEffect(() => {
    const controller = new AbortController();
    let pending = false;
    async function load() {
      if (pending) return;
      pending = true;
      try {
        const current = latest.current;
        const after = current.events.at(-1)?.seq ?? 0;
        const next = await api<LiveSnapshot>(
          `/api/projects/${projectId}/activity?after=${after}`, { signal: controller.signal },
        );
        if (controller.signal.aborted) return;
        if (next.run_id !== current.runId && after > 0) {
          // A new run started: load its protocol from the beginning.
          pending = false;
          latest.current = { ...empty };
          return void load();
        }
        setState(prev => mergeSnapshot(prev.runId === current.runId ? prev : empty, next, Date.now()));
        setNow(Date.now());
      } catch {
        // The progress panel already reports a lost local server connection.
      } finally {
        pending = false;
      }
    }
    void load();
    const timer = running ? window.setInterval(load, 1000) : undefined;
    const clock = running ? window.setInterval(() => setNow(Date.now()), 1000) : undefined;
    return () => {
      controller.abort();
      clearInterval(timer);
      clearInterval(clock);
    };
  }, [projectId, running, runId]);
  return { ...state, now: now + state.offset };
}

export function formatDuration(ms: number) {
  const seconds = Math.max(0, Math.round(ms / 1000));
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes} min ${String(seconds % 60).padStart(2, "0")} s`;
}
