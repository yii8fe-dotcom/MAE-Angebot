import { useState } from "react";
import { groupNames, type Criterion, type WeightScenario } from "../../api/matrixTypes";
import { normalizeDirectScenario, weightProblems, weightSumLabel } from "./matrixLogic";
import { NumericField } from "./MatrixConfigEditor";

export function WeightingEditor({ criteria, defaults, value, onChange, disabled = false }: {
  criteria: Criterion[];
  defaults: WeightScenario;
  value: WeightScenario | null;
  onChange: (value: WeightScenario | null) => void;
  disabled?: boolean;
}) {
  const scenario = value ?? defaults;
  const isPruefstation = criteria.some(
    (criterion) => criterion.profile_id === "cgp-13-pruefstation",
  );
  const displayPrecision = isPruefstation ? 2 : 8;
  const percent = (weight: number) =>
    weight.toLocaleString("de", {
      style: "percent",
      minimumFractionDigits: isPruefstation ? 2 : 0,
      maximumFractionDigits: isPruefstation ? 2 : 4,
    });
  const [error, setError] = useState("");
  const problems = value ? weightProblems(value, criteria) : [];
  const update = (next: WeightScenario) => { setError(""); onChange({ ...next, mode: "direct" }); };
  const hasRules = defaults.rules.supplier_min > 0 || Object.keys(defaults.rules.fixed_main).length > 0;
  return <section className="weighting-editor">
    <h3>Projektgewichtung</h3>
    <p className="field-hint">Voreingestellt sind die Vorlagengewichte.</p>
    <dl className="weighting-summary">
      {Object.entries(groupNames).map(([id, label]) => <div key={id}><dt>{label}</dt><dd>{scenario.main[id] == null ? "Offen" : percent(scenario.main[id]!)}</dd></div>)}
    </dl>
    <label className="check-field"><input type="checkbox" checked={value !== null} disabled={disabled}
      onChange={e => { setError(""); onChange(e.target.checked ? structuredClone(defaults) : null); }} />Gewichtung anpassen</label>
    {value && <fieldset disabled={disabled} className="weighting-fields">
      <div className="decision-fields">
        {Object.entries(groupNames).map(([group, label]) => <NumericField key={group} label={`${label} (%)`}
          percent max={100} value={scenario.main[group]}
          displayPrecision={displayPrecision}
          onChange={v => update({ ...scenario, main: { ...scenario.main, [group]: v } })} />)}
      </div>
      <p className="field-hint">Summe Hauptgruppen: {weightSumLabel(Object.values(scenario.main).reduce<number>((sum, v) => sum + (v ?? 0), 0))}</p>
      <details className="decision-details"><summary>Unterkriterien gewichten</summary>
        {Object.entries(groupNames).map(([group, label]) => {
          const members = criteria.filter(c => c.active && c.group_id === group);
          return <div key={group}><h4>{label}</h4><div className="weighting-criteria">
            {members.map(c => <NumericField key={c.id} label={`${c.position} · ${c.title} (%)`}
              percent max={100} value={scenario.sub[c.id]}
              displayPrecision={displayPrecision}
              onChange={v => update({ ...scenario, sub: { ...scenario.sub, [c.id]: v } })} />)}
          </div><p className="field-hint">Summe {label}: {weightSumLabel(members.reduce((sum, c) => sum + (scenario.sub[c.id] ?? 0), 0))}</p></div>;
        })}
      </details>
      {hasRules && <label className="check-field"><input type="checkbox"
        checked={scenario.rules.supplier_min > 0 || Object.keys(scenario.rules.fixed_main).length > 0}
        onChange={e => update({ ...scenario, rules: e.target.checked ? structuredClone(defaults.rules) : { supplier_min: 0, fixed_main: {} } })} />
        Mindestanteile und feste Hauptgewichte der Vorlage anwenden
      </label>}
      <div className="action-group">
        <button type="button" className="text-button" onClick={() => {
          try { update(normalizeDirectScenario(scenario, criteria)); }
          catch (e) { setError(e instanceof Error ? e.message : "Gewichte prüfen."); }
        }}>Auf 100 % normalisieren</button>
        <button type="button" className="text-button" onClick={() => { setError(""); onChange(null); }}>Vorgabewerte wiederherstellen</button>
      </div>
      {(problems.length > 0 || error) && <div className="error-banner" role="alert"><ul>
        {[...problems, ...(error ? [error] : [])].map(message => <li key={message}>{message}</li>)}
      </ul></div>}
    </fieldset>}
  </section>;
}
