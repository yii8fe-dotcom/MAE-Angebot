import { useEffect, useState } from "react";
import { Gauge } from "lucide-react";
import { api } from "../../api/api";
import type { TokenTotals, TokenUsageSummary } from "../../api/types";

const POLL_MS = 2000;
const areaLabels: Record<string, string> = {
  reading: "Seiten lesen",
  analysis: "Analyse",
  chat: "Chat",
  connection_test: "Verbindungstest",
};

export const exact = (value: number) => value.toLocaleString("de-DE");
/** GitHub bills Copilot in AI Credits; one costs 0.01 USD beyond the included allowance. */
export const USD_PER_CREDIT = 0.01;
export const decimal = (value: number) => value > 0 && value < 0.01 ? "< 0,01"
  : value.toLocaleString("de-DE", { maximumFractionDigits: 2 });
export const dollars = (value: number) => value > 0 && value < 0.01 ? "< 0,01 $"
  : `${value.toLocaleString("de-DE", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} $`;
/** Exact up to 999.999, then "1,23 Mio."; the details always show exact numbers. */
const short = (value: number) => value < 1_000_000 ? exact(value)
  : value.toLocaleString("de-DE", { notation: "compact", maximumFractionDigits: 2 });
/** Some calls without credits make the sum a lower bound. */
export const atLeast = (totals: Pick<TokenTotals, "calls" | "credit_calls">) => totals.credit_calls < totals.calls ? "mind. " : "";

function headline(totals: TokenTotals) {
  if (!totals.calls) return "Noch kein Verbrauch";
  return totals.credits === null ? `${short(totals.total_tokens)} Token`
    : `${atLeast(totals)}${decimal(totals.credits)} AI Credits`;
}

function Credits({ totals }: { totals: TokenTotals }) {
  if (totals.credits === null) return null;
  return <>
    <div><dt>AI Credits</dt><dd>{atLeast(totals)}{decimal(totals.credits)}</dd></div>
    <div className="sub"><dt>Gegenwert</dt><dd>{dollars(totals.credits * USD_PER_CREDIT)}</dd></div>
  </>;
}

function Period({ title, totals }: { title: string; totals: TokenTotals }) {
  return <>
    <strong>{title}</strong>
    <dl>
      <Credits totals={totals} />
      <div><dt>Token</dt><dd>{exact(totals.total_tokens)}</dd></div>
    </dl>
  </>;
}

/** What Copilot reported for the selected comparison; rises after every model call. */
export function TokenUsage({ projectId }: { projectId: string }) {
  const [usage, setUsage] = useState<TokenUsageSummary | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    let pending = false;
    const load = async () => {
      if (pending || document.visibilityState !== "visible") return;
      pending = true;
      try {
        const next = await api<TokenUsageSummary>(
          `/api/usage?project_id=${encodeURIComponent(projectId)}`, { signal: controller.signal },
        );
        if (!controller.signal.aborted) setUsage(next);
      } catch {
        // Keep the last value; a lost server connection is reported by the workspace itself.
      } finally { pending = false; }
    };
    void load();
    const timer = window.setInterval(() => void load(), POLL_MS);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [projectId]);

  if (!usage) return null;
  const { comparison, today, month } = usage;
  if (!usage.available || !comparison || !today || !month)
    return <p className="token-usage-off">Copilot-Verbrauch nicht verfügbar</p>;
  const inCredits = comparison.credits !== null;
  return (
    <details className="token-usage">
      <summary title="Von GitHub Copilot gemeldeter Verbrauch dieses Vergleichs">
        <Gauge size={19} aria-hidden="true" />
        {headline(comparison)}
      </summary>
      <div className="token-usage-details">
        <strong>Dieser Vergleich</strong>
        <dl>
          <Credits totals={comparison} />
          <div><dt>Token</dt><dd>{exact(comparison.total_tokens)}</dd></div>
          <div className="sub"><dt>Eingabe</dt><dd>{exact(comparison.input_tokens)}</dd></div>
          <div className="sub"><dt>davon Cache</dt><dd>{exact(comparison.cache_read_tokens)}</dd></div>
          <div className="sub"><dt>Ausgabe</dt><dd>{exact(comparison.output_tokens)}</dd></div>
          <div className="sub"><dt>davon Denken</dt><dd>{exact(comparison.reasoning_tokens)}</dd></div>
          <div><dt>Modellaufrufe</dt><dd>{exact(comparison.calls)}</dd></div>
        </dl>
        {comparison.calls > 0 && !inCredits && <p>Copilot hat keine AI Credits gemeldet.</p>}
        {inCredits && comparison.credit_calls < comparison.calls &&
          <p>AI Credits für {exact(comparison.credit_calls)} von {exact(comparison.calls)} Aufrufen gemeldet.</p>}
        {comparison.incomplete_calls > 0 &&
          <p>{exact(comparison.incomplete_calls)} {comparison.incomplete_calls === 1 ? "Aufruf" : "Aufrufe"} ohne vollständige Token-Angabe.</p>}
        {comparison.areas.length > 0 && <>
          <strong>Nach Bereich ({inCredits ? "AI Credits" : "Token"})</strong>
          <dl>{comparison.areas.map(item =>
            <div key={item.area}><dt>{areaLabels[item.area] ?? item.area}</dt><dd>{!inCredits ? exact(item.total_tokens) : item.credits === null ? "–" : decimal(item.credits)}</dd></div>)}</dl>
        </>}
        <Period title="Heute gesamt" totals={today} />
        <Period title="Dieser Monat" totals={month} />
        {usage.since && <p>Gezählt seit {new Date(usage.since).toLocaleDateString("de-DE")} auf diesem Computer.</p>}
      </div>
    </details>
  );
}
