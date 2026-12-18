import { useEffect, useState } from "react";
import { api } from "../../api/api";
import { runLabels, type MeasuredRun, type MeasuredStep, type RunMeasurements } from "../../api/types";
import { atLeast, decimal, dollars, exact, USD_PER_CREDIT } from "../../shared/components/TokenUsage";
import { effortLabel } from "../../shared/modelOptions";
import { formatDuration } from "./liveActivityFeed";

const POLL_MS = 3000;
const stepLabels: Record<string, string> = {
  reading: "Seiten und Bilder lesen",
  structuring: "Dokumente gliedern",
  extraction: "Anforderungen erfassen",
  deduplication: "Dopplungen prüfen",
  mapping: "Kriterien zuordnen",
  comparison: "Angebote vergleichen",
  evidence: "Kriterienbelege sammeln",
  scoring: "Punkte vergeben",
  analysis: "Sonstige Analyse",
  weight_advice: "KI-Vorschlag zur Gewichtung",
  chat: "Chat",
};
const roles = [["evaluation", "Bewertung"], ["reading", "Dokumentbilder"], ["mapping", "Zuordnung"], ["scoring", "Punkte"]] as const;

const seconds = (value: number | null) => value === null ? "–" : formatDuration(value * 1000);
const cost = (item: Pick<MeasuredStep, "calls" | "credits" | "credit_calls" | "total_tokens">) =>
  item.credits === null ? `${exact(item.total_tokens)} Token` : `${atLeast(item)}${decimal(item.credits)} AI Credits`;

function Models({ run }: { run: MeasuredRun }) {
  const describe = (role: typeof roles[number][0]) =>
    `${run.settings[role].model} · ${effortLabel(run.settings[role].reasoning_effort)}`;
  const evaluation = describe("evaluation");
  // Only roles that differ: usually every step uses the evaluation model.
  return roles.filter(([role]) => role === "evaluation" || describe(role) !== evaluation)
    .map(([role, label]) => <div key={role}>{label}: {describe(role)}</div>);
}

function Step({ step }: { step: MeasuredStep | undefined }) {
  if (!step) return <td>–</td>;
  return <td>
    <strong>{cost(step)}</strong>
    <div>{seconds(step.seconds)} · {exact(step.calls)} {step.calls === 1 ? "Aufruf" : "Aufrufe"}</div>
    {step.models.length > 0 && <small>{step.models.join(", ")}</small>}
  </td>;
}

/** Cost and time of the latest runs side by side, to compare models. */
export function RunMeasurementsPanel({ projectId, running }: { projectId: string; running: boolean }) {
  const [data, setData] = useState<RunMeasurements | null>(null);
  const active = running || !!data?.runs.some(run => run.status === "running");
  useEffect(() => {
    const controller = new AbortController();
    const load = async () => {
      try {
        const next = await api<RunMeasurements>(
          `/api/usage/runs?project_id=${encodeURIComponent(projectId)}`, { signal: controller.signal },
        );
        if (!controller.signal.aborted) setData(next);
      } catch {
        // Keep the last values; a lost server connection is reported by the workspace itself.
      }
    };
    void load();
    const timer = active ? window.setInterval(() => void load(), POLL_MS) : undefined;
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [projectId, active]);

  if (!data) return null;
  if (!data.available) return <p className="field-hint">Dauer und Kosten der Durchläufe sind nicht verfügbar.</p>;
  const { runs, outside } = data;
  if (!runs.length) return null;
  const steps = Object.keys(stepLabels).filter(step => runs.some(run => run.steps.some(item => item.step === step)));
  return (
    <details className="run-measurements" open>
      <summary>Dauer und Kosten der Durchläufe</summary>
      <div className="run-measurements-scroll" tabIndex={0} role="region" aria-label="Durchläufe im Vergleich">
        <table>
          <thead>
            <tr>
              <th scope="col">Durchlauf</th>
              {runs.map(run => <th scope="col" key={run.run_id}>
                {new Date(run.started_at).toLocaleString("de-DE", { dateStyle: "short", timeStyle: "short" })}
                <small>{run.status === "interrupted" ? "App beendet" : runLabels[run.status]}</small>
              </th>)}
            </tr>
          </thead>
          <tbody>
            <tr>
              <th scope="row">Modelle</th>
              {runs.map(run => <td key={run.run_id}><Models run={run} /></td>)}
            </tr>
            <tr className="run-total">
              <th scope="row">Dauer gesamt</th>
              {runs.map(run => <td key={run.run_id}><strong>{run.status === "running"
                ? `läuft seit ${formatDuration(Date.now() - Date.parse(run.started_at))}` : seconds(run.seconds)}</strong></td>)}
            </tr>
            <tr className="run-total">
              <th scope="row">Kosten gesamt</th>
              {runs.map(run => <td key={run.run_id}>{run.calls ? <>
                <strong>{cost(run)}</strong>
                {run.credits !== null && <div>{atLeast(run)}{dollars(run.credits * USD_PER_CREDIT)}</div>}
              </> : "–"}</td>)}
            </tr>
            {steps.map(step => <tr key={step}>
              <th scope="row">{stepLabels[step]}</th>
              {runs.map(run => <Step key={run.run_id} step={run.steps.find(item => item.step === step)} />)}
            </tr>)}
          </tbody>
        </table>
      </div>
      {outside.length > 0 && <p className="field-hint">Außerhalb der Durchläufe: {outside.map(item =>
        `${stepLabels[item.step] ?? item.step} ${cost(item)}`).join(" · ")}</p>}
      <p className="field-hint">
        Vorhandene Ergebnisse werden wiederverwendet und kosten nichts. „–“ heißt: kein neuer Modellaufruf.
        Für einen fairen Test mit denselben Modellen einen neuen Vergleich anlegen.
      </p>
    </details>
  );
}
