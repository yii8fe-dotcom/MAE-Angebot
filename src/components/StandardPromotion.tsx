import { useEffect, useState } from "react";
import { api } from "../api";
import {
  groupNames,
  type MatrixConfiguration,
  type StandardPromotion as Promotion,
} from "../matrixTypes";

export function StandardPromotion({
  projectId,
  matrix,
  disabled,
}: {
  projectId: string;
  matrix: MatrixConfiguration;
  disabled: boolean;
}) {
  const [preview, setPreview] = useState<Promotion | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  useEffect(() => {
    setPreview(null);
    setMessage("");
    setError("");
  }, [projectId, matrix.revision, disabled]);
  if (!matrix.standard_snapshot) return null;
  const base = `/api/projects/${projectId}/matrix`;
  async function act(publish: boolean) {
    setBusy(true);
    setError("");
    setMessage("");
    try {
      if (publish && preview) {
        const result = await api<{ revision: number }>(`${base}/standard`, {
          method: "POST",
          body: JSON.stringify({
            standard_revision: preview.revision,
            matrix_revision: matrix.revision,
          }),
        });
        setPreview(null);
        setMessage(
          `Standardversion ${result.revision} gespeichert. Neue Vergleiche dieses Maschinentyps übernehmen die Ergänzungen. Bestehende Vergleiche behalten ihren Stand.`,
        );
      } else {
        setPreview(
          await api<Promotion>(`${base}/standard-preview`, { method: "POST" }),
        );
      }
    } catch (e) {
      setError(
        e instanceof Error
          ? e.message
          : "Der Standard konnte nicht ergänzt werden.",
      );
    } finally {
      setBusy(false);
    }
  }
  const scenario = matrix.scenarios.find(
    (s) => s.id === matrix.active_scenario_id,
  );
  return (
    <section className="decision-panel">
      <h2>Standardvorlage ergänzen</h2>
      <p className="field-hint">
        Dieser Vergleich verwendet Standardversion{" "}
        {matrix.standard_snapshot.revision}. Eigene Ergänzungen gelten zunächst
        nur hier. Nach dem Speichern kannst du sie für künftige Vergleiche
        dieses Maschinentyps übernehmen.
      </p>
      <button
        type="button"
        className="button secondary"
        disabled={disabled || busy}
        onClick={() => void act(false)}
      >
        {busy ? "Wird geprüft …" : "Ergänzungen für Standard prüfen"}
      </button>
      {preview && !disabled && (
        <div className="profile-preview">
          <p>
            Diese Einträge werden zu Standardversion {preview.revision}{" "}
            hinzugefügt:
          </p>
          <ul>
            {preview.criteria.map((c) => (
              <li key={c.id}>Bewertungskriterium: {c.title}</li>
            ))}
            {preview.mandatory.map((m) => (
              <li key={m.id}>Muss-Prüfung: {m.title}</li>
            ))}
            {preview.requirements.map((r) => (
              <li key={r.id}>
                {r.priority}-Anforderung: {r.title}
                <p>{r.text}</p>
              </li>
            ))}
          </ul>
          {!!preview.criteria.length && scenario && (
            <details>
              <summary>Gewichte für künftige Vergleiche prüfen</summary>
              <p>
                Die aktuell gespeicherte Gewichtung wird zur Vorgabe für dieses
                Profil.
              </p>
              {Object.entries(groupNames).map(([id, title]) => (
                <div key={id}>
                  <strong>
                    {title}:{" "}
                    {((scenario.main[id] ?? 0) * 100).toLocaleString("de", {
                      maximumFractionDigits: 4,
                    })}{" "}
                    %
                  </strong>
                  <ul>
                    {matrix.criteria
                      .filter((c) => c.group_id === id && c.active)
                      .map((c) => (
                        <li key={c.id}>
                          {c.title}:{" "}
                          {((scenario.sub[c.id] ?? 0) * 100).toLocaleString(
                            "de",
                            { maximumFractionDigits: 4 },
                          )}{" "}
                          %
                        </li>
                      ))}
                  </ul>
                </div>
              ))}
            </details>
          )}
          <button
            type="button"
            className="button primary"
            disabled={busy}
            onClick={() => void act(true)}
          >
            In Standardvorlage übernehmen
          </button>
        </div>
      )}
      {error && (
        <p className="error-banner" role="alert">
          {error}
        </p>
      )}
      {message && (
        <p className="decision-notice" role="status">
          {message}
        </p>
      )}
    </section>
  );
}
