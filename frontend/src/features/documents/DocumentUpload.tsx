import { useState } from "react";
import { LoaderCircle } from "lucide-react";
import { api } from "../../api/api";
import { useSessionState } from "../../shared/sessionState";
import { useSessionFiles } from "./useSessionFiles";
import type { Project } from "../../api/types";
import { Modal } from "../../shared/components/Modal";

export function DocumentUpload({
  project,
  onUpdate,
  onClose,
  onStart,
}: {
  project: Project;
  onUpdate: (p: Project) => void;
  onClose: () => void;
  onStart: () => void;
}) {
  const draftKey = `document-upload:${project.id}`;
  const [kind, setKind] = useSessionState<"reference" | "offer">(draftKey + ":kind", "offer");
  const [supplierId, setSupplierId] = useSessionState(draftKey + ":supplier", project.suppliers[0]?.id ?? "");
  const [files, setFiles, filesReady] = useSessionFiles(draftKey);
  const file = files[0] ?? null;
  const [name, setName] = useSessionState(draftKey + ":name", "");
  const newSupplier = kind === "offer" && !supplierId;
  const [supplierName, setSupplierName] = useSessionState<string | null>(
    draftKey + ":new-name", newSupplier && name ? name : null,
  );
  const suggestedName = file ? (file.name.replace(/\.[^.]+$/, "") || file.name).slice(0, 120) : "";
  const displayName = newSupplier ? supplierName ?? suggestedName : name;
  const [replaces, setReplaces] = useSessionState(draftKey + ":replaces", "");
  const [reader, setReader] = useSessionState(draftKey + ":reader",
    project.documents.find((d) => d.active !== false && d.reader !== "text")
      ?.reader ?? "copilot_vision",
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [uploaded, setUploaded] = useState("");
  const supplier = project.suppliers.find((s) => s.id === supplierId);
  const eligible = project.documents.filter(
    (d) =>
      d.active !== false &&
      d.kind === kind &&
      (kind === "reference" ||
        supplier?.document_id === d.id ||
        supplier?.document_ids?.includes(d.id) ||
        d.supplier_id === supplierId),
  );
  async function submit() {
    if (!file) return;
    if (!file.size || file.size > 50 * 1024 * 1024) {
      setError(
        "Die Datei muss Inhalt haben und darf höchstens 50 MB groß sein.",
      );
      return;
    }
    setBusy(true);
    setError("");
    try {
      const data = new FormData();
      data.set("file", file);
      data.set("kind", kind);
      data.set("pdf_reader", reader);
      if (kind === "offer" && supplierId) data.set("supplier_id", supplierId);
      if (displayName.trim()) data.set("name", displayName.trim());
      if (replaces) data.set("replaces_document_id", replaces);
      const updated = await api<Project>(`/api/projects/${project.id}/documents`, {
        method: "POST",
        body: data,
      });
      onUpdate(updated);
      if (newSupplier) {
        const added = updated.suppliers.find(s => !project.suppliers.some(previous => previous.id === s.id));
        if (added) setSupplierId(added.id);
      }
      setFiles([]);
      setName("");
      setSupplierName(null);
      setReplaces("");
      setUploaded(file.name);
    } catch (e) {
      setError(
        e instanceof Error
          ? e.message
          : "Die Datei konnte nicht ergänzt werden.",
      );
    } finally {
      setBusy(false);
    }
  }
  return (
    <Modal
      title="Dokument hinzufügen"
      onClose={() => {
        if (!busy) onClose();
      }}
    >
      {uploaded ? <div className="modal-body">
        <p role="status"><strong>{uploaded}</strong> übernommen.</p>
        <div className="modal-actions">
          <button type="button" className="button secondary" onClick={onClose}>Fertig</button>
          <button type="button" className="button primary" onClick={onStart}>Analyse vorbereiten</button>
        </div>
      </div> : <form
        className="modal-body"
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <p className="field-hint">
          {kind === "reference" ? "Neu zu prüfen: alle Einzelurteile." : newSupplier
            ? "Neu zu prüfen: die Einzelurteile des neuen Lieferanten."
            : `Neu zu prüfen: die Einzelurteile von ${supplier?.name ?? "diesem Lieferanten"}.`}
        </p>
        <label className="compact-field">
          <span>Dokumentrolle</span>
          <select
            value={kind}
            onChange={(e) => {
              setKind(e.target.value as typeof kind);
              setReplaces("");
            }}
          >
            <option value="offer">Lieferantenangebot / Anlage</option>
            <option value="reference">Referenzlastenheft / Nachtrag</option>
          </select>
        </label>
        {kind === "offer" && (
          <label className="compact-field">
            <span>Lieferant</span>
            <select
              value={supplierId}
              onChange={(e) => {
                setSupplierId(e.target.value);
                setReplaces("");
              }}
            >
              {project.suppliers.map((s) => (
                <option value={s.id} key={s.id}>
                  {s.name}
                </option>
              ))}
              <option value="" disabled={project.suppliers.length >= 8}>
                Neuer Lieferant
              </option>
            </select>
          </label>
        )}
        <label className="compact-field">
          <span>
            {kind === "offer" && !supplierId
              ? "Name des neuen Lieferanten"
              : "Bezeichnung (optional)"}
          </span>
          <input
            value={displayName}
            maxLength={120}
            required={kind === "offer" && !supplierId}
            onChange={(e) => newSupplier ? setSupplierName(e.target.value) : setName(e.target.value)}
          />
        </label>
        <label className="compact-field">
          <span>Geltung</span>
          <select
            value={replaces}
            onChange={(e) => setReplaces(e.target.value)}
          >
            <option value="">Nachtrag</option>
            {eligible.map((d) => (
              <option value={d.id} key={d.id}>
                Ersetzt vollständig: {d.name}
              </option>
            ))}
          </select>
        </label>
        <p className="field-hint">
          Wähle bei Teiländerungen „Nachtrag“. Ersetzte Dateien bleiben in der Historie.
        </p>
        <label className="compact-field">
          <span>Datei (PDF, MD, TXT, Word (.docx) · max. 50 MB)</span>
          <input
            type="file"
            accept=".pdf,.md,.txt,.docx"
            required={!file}
            disabled={!filesReady}
            onChange={(e) => setFiles(Array.from(e.target.files ?? []))}
          />
          {file && <span className="field-hint">Ausgewählt: {file.name}</span>}
        </label>
        <label className="compact-field">
          <span>PDF-Erfassung</span>
          <select
            value={reader}
            onChange={(e) => setReader(e.target.value as typeof reader)}
          >
            <option value="copilot_vision">
              Copilot Vision – PDF-Seiten lesen
            </option>
            <option value="pdf_extractor">Lokaler PDF-Extraktor</option>
          </select>
        </label>
        {file?.name.toLowerCase().endsWith(".pdf") && <p className="field-hint">
          {reader === "copilot_vision" ? "Bei Analysestart erhält Copilot die PDF-Seiten als Bilder." : "Der lokale PDF-Extractor liest die Datei. Copilot bewertet den erfassten Inhalt."}
        </p>}
        {error && (
          <p className="run-error" role="alert">
            {error}
          </p>
        )}
        <div className="modal-actions">
          <button
            className="button primary"
            disabled={busy || !file || (newSupplier && !displayName.trim())}
            type="submit"
          >
            {busy && <LoaderCircle className="spin" size={15} />}Dokument
            übernehmen
          </button>
        </div>
      </form>}
    </Modal>
  );
}
