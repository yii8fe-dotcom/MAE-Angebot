import { Plus, Trash2 } from "lucide-react";
import type { Criterion, ManualRequirement } from "../matrixTypes";

export function ManualRequirementsEditor({
  value,
  criteria,
  onChange,
  inheritedIds = [],
}: {
  value: ManualRequirement[];
  criteria: Criterion[];
  onChange: (value: ManualRequirement[]) => void;
  inheritedIds?: string[];
}) {
  return (
    <section className="manual-requirements">
      <div className="section-heading">
        <div>
          <h3>Zusätzliche Anforderungen</h3>
          <p className="field-hint">
            Eigene Sollwerte und Vorgaben werden bei jedem Lieferanten
            mitgeprüft.
          </p>
        </div>
        <button
          type="button"
          className="button secondary"
          disabled={value.length >= 250}
          onClick={() =>
            onChange([
              ...value,
              {
                id: `manual-${crypto.randomUUID()}`,
                title: "",
                text: "",
                priority: "Soll",
                criterion_ids: [],
              },
            ])
          }
        >
          <Plus size={14} /> Anforderung ergänzen
        </button>
      </div>
      {value.map((entry, index) => {
        const inherited = inheritedIds.includes(entry.id);
        const update = (patch: Partial<ManualRequirement>) =>
          onChange(
            value.map((r) => (r.id === entry.id ? { ...r, ...patch } : r)),
          );
        return (
          <div className="manual-requirement" key={entry.id}>
            <div className="section-heading">
              <strong>
                {inherited
                  ? "Aus dem Standard"
                  : `Eigene Anforderung ${index + 1}`}
              </strong>
              {!inherited && (
                <button
                  type="button"
                  className="text-button"
                  aria-label={`Eigene Anforderung ${index + 1} entfernen`}
                  onClick={() =>
                    onChange(value.filter((r) => r.id !== entry.id))
                  }
                >
                  <Trash2 size={14} /> Entfernen
                </button>
              )}
            </div>
            <label className="compact-field">
              <span>Bezeichnung</span>
              <input
                required
                maxLength={200}
                value={entry.title}
                readOnly={inherited}
                placeholder="z. B. Maximale Taktzeit"
                onChange={(e) => update({ title: e.target.value })}
              />
            </label>
            <label className="compact-field">
              <span>Anforderung und Sollwert</span>
              <textarea
                required
                rows={3}
                maxLength={20000}
                value={entry.text}
                readOnly={inherited}
                placeholder="z. B. Ein vollständiger Zyklus einschließlich Be- und Entladen darf höchstens 10 Sekunden dauern."
                onChange={(e) => update({ text: e.target.value })}
              />
            </label>
            <div className="decision-fields">
              <label className="compact-field">
                <span>Verbindlichkeit</span>
                <select
                  value={entry.priority}
                  disabled={inherited}
                  onChange={(e) =>
                    update({ priority: e.target.value as "Muss" | "Soll" })
                  }
                >
                  <option value="Soll">Soll-Anforderung</option>
                  <option value="Muss">Muss-Anforderung</option>
                </select>
              </label>
              <label className="compact-field">
                <span>Bewertungskriterium (optional)</span>
                <select
                  value={entry.criterion_ids[0] ?? ""}
                  disabled={inherited}
                  onChange={(e) =>
                    update({
                      criterion_ids: e.target.value ? [e.target.value] : [],
                    })
                  }
                >
                  <option value="">Separat prüfen</option>
                  {criteria.map((c) => (
                    <option value={c.id} key={c.id}>
                      {c.position} · {c.title}
                    </option>
                  ))}
                </select>
              </label>
            </div>
          </div>
        );
      })}
    </section>
  );
}
