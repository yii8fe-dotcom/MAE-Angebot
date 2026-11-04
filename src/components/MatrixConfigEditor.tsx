import type { MatrixConfiguration, WeightScenario } from "../matrixTypes";
import { groupNames } from "../matrixTypes";
import { Plus } from "lucide-react";
import { standardEntries } from "../standardMatrix";

export function NumericField({
  label,
  value,
  onChange,
  percent = false,
  max,
  min = 0,
}: {
  label: string;
  value: number | null | undefined;
  onChange: (value: number | null) => void;
  percent?: boolean;
  max?: number;
  min?: number;
}) {
  return (
    <label className="compact-field">
      <span>{label}</span>
      <input
        type="number"
        min={min}
        max={max}
        step="any"
        value={
          value == null ? "" : Number((value * (percent ? 100 : 1)).toFixed(8))
        }
        placeholder="Nicht gesetzt"
        onChange={(e) =>
          onChange(
            e.target.value === ""
              ? null
              : Number(e.target.value) / (percent ? 100 : 1),
          )
        }
      />
    </label>
  );
}

export function MatrixConfigEditor({
  config,
  onChange,
  onNormalize,
  busy,
}: {
  config: MatrixConfiguration;
  onChange: (next: MatrixConfiguration) => void;
  onNormalize: () => void;
  busy: boolean;
}) {
  const scenario = config.scenarios.find(
    (s) => s.id === config.active_scenario_id,
  );
  const groups = Object.keys(groupNames);
  const updateScenario = (next: WeightScenario) =>
    onChange({
      ...config,
      scenarios: config.scenarios.map((s) => (s.id === next.id ? next : s)),
    });
  function pairs(
    ids: string[],
    labels: Record<string, string>,
    values: Record<string, number>,
    change: (next: Record<string, number>) => void,
  ) {
    return (
      <div className="pair-grid">
        {ids.flatMap((left, index) =>
          ids.slice(index + 1).map((right) => {
            const key = `${left}|${right}`;
            return (
              <label className="compact-field" key={key}>
                <span>
                  {labels[left]} / {labels[right]}
                </span>
                <select
                  value={
                    values[key] ??
                    (values[`${right}|${left}`] == null
                      ? ""
                      : 4 - values[`${right}|${left}`])
                  }
                  onChange={(e) => {
                    const next = { ...values };
                    delete next[`${right}|${left}`];
                    if (!e.target.value) delete next[key];
                    else next[key] = Number(e.target.value);
                    change(next);
                  }}
                >
                  <option value="">Vergleich wählen</option>
                  <option value="3">{labels[left]} wichtiger</option>
                  <option value="1">{labels[right]} wichtiger</option>
                </select>
              </label>
            );
          }),
        )}
      </div>
    );
  }
  return (
    <div className="decision-stack">
      <section className="decision-panel">
        <div className="section-heading">
          <div>
            <h2>Gewichtungsszenario</h2>
            <p>
              Gewichte ändern die Berechnung. Dokumenturteile bleiben erhalten.
            </p>
          </div>
          <button
            className="button secondary"
            onClick={() => {
              if (!scenario) return;
              const next = {
                ...structuredClone(scenario),
                id: crypto.randomUUID(),
                name: `${scenario.name} – Kopie`,
              };
              onChange({
                ...config,
                scenarios: [...config.scenarios, next],
                active_scenario_id: next.id,
              });
            }}
          >
            <Plus size={15} />
            Szenario kopieren
          </button>
        </div>
        <div className="decision-fields">
          <label className="compact-field">
            <span>Aktives Szenario</span>
            <select
              value={config.active_scenario_id}
              onChange={(e) =>
                onChange({ ...config, active_scenario_id: e.target.value })
              }
            >
              {config.scenarios.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}
                </option>
              ))}
            </select>
          </label>
          {scenario && (
            <>
              <label className="compact-field">
                <span>Name</span>
                <input
                  value={scenario.name}
                  onChange={(e) =>
                    updateScenario({ ...scenario, name: e.target.value })
                  }
                />
              </label>
              <label className="compact-field">
                <span>Eingabe</span>
                <select
                  value={scenario.mode}
                  onChange={(e) =>
                    updateScenario({
                      ...scenario,
                      mode: e.target.value as WeightScenario["mode"],
                      ...(e.target.value === "pairwise"
                        ? { main: {}, sub: {} }
                        : {}),
                    })
                  }
                >
                  <option value="direct">Direkte Prozentwerte</option>
                  <option value="pairwise">Paarweiser Vergleich (1 / 3)</option>
                </select>
              </label>
            </>
          )}
        </div>
        {scenario && (
          <>
            {scenario.mode === "pairwise" && (
              <>
                <p className="field-hint">
                  Wähle für jedes Paar die wichtigere Gruppe. Die Vorschau
                  berechnet daraus die Gewichte. Nach jeder Änderung neu
                  berechnen.
                </p>
                {pairs(
                  groups.filter((g) =>
                    config.criteria.some((c) => c.active && c.group_id === g),
                  ),
                  groupNames,
                  scenario.pairwise_main ?? {},
                  (next) =>
                    updateScenario({
                      ...scenario,
                      pairwise_main: next,
                      main: {},
                    }),
                )}
              </>
            )}
            <div className="decision-fields">
              {groups.map((group) => (
                <NumericField
                  key={group}
                  label={`${groupNames[group]} (%)`}
                  value={scenario.main[group]}
                  percent
                  max={100}
                  onChange={(value) =>
                    updateScenario({
                      ...scenario,
                      mode: "direct",
                      main: { ...scenario.main, [group]: value },
                    })
                  }
                />
              ))}
            </div>
            <p className="field-hint">
              Summe Hauptgruppen:{" "}
              {Object.values(scenario.main)
                .reduce<number>((n, v) => n + (v ?? 0), 0)
                .toLocaleString("de", {
                  style: "percent",
                  maximumFractionDigits: 4,
                })}
              . Leere Werte bleiben unbekannt; 0 % ist eine bewusste Eingabe.
            </p>
            <details className="decision-details">
              <summary>Gewichtungsregeln und Vorschau</summary>
              <NumericField
                label="Mindestanteil Lieferant (%)"
                value={scenario.rules.supplier_min}
                percent
                max={100}
                onChange={(v) =>
                  updateScenario({
                    ...scenario,
                    rules: { ...scenario.rules, supplier_min: v ?? 0 },
                  })
                }
              />
              <p className="field-hint">
                Feste Hauptgewichte aus der Vorlage sind ausdrücklich sichtbar.
                Leere Felder lösen die jeweilige Vorgabe.
              </p>
              <div className="decision-fields">
                {groups.map((group) => (
                  <NumericField
                    key={group}
                    label={`Fest: ${groupNames[group]} (%)`}
                    value={scenario.rules.fixed_main[group]}
                    percent
                    max={100}
                    onChange={(v) => {
                      const next = { ...scenario.rules.fixed_main };
                      if (v === null) delete next[group];
                      else next[group] = v;
                      updateScenario({
                        ...scenario,
                        rules: { ...scenario.rules, fixed_main: next },
                      });
                    }}
                  />
                ))}
              </div>
              <button
                className="button secondary"
                disabled={busy}
                onClick={onNormalize}
              >
                {scenario.mode === "pairwise"
                  ? "Paarvergleiche berechnen"
                  : "Prozentwerte ausdrücklich normalisieren"}
              </button>
            </details>
          </>
        )}
      </section>
      {groups.map((group) => {
        const criteria = config.criteria.filter((c) => c.group_id === group);
        const active = criteria.filter((c) => c.active);
        return (
          <section className="decision-panel" key={group}>
            <div className="section-heading">
              <div>
                <h2>{groupNames[group]}</h2>
                <p>
                  {active.length} aktive Kriterien · Untergewichte ergeben 100 %
                  innerhalb dieser Gruppe.
                </p>
              </div>
              <button
                className="button secondary"
                onClick={() => {
                  const id = `custom-${crypto.randomUUID()}`;
                  onChange({
                    ...config,
                    criteria: [
                      ...config.criteria,
                      {
                        id,
                        profile_id: config.profile_id,
                        position: "Eigene",
                        group_id: group,
                        title: "Neues Kriterium",
                        explanation: "",
                        example: "",
                        source: [],
                        active: true,
                        must: false,
                        rubric: "",
                        requirement_ids: [],
                      },
                    ],
                  });
                }}
              >
                <Plus size={14} />
                Kriterium ergänzen
              </button>
            </div>
            {scenario?.mode === "pairwise" &&
              pairs(
                active.map((c) => c.id),
                Object.fromEntries(active.map((c) => [c.id, c.title])),
                scenario.pairwise_sub?.[group] ?? {},
                (next) =>
                  updateScenario({
                    ...scenario,
                    pairwise_sub: { ...scenario.pairwise_sub, [group]: next },
                    sub: Object.fromEntries(
                      Object.entries(scenario.sub).filter(
                        ([id]) => !active.some((c) => c.id === id),
                      ),
                    ),
                  }),
              )}
            {criteria.map((c) => {
              const inherited = standardEntries(config).criteria.some(
                (item) => item.id === c.id,
              );
              const update = (patch: Partial<typeof c>) =>
                onChange({
                  ...config,
                  criteria: config.criteria.map((item) =>
                    item.id === c.id ? { ...c, ...patch } : item,
                  ),
                });
              return (
                <details className="criterion-editor" key={c.id}>
                  <summary>
                    <span>
                      {c.position} · {c.title || "Kriterium ohne Titel"}
                    </span>
                    <span>
                      {!c.active ? "Inaktiv" : c.must ? "Muss" : "Aktiv"} ·{" "}
                      {scenario?.sub[c.id] == null
                        ? "Gewicht offen"
                        : `${Number(((scenario.sub[c.id] ?? 0) * 100).toFixed(4)).toLocaleString("de")} %`}
                    </span>
                  </summary>
                  <div className="decision-fields">
                    <label className="check-field">
                      <input
                        type="checkbox"
                        checked={c.active}
                        onChange={(e) => update({ active: e.target.checked })}
                      />
                      In Bewertung verwenden
                    </label>
                    <label className="check-field">
                      <input
                        type="checkbox"
                        checked={c.must}
                        onChange={(e) => update({ must: e.target.checked })}
                      />
                      Muss-Kriterium
                    </label>
                    {scenario && (
                      <NumericField
                        label="Untergewicht (%)"
                        value={scenario.sub[c.id]}
                        percent
                        max={100}
                        onChange={(v) =>
                          updateScenario({
                            ...scenario,
                            mode: "direct",
                            sub: { ...scenario.sub, [c.id]: v },
                          })
                        }
                      />
                    )}
                  </div>
                  <label className="compact-field">
                    <span>Titel</span>
                    <input
                      readOnly={inherited}
                      value={c.title}
                      onChange={(e) => update({ title: e.target.value })}
                    />
                  </label>
                  <label className="compact-field">
                    <span>Wirksame Erklärung</span>
                    <textarea
                      rows={3}
                      value={c.explanation}
                      readOnly={inherited}
                      onChange={(e) => update({ explanation: e.target.value })}
                    />
                  </label>
                  <label className="compact-field">
                    <span>Bewertungsregel / Punkteanker</span>
                    <textarea
                      rows={3}
                      value={c.rubric}
                      placeholder="Welche vergleichbaren Eigenschaften begründen 0–10 Punkte?"
                      onChange={(e) =>
                        update({
                          rubric: e.target.value,
                          rubric_default_version: null,
                        })
                      }
                    />
                  </label>
                  {c.rubric_default_version && (
                    <p className="field-hint">
                      Standardregel der Anwendung · bearbeitbar
                    </p>
                  )}
                  {c.example && (
                    <p className="field-hint">
                      <strong>Beispiel aus Vorlage:</strong> {c.example}
                    </p>
                  )}
                  <p className="field-hint">
                    {inherited ? "Standardkriterium · Quelle: " : "Quelle: "}
                    {c.source.length
                      ? c.source
                          .map((s) => `${s.sheet}!${s.cell ?? s.address ?? ""}`)
                          .join(", ")
                      : "Projekteigenes Kriterium"}
                    . {c.requirement_ids.length} zugeordnete Anforderungen.
                  </p>
                </details>
              );
            })}
          </section>
        );
      })}
      <section className="decision-panel">
        <div className="section-heading">
          <div>
            <h2>Übergreifende Muss-Prüfung</h2>
            <p>
              Ungeklärte Pflichtangaben bleiben vor einer Entscheidung sichtbar.
            </p>
          </div>
          <button
            className="button secondary"
            onClick={() =>
              onChange({
                ...config,
                mandatory: [
                  ...config.mandatory,
                  {
                    id: `mandatory-${crypto.randomUUID()}`,
                    title: "Neues Muss-Kriterium",
                    source: [],
                    active: true,
                  },
                ],
              })
            }
          >
            <Plus size={14} />
            Muss ergänzen
          </button>
        </div>
        {config.mandatory.map((m) => (
          <div className="mandatory-editor" key={m.id}>
            <label className="check-field">
              <input
                type="checkbox"
                checked={m.active}
                onChange={(e) =>
                  onChange({
                    ...config,
                    mandatory: config.mandatory.map((item) =>
                      item.id === m.id
                        ? { ...m, active: e.target.checked }
                        : item,
                    ),
                  })
                }
              />
              Aktiv
            </label>
            <input
              aria-label="Muss-Kriterium"
              readOnly={standardEntries(config).mandatory.some(
                (item) => item.id === m.id,
              )}
              value={m.title}
              onChange={(e) =>
                onChange({
                  ...config,
                  mandatory: config.mandatory.map((item) =>
                    item.id === m.id ? { ...m, title: e.target.value } : item,
                  ),
                })
              }
            />
          </div>
        ))}
      </section>
    </div>
  );
}
