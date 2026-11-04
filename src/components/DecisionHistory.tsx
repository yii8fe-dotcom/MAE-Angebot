import { useEffect, useState } from "react";
import { api } from "../api";
import { groupNames } from "../matrixTypes";
import type { Project } from "../types";

type Revision = { revision: number; reason: string; created_at: string };
export function DecisionHistory({ project }: { project: Project }) {
  const [revisions, setRevisions] = useState<Revision[]>([]);
  const [snapshot, setSnapshot] = useState<Project | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const base = `/api/projects/${project.id}/revisions`;
  useEffect(() => {
    const controller = new AbortController();
    api<Revision[]>(base, { signal: controller.signal })
      .then(setRevisions)
      .catch((e) => {
        if (!controller.signal.aborted) setError(e.message);
      });
    return () => controller.abort();
  }, [base, project.revision]);
  async function read(revision: number) {
    setBusy(true);
    setError("");
    try {
      setSnapshot(await api<Project>(`${base}/${revision}`));
    } catch (e) {
      setError(
        e instanceof Error ? e.message : "Version konnte nicht geladen werden.",
      );
    } finally {
      setBusy(false);
    }
  }
  const weights = snapshot?.matrix?.scenarios.find(
    (s) => s.id === snapshot.matrix?.active_scenario_id,
  );
  return (
    <section className="decision-panel">
      <h2>Gespeicherte Projektversionen</h2>
      <p className="field-hint">
        Aktuell: Projektversion {project.revision ?? 1}, Matrixversion{" "}
        {project.matrix?.revision ?? 1}. Frühere Quellen, Bewertungen und
        Konfigurationen bleiben nachvollziehbar.
      </p>
      {error && (
        <p className="run-error" role="alert">
          {error}
        </p>
      )}
      {revisions.length ? (
        <div className="decision-table-scroll">
          <table className="decision-table">
            <thead>
              <tr>
                <th>Version</th>
                <th>Archiviert anlässlich</th>
                <th>Zeitpunkt</th>
                <th>Gespeicherter Stand</th>
              </tr>
            </thead>
            <tbody>
              {revisions.map((r) => (
                <tr key={r.revision}>
                  <td>{r.revision}</td>
                  <td>{r.reason}</td>
                  <td>{new Date(r.created_at).toLocaleString("de")}</td>
                  <td>
                    <div className="action-group">
                      <button
                        className="text-button"
                        disabled={busy}
                        onClick={() => void read(r.revision)}
                      >
                        Stand ansehen
                      </button>
                      <a
                        className="text-button"
                        download={`MAE-Version-${r.revision}.json`}
                        href={`${base}/${r.revision}`}
                      >
                        Version herunterladen
                      </a>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p>
          Die erste Konfiguration ist gespeichert. Weitere Änderungen erscheinen
          hier.
        </p>
      )}
      {snapshot && (
        <div className="profile-preview">
          <h3>
            Projektversion {snapshot.revision ?? ""} · {snapshot.name}
          </h3>
          <p>
            {snapshot.matrix?.template.profiles.find(
              (p) => p.id === snapshot.matrix?.profile_id,
            )?.name ?? "Anforderungskatalog"}{" "}
            · {snapshot.requirements.length} Anforderungen ·{" "}
            {snapshot.suppliers.length} Lieferanten · {snapshot.results.length}{" "}
            gespeicherte Bewertungen
          </p>
          <p className="field-hint">
            Bewertungsmodell: {snapshot.run.model ?? "Noch nicht gewählt"}.
            Gewichtungsszenario: {weights?.name ?? "Keines"}.
          </p>
          {weights && (
            <div className="status-counts">
              {Object.entries(groupNames).map(([key, title]) => (
                <span key={key}>
                  {title}:{" "}
                  {weights.main[key] == null
                    ? "Offen"
                    : ((weights.main[key] ?? 0) * 100).toLocaleString("de", {
                        maximumFractionDigits: 4,
                      }) + " %"}
                </span>
              ))}
            </div>
          )}
          <p className="field-hint">
            Dieser historische Stand ist schreibgeschützt. Der aktuelle
            Vergleich wird dadurch nicht verändert.
          </p>
        </div>
      )}
    </section>
  );
}
