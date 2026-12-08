import { useEffect, useState } from "react";
import { api } from "../../api/api";
import {
  groupNames,
  type CustomProfileResult,
  type MatrixConfiguration,
  type StandardCatalogue,
  type StandardPromotion as Promotion,
} from "../../api/matrixTypes";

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
  const [profileName, setProfileName] = useState("");
  const [standardRevision, setStandardRevision] = useState<number | null>(null);
  const [reloadStandard, setReloadStandard] = useState(0);
  const hasStandard = !!matrix.standard_snapshot;
  useEffect(() => {
    setPreview(null);
    setMessage("");
    setError("");
  }, [projectId, matrix.revision, disabled]);
  useEffect(() => {
    if (!hasStandard) return;
    const controller = new AbortController();
    api<StandardCatalogue>("/api/matrix/standard", { signal: controller.signal })
      .then((value) => {
        if (!controller.signal.aborted) setStandardRevision(value.revision);
      })
      .catch((e) => {
        if (!controller.signal.aborted) {
          setError(
            e instanceof Error
              ? e.message
              : "Die aktuelle Standardversion konnte nicht geladen werden.",
          );
        }
      });
    return () => controller.abort();
  }, [projectId, hasStandard, reloadStandard]);
  if (!matrix.standard_snapshot) return null;
  const base = `/api/projects/${projectId}/matrix`;
  async function saveProfile() {
    if (standardRevision === null) return;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      const result = await api<CustomProfileResult>(`${base}/profile`, {
        method: "POST",
        body: JSON.stringify({
          name: profileName,
          standard_revision: standardRevision,
          matrix_revision: matrix.revision,
        }),
      });
      setStandardRevision(result.revision);
      setPreview(null);
      setProfileName("");
      setMessage(
        `Eigenes Profil „${result.name}“ gespeichert. Es steht unter „Neuer Vergleich“ zur Auswahl.`,
      );
    } catch (e) {
      setError(
        e instanceof Error ? e.message : "Das Profil konnte nicht gespeichert werden.",
      );
      // Read the current standard version again before the next attempt.
      setStandardRevision(null);
      setReloadStandard((value) => value + 1);
    } finally {
      setBusy(false);
    }
  }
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
        setStandardRevision(result.revision);
        setMessage(
          `Standardversion ${result.revision} gespeichert. Gilt für neue Vergleiche dieses Maschinentyps.`,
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
        Projektvorlage: Version {matrix.standard_snapshot.revision}. Gespeicherte Ergänzungen kannst du für neue Vergleiche dieses Maschinentyps übernehmen.
      </p>
      <button
        type="button"
        className="button secondary"
        disabled={disabled || busy}
        onClick={() => void act(false)}
      >
        {busy ? "Wird geprüft …" : "Ergänzungen prüfen"}
      </button>
      {preview && !disabled && (
        <div className="profile-preview">
          <p>
            Ergänzungen zu Standardversion {preview.revision}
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
                Die gespeicherten Gewichte werden Profilvorgabe.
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
      <h3>Als neues Profil speichern</h3>
      <p className="field-hint">
        Speichert die aktiven Kriterien, Gewichte und Muss-Prüfungen dieses Vergleichs als eigenes Profil auf diesem Computer. Punkte und Analyseergebnisse werden nicht übernommen.
      </p>
      <label className="field-label" htmlFor={`custom-profile-${projectId}`}>
        Profilname
      </label>
      <input
        className="text-input"
        id={`custom-profile-${projectId}`}
        maxLength={120}
        value={profileName}
        disabled={disabled || busy}
        onChange={(e) => setProfileName(e.target.value)}
      />
      <button
        type="button"
        className="button secondary"
        disabled={
          disabled || busy || !profileName.trim() || standardRevision === null
        }
        onClick={() => void saveProfile()}
      >
        Als neues Profil speichern
      </button>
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
