import { Fragment, useEffect, useRef, useState } from "react";
import { Check, LoaderCircle, Sparkles } from "lucide-react";
import { api } from "../../api/api";
import type { Project } from "../../api/types";
import { groupNames, type MatrixConfiguration, type WeightAdvice, type WeightAdviceItem } from "../../api/matrixTypes";
import { applyAdvice, followsAdvice, weightProblems } from "./matrixLogic";

const importanceLabels: Record<WeightAdviceItem["importance"], string> = {
  much_higher: "Deutlich wichtiger",
  higher: "Wichtiger",
  same: "Gleich wichtig",
  lower: "Weniger wichtig",
  much_lower: "Deutlich weniger wichtig",
};
const causes = {
  no_requirements: "Keine zugeordnete Anforderung im Lastenheft",
  zero_weight: "Gewicht steht auf 0 %",
  no_counterpart: "Kein anderes Kriterium der Gruppe mit Anforderungen zum Vergleichen",
};
const percent = (value: number | null | undefined) =>
  value == null ? "Offen" : value.toLocaleString("de", { style: "percent", maximumFractionDigits: 1 });

/** How the percentage came about; `rows` are the suggested criteria of the same group. */
function calculation(item: WeightAdviceItem, rows: WeightAdviceItem[]) {
  if (rows.every(r => r.factor === item.factor))
    return `Alle Kriterien mit Vorschlag sind gleich eingestuft, deshalb bleibt es bei ${percent(item.suggested_weight)}.`;
  const raw = (row: WeightAdviceItem) => row.weight * row.factor;
  const sum = (value: (row: WeightAdviceItem) => number) => percent(rows.reduce((total, row) => total + value(row), 0));
  const factor = item.factor.toLocaleString("de", { maximumFractionDigits: 2 });
  return `Ausgangswert ${percent(item.weight)} × ${factor} = ${percent(raw(item))}. Die ${rows.length} Kriterien mit Vorschlag kämen so auf ${sum(raw)}, `
    + `zusammen haben sie ${sum(r => r.weight)} der Gruppe. Im gleichen Verhältnis angepasst: ${percent(item.suggested_weight)}.`
    + (item.importance === "same" ? " Der Anteil ändert sich nur, weil andere Kriterien anders eingestuft sind." : "");
}

/** Copilot's advice on the sub-weights. Nothing changes until the user accepts it into the draft. */
export function WeightAdvicePanel({ project, config, disabled, onChange, requestNow, onRequested }: {
  project: Project;
  config: MatrixConfiguration;
  disabled: boolean;
  onChange: (next: MatrixConfiguration) => void;
  /** Opened from the ranking: show the panel and ask once. */
  requestNow?: boolean;
  onRequested?: () => void;
}) {
  const url = `/api/projects/${project.id}/matrix/weights/advice`;
  const [advice, setAdvice] = useState<WeightAdvice>({ status: "idle" });
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [explained, setExplained] = useState<string[]>([]);
  const panel = useRef<HTMLElement>(null);
  const running = advice.status === "running";
  useEffect(() => {
    const controller = new AbortController();
    const load = () => api<WeightAdvice>(url, { signal: controller.signal })
      .then(next => { if (!controller.signal.aborted) { setAdvice(next); setError(""); setLoaded(true); } })
      .catch(e => {
        if (controller.signal.aborted) return;
        setError(e.message);
        // Never send a paid request later for a click that has already failed.
        onRequested?.();
      });
    void load();
    const timer = running ? window.setInterval(() => void load(), 1000) : undefined;
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [url, running, project.revision]);

  useEffect(() => {
    if (!requestNow || !loaded || !scenario) return;
    onRequested?.();
    panel.current?.scrollIntoView({ block: "start" });
    // A suggestion that is still valid is shown again instead of paying for a new one.
    if (!disabled && !problems.length && !running && (advice.status !== "completed" || outdated)) void send("POST");
  }, [requestNow, loaded]);

  const scenario = config.scenarios.find(s => s.id === config.active_scenario_id);
  if (!scenario) return null;
  const active = config.criteria.filter(c => c.active);
  const byId = new Map(active.map(c => [c.id, c]));
  const requirements = new Map(project.requirements.map(r => [r.id, r]));
  const ready = active.some(c => c.requirement_ids.length);
  const problems = weightProblems(scenario, config.criteria);
  const items = (advice.items ?? []).filter(i => byId.has(i.criterion_id));
  const skipped = (advice.skipped ?? []).filter(s => byId.has(s.criterion_id));
  // The server compares the saved criteria; the draft may have switched some off or on since.
  const covered = new Set([...(advice.items ?? []), ...(advice.skipped ?? [])].map(i => i.criterion_id));
  const outdated = advice.status === "completed"
    && (!!advice.outdated || covered.size !== active.length || active.some(c => !covered.has(c.id)));
  const usable = !disabled && !outdated && !problems.length;
  const accept = (ids: string[]) => {
    const next = ids.reduce((current, id) => applyAdvice(current, config.criteria, items, id), scenario);
    onChange({ ...config, scenarios: config.scenarios.map(s => s.id === next.id ? next : s) });
  };
  async function send(method: "POST" | "DELETE") {
    setSending(true);
    setError("");
    try {
      setAdvice(await api<WeightAdvice>(url, method === "DELETE" ? { method } : {
        method, body: JSON.stringify({ scenario_id: scenario!.id, weights: Object.fromEntries(active.map(c => [c.id, scenario!.sub[c.id]])) }),
      }));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Der Vorschlag konnte nicht angefordert werden.");
    } finally { setSending(false); }
  }
  const open = items.filter(i => !followsAdvice(scenario, i));
  // After a manual change the suggestions no longer fill the same part of the group.
  const sideEffects = outdated ? [] : Object.entries(groupNames).flatMap(([group, name]) => {
    const members = active.filter(c => c.group_id === group);
    const suggested = items.filter(i => members.some(c => c.id === i.criterion_id));
    const others = members.filter(c => !suggested.some(i => i.criterion_id === c.id));
    const before = others.reduce((sum, c) => sum + (scenario.sub[c.id] ?? 0), 0);
    const after = 1 - suggested.reduce((sum, i) => sum + i.suggested_weight, 0);
    if (!suggested.length || !others.length || Math.abs(before - after) < 5e-4) return [];
    return [`${name}: ${others.map(c => `${c.position} · ${c.title}`).join(", ")} (${others.length > 1 ? "zusammen " : ""}${percent(before)} → ${percent(after)})`];
  });
  return (
    <section className="decision-panel weight-advice" ref={panel}>
      <div className="section-heading">
        <div>
          <h2>KI-Vorschlag zur Gewichtung</h2>
          <p>
            Copilot beurteilt die Unterkriterien nur anhand der Anforderungen aus dem Lastenheft. Lieferanten, Angebote und Punkte werden nicht übermittelt.
          </p>
        </div>
        {running ? (
          <button className="button secondary" disabled={sending} onClick={() => void send("DELETE")}>Abbrechen</button>
        ) : (
          <button className="button secondary" disabled={disabled || sending || !ready || problems.length > 0}
            onClick={() => void send("POST")}>
            <Sparkles size={15} /> {items.length ? "Neu anfordern" : "Vorschlag anfordern"}
          </button>
        )}
      </div>
      {!ready && <p className="field-hint">Verfügbar, sobald das Lastenheft ausgewertet ist und Anforderungen den Kriterien zugeordnet sind.</p>}
      {ready && problems.length > 0 && <p className="field-hint">Bitte zuerst gültige Gewichte eintragen: {problems.join(" ")}</p>}
      {running && <p role="status"><LoaderCircle size={15} className="spin" /> Copilot prüft die Anforderungen …</p>}
      {(error || advice.status === "failed") && <div className="error-banner" role="alert">{error || advice.error}</div>}
      {outdated && <p className="field-hint">Kriterien oder Anforderungen haben sich seitdem geändert. Bitte den Vorschlag neu anfordern.</p>}
      {items.length > 0 && !outdated && advice.scenario_id && advice.scenario_id !== scenario.id && (
        <p className="field-hint">Dieser Vorschlag wurde mit den Gewichten eines anderen Szenarios berechnet. Weichen die Gewichte hier ab, bitte neu anfordern.</p>
      )}
      {items.length > 0 && <>
        <div className="decision-table-scroll">
          <table className="decision-table advice-table" aria-label="KI-Vorschlag je Unterkriterium">
            <thead><tr>
              <th scope="col">Kriterium</th><th scope="col">Aktuell</th><th scope="col">KI-Vorschlag</th>
              <th scope="col" aria-label="Erklärung" /><th scope="col" aria-label="Übernehmen" />
            </tr></thead>
            {Object.entries(groupNames).map(([group, name]) => {
              const rows = items.filter(i => byId.get(i.criterion_id)!.group_id === group);
              const calculated = (advice.items ?? []).filter(i => config.criteria.find(c => c.id === i.criterion_id)?.group_id === group);
              return rows.length > 0 && (
                <tbody key={group}>
                  <tr className="advice-group"><th scope="rowgroup" colSpan={5}>{name} · Anteile innerhalb der Gruppe</th></tr>
                  {rows.map(item => {
                    const criterion = byId.get(item.criterion_id)!;
                    const followed = followsAdvice(scenario, item);
                    const open = explained.includes(item.criterion_id);
                    const change = item.suggested_weight - (scenario.sub[item.criterion_id] ?? 0);
                    const detail = `advice-${item.criterion_id}`;
                    return (
                      <Fragment key={item.criterion_id}>
                        <tr className={open ? "advice-open" : undefined}>
                          <th scope="row">{criterion.position} · {criterion.title}</th>
                          <td>{percent(scenario.sub[item.criterion_id])}</td>
                          <td>
                            <strong>{percent(item.suggested_weight)}</strong>
                            {Math.abs(change) >= 5e-4 && <span aria-label={change > 0 ? "höher" : "niedriger"}>{change > 0 ? " ↑" : " ↓"}</span>}
                            <small>{importanceLabels[item.importance]}</small>
                          </td>
                          <td>
                            <button type="button" className="text-button" aria-expanded={open} aria-controls={detail}
                              aria-label={`Warum? ${criterion.title}`}
                              onClick={() => setExplained(ids => open ? ids.filter(id => id !== item.criterion_id) : [...ids, item.criterion_id])}>
                              Warum?
                            </button>
                          </td>
                          <td>
                            {followed ? <span className="advice-followed"><Check size={14} aria-hidden="true" /> Übernommen</span> : (
                              <button type="button" className="text-button" disabled={!usable}
                                aria-label={`Vorschlag für ${criterion.title} übernehmen`} onClick={() => accept([item.criterion_id])}>
                                Übernehmen
                              </button>
                            )}
                          </td>
                        </tr>
                        {open && (
                          <tr className="advice-detail" id={detail}>
                            <td colSpan={5}>
                              <p><strong>Warum {importanceLabels[item.importance].toLocaleLowerCase("de")}?</strong> {item.reason}</p>
                              <p><strong>Grundlage im Lastenheft:</strong> {item.requirement_ids.map(id => {
                                const requirement = requirements.get(id);
                                return requirement ? `${requirement.title} (${requirement.priority})` : id;
                              }).join(" · ")}</p>
                              <p><strong>Berechnung:</strong> {calculation(item, calculated)}</p>
                            </td>
                          </tr>
                        )}
                      </Fragment>
                    );
                  })}
                </tbody>
              );
            })}
          </table>
        </div>
        <p className="field-hint">Jede Gruppe ergibt immer 100 %. Auch wenn du nur einen Vorschlag übernimmst, ändern sich deshalb andere Gewichte dieser Gruppe, zuerst die noch nicht übernommenen Vorschläge.</p>
        {sideEffects.length > 0 && problems.length === 0 && (
          <div className="decision-notice advice-side-effects" role="status">
            <div>
              Die aktuellen Gewichte weichen vom Stand des Vorschlags ab. Wenn du alle Vorschläge einer Gruppe übernimmst, ändern sich auch Kriterien ohne Vorschlag:
              <ul>{sideEffects.map(text => <li key={text}>{text}</li>)}</ul>
            </div>
          </div>
        )}
        <div className="action-group">
          <button className="button primary" disabled={!usable || !open.length} onClick={() => accept(open.map(i => i.criterion_id))}>
            Alle übernehmen
          </button>
          <button type="button" className="text-button" disabled={sending} onClick={() => void send("DELETE")}>Vorschlag ausblenden</button>
        </div>
      </>}
      {skipped.length > 0 && !running && advice.status === "completed" && (
        <details className="decision-details">
          <summary>{skipped.length} {skipped.length === 1 ? "Kriterium" : "Kriterien"} ohne Vorschlag</summary>
          <ul>{skipped.map(s => {
            const criterion = byId.get(s.criterion_id)!;
            return <li key={s.criterion_id}>{criterion.position} · {criterion.title}: {causes[s.cause]}</li>;
          })}</ul>
        </details>
      )}
    </section>
  );
}
