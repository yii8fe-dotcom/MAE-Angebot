import { useState } from "react";
import { api } from "../../api/api";
import { useSessionState } from "../../shared/sessionState";
import type { Project, Supplier } from "../../api/types";

export function SupplierNotes({ project, supplier, onProjectUpdate, onStart }: {
  project: Project;
  supplier: Supplier;
  onProjectUpdate: (project: Project) => void;
  onStart: () => void;
}) {
  const [draft, setDraft] = useSessionState<string | null>(
    `reviews:${project.id}:supplier:${supplier.id}:notes`, null,
  );
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const saved = supplier.internal_notes ?? "";
  const text = draft ?? saved;

  async function save() {
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const updated = await api<Project>(`/api/projects/${project.id}/suppliers/${supplier.id}/notes`, {
        method: "PUT",
        body: JSON.stringify({ revision: project.revision ?? 1, internal_notes: text }),
      });
      onProjectUpdate(updated);
      setDraft(current => current === text ? null : current);
      setNotice("Lieferanteninformationen gespeichert.");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Die Lieferanteninformationen konnten nicht gespeichert werden.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="supplier-notes">
      <label className="compact-field">
        <span>Interne Lieferanteninformationen (optional)</span>
        <textarea
          value={text} rows={3} maxLength={8000} disabled={saving}
          aria-describedby="supplier-notes-hint"
          onChange={e => {
            setDraft(e.target.value === saved ? null : e.target.value);
            setError("");
            setNotice("");
          }}
        />
      </label>
      <p className="field-hint" id="supplier-notes-hint">
        Grundlagen sind LEB/LPB, Liefertreue, Projekterfahrung und Kommunikation. Ohne Angaben bewertet die KI diese Kriterien neutral.
      </p>
      <button className="button secondary" type="button"
        disabled={saving || text === saved || project.run.status === "running"}
        onClick={() => void save()}>
        {saving ? "Wird gespeichert …" : "Speichern"}
      </button>
      {error && <p className="error-banner" role="alert">{error}</p>}
      {notice && <div className="decision-notice" role="status">
        {notice}
        <button type="button" className="text-button" disabled={project.run.status === "running"} onClick={onStart}>Punkte neu berechnen</button>
      </div>}
    </div>
  );
}
