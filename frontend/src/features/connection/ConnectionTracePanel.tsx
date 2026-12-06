import { useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2, Circle, Copy, Info, XCircle } from "lucide-react";
import { api } from "../../api/api";
import type { ConnectionTrace, ConnectionTraceStep, TraceValue } from "../../api/types";

const statusLabel: Record<ConnectionTraceStep["status"], string> = {
  ok: "OK", warning: "Hinweis", failed: "Fehler", info: "Info", skipped: "Übersprungen",
};

function StatusIcon({ status }: { status: ConnectionTraceStep["status"] }) {
  const props = { size: 16, "aria-hidden": true };
  if (status === "ok") return <CheckCircle2 {...props} />;
  if (status === "failed") return <XCircle {...props} />;
  if (status === "warning") return <AlertTriangle {...props} />;
  if (status === "info") return <Info {...props} />;
  return <Circle {...props} />;
}

function show(value: TraceValue): string {
  if (value === null) return "–";
  if (typeof value === "boolean") return value ? "ja" : "nein";
  if (Array.isArray(value)) return value.map(show).join(", ");
  if (typeof value === "object") return Object.entries(value).map(([k, v]) => `${k}: ${show(v)}`).join("; ");
  return String(value);
}

/** Cause, fix and every step of the latest connection check, also one run from the settings window. */
export function ConnectionTracePanel({ trace }: { trace?: ConnectionTrace }) {
  const [latest, setLatest] = useState<ConnectionTrace | null>(null);
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (trace) return;
    let active = true;
    const load = () => void api<{ traces: ConnectionTrace[] }>("/api/copilot/check-log")
      .then(value => { if (active) setLatest(value.traces[0] ?? null); })
      .catch(() => {});
    load();
    // A check started in the settings window finishes outside this page.
    window.addEventListener("focus", load);
    return () => { active = false; window.removeEventListener("focus", load); };
  }, [trace]);
  const shown = trace ?? latest;
  if (!shown) return null;
  const failed = !shown.connected && shown.verdict;
  async function copy() {
    try {
      await navigator.clipboard.writeText(shown!.text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2500);
    } catch {
      setCopied(false);
    }
  }
  const when = new Date(shown.started_at).toLocaleString("de-DE", { dateStyle: "short", timeStyle: "medium" });
  return <section className="connection-trace" aria-label="Prüfprotokoll der Verbindung">
    {failed && <div className="trace-verdict" role="alert">
      <p><strong>Ursache:</strong> {shown.verdict!.cause}</p>
      {shown.verdict!.fix && <p><strong>Behebung:</strong> {shown.verdict!.fix}</p>}
    </div>}
    <details open={!!failed}>
      <summary>Prüfprotokoll · {when} · {shown.connected ? "verbunden" : "nicht verbunden"} · {shown.steps.length} Schritte</summary>
      <ol className="trace-steps">
        {shown.steps.map(step => <li key={step.key} className={"trace-step " + step.status}>
          <div className="trace-step-head">
            <StatusIcon status={step.status} />
            <span className="trace-step-title">{step.title}</span>
            <span className="trace-step-status">{statusLabel[step.status]}</span>
          </div>
          <p>{step.summary}</p>
          {Object.keys(step.facts).length > 0 && <dl>
            {Object.entries(step.facts).map(([key, value]) => <div key={key}>
              <dt>{key}</dt><dd>{show(value)}</dd>
            </div>)}
          </dl>}
        </li>)}
      </ol>
      <button className="button secondary" onClick={() => void copy()}>
        <Copy size={15} />{copied ? "Kopiert" : "Protokoll kopieren"}
      </button>
      <p className="field-hint">Das Protokoll enthält keinen Token, nur Art, Länge und eine Kennung zum Vergleichen.
        Es steht auch im Diagnose-Export.</p>
    </details>
  </section>;
}
