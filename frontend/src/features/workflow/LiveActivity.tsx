import { Brain, CircleCheck, CircleX, Flag, Info, LoaderCircle, Send, TriangleAlert } from "lucide-react";
import { useLayoutEffect, useRef } from "react";
import { formatDuration, useLiveActivity, type LiveCall, type LiveEvent, type LiveTransport } from "./liveActivityFeed";

const number = (value: number) => value.toLocaleString("de-DE");
const clock = (at: number) => new Date(at).toLocaleTimeString("de-DE");

function CallStatus({ call, now }: { call: LiveCall; now: number }) {
  const waited = formatDuration(now - call.attempt_started_at);
  const parts = [
    call.phase === "answering"
      ? `Antwort kommt · ${number(call.answer_chars)} Zeichen`
      : call.phase === "reasoning"
        ? `Modell überlegt · ${number(call.reasoning_chars)} Zeichen Überlegungen · seit ${waited}`
        : `Wartet seit ${waited} auf das Modell`,
  ];
  if (call.attempt > 1) parts.push(`Versuch ${call.attempt}`);
  if (call.drops > 0) parts.push(`${call.drops} ${call.drops === 1 ? "Verbindungsabbruch" : "Verbindungsabbrüche"}`);
  if (call.input) parts.push(`Anfrage ${call.input}`);
  if (call.attempt_started_at !== call.started_at) parts.push(`insgesamt ${formatDuration(now - call.started_at)}`);
  return <>{parts.join(" · ")}</>;
}

function ActiveCalls({ calls, now }: { calls: LiveCall[]; now: number }) {
  if (!calls.length) return null;
  return (
    <ul className="live-calls" aria-label="Laufende Modellaufrufe">
      {calls.map(call => {
        const tail = call.phase === "answering" ? call.answer_tail : call.phase === "reasoning" ? call.reasoning_tail : "";
        return (
          <li key={call.id}>
            <div className="live-call-head">
              <LoaderCircle size={14} className="spin" aria-hidden="true" />
              <strong>{call.label}</strong>
              {call.target && <span>{call.target}</span>}
            </div>
            <div className="live-call-status"><CallStatus call={call} now={now} /></div>
            {tail && <pre className={"live-tail " + call.phase}>{tail.slice(-320)}</pre>}
          </li>
        );
      })}
    </ul>
  );
}

const icons = {
  request: Send,
  success: CircleCheck,
  warning: TriangleAlert,
  error: CircleX,
  stage: Flag,
  info: Info,
} as const;

function EventEntry({ event }: { event: LiveEvent }) {
  const reasoning = event.title === "Überlegung des Modells";
  const Icon = reasoning ? Brain : icons[event.level] ?? Info;
  const context = [event.label, event.target].filter(Boolean).join(" · ");
  return (
    <li className={"live-event " + event.level}>
      <time dateTime={new Date(event.at).toISOString()}>{clock(event.at)}</time>
      <Icon size={14} aria-hidden="true" />
      <div>
        <strong>{event.title}</strong>
        {context && <span className="live-context"> · {context}</span>}
        {event.detail && <div className="live-detail">{event.detail}</div>}
        {event.text && (
          <details>
            <summary>
              {reasoning ? "Überlegung anzeigen" : event.level === "error" ? "Technische Meldung anzeigen" : "Antwort anzeigen"}
              {event.text_length ? ` (${number(event.text_length)} Zeichen${event.text_length > event.text.length ? ", gekürzt" : ""})` : ""}
            </summary>
            <pre>{event.text}</pre>
          </details>
        )}
      </div>
    </li>
  );
}

const counterLabels: [string, string, string][] = [
  ["calls", "Modellaufruf", "Modellaufrufe"],
  ["answers", "Antwort", "Antworten"],
  ["accepted", "übernommen", "übernommen"],
  ["rejected", "abgelehnt", "abgelehnt"],
  ["drops", "Verbindungsabbruch", "Verbindungsabbrüche"],
  ["failures", "Fehlschlag", "Fehlschläge"],
  ["reused", "gespeichertes Ergebnis wiederverwendet", "gespeicherte Ergebnisse wiederverwendet"],
];

function Counters({ counters }: { counters: Record<string, number> }) {
  const items = counterLabels.filter(([key]) => counters[key]);
  if (!items.length) return null;
  return <p className="live-counters">{items.map(([key, one, many]) =>
    `${number(counters[key])} ${counters[key] === 1 ? one : many}`).join(" · ")}</p>;
}

/** Chronological log that follows new entries only while the reader is at the end. */
function EventLog({ events }: { events: LiveEvent[] }) {
  const list = useRef<HTMLOListElement>(null);
  const follow = useRef(true);
  useLayoutEffect(() => {
    if (follow.current && list.current) list.current.scrollTop = list.current.scrollHeight;
  }, [events.length]);
  return (
    <ol className="live-log" aria-live="off" ref={list} onScroll={event => {
      const element = event.currentTarget;
      follow.current = element.scrollHeight - element.scrollTop - element.clientHeight < 24;
    }}>
      {events.map(event => <EventEntry key={event.seq} event={event} />)}
    </ol>
  );
}

function TransportLine({ transport }: { transport: LiveTransport | null }) {
  if (!transport?.in_use) return null;
  const parts = transport.in_use === "websocket"
    ? ["Verbindung: WebSocket mit Keepalive-Ping"]
    : ["Verbindung: HTTP"];
  if (transport.in_use === "websocket" && typeof transport.last_pong_age_seconds === "number")
    parts.push(`Gegenstelle zuletzt erreichbar vor ${formatDuration(transport.last_pong_age_seconds * 1000)}`);
  if (transport.in_use === "http" && transport.fallback_reason)
    parts.push(`WebSocket nicht möglich: ${transport.fallback_reason}`);
  return <p className="live-transport">{parts.join(" · ")}</p>;
}

export function LiveActivity({ projectId, running, runId }: { projectId: string; running: boolean; runId?: string | null }) {
  const live = useLiveActivity(projectId, running, runId);
  if (!live.runId && !live.events.length) return null;
  const quiet = live.lastActivity ? live.now - live.lastActivity : 0;
  const pulse = running
    ? live.calls.length
      ? `${live.calls.length} ${live.calls.length === 1 ? "Modellaufruf läuft" : "Modellaufrufe laufen"} · letzte Aktivität vor ${formatDuration(quiet)}`
      : `Letzte Aktivität vor ${formatDuration(quiet)}`
    : "Protokoll des letzten Laufs";
  return (
    <details className="coverage-details live-activity" open>
      <summary>Live-Ablauf · {pulse}</summary>
      {running && <TransportLine transport={live.transport} />}
      <ActiveCalls calls={live.calls} now={live.now} />
      {running && !live.calls.length && quiet > 5000 && (
        <p className="live-quiet">Kein Modellaufruf aktiv. Die Anwendung speichert und prüft gerade Ergebnisse oder plant die nächsten Arbeitspakete.</p>
      )}
      <Counters counters={live.counters} />
      <EventLog events={live.events} />
    </details>
  );
}
