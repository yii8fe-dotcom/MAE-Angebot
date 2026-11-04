import { useState } from "react";
import { LoaderCircle } from "lucide-react";
import { api } from "../api";
import { useSessionState } from "../sessionState";
import { useSessionFiles } from "../hooks/useSessionFiles";
import type { Project } from "../types";
import { Modal } from "./Modal";

export function DocumentUpload({
  project,
  onUpdate,
  onClose,
}: {
  project: Project;
  onUpdate: (p: Project) => void;
  onClose: () => void;
}) {
  const draftKey = `document-upload:${project.id}`;
  const [kind, setKind] = useSessionState<"reference" | "offer">(draftKey + ":kind", "offer");
  const [supplierId, setSupplierId] = useSessionState(draftKey + ":supplier", project.suppliers[0]?.id ?? "");
  const [files, setFiles, filesReady] = useSessionFiles(draftKey);
  const file = files[0] ?? null;
  const [name, setName] = useSessionState(draftKey + ":name", "");
  const [replaces, setReplaces] = useSessionState(draftKey + ":replaces", "");
  const [reader, setReader] = useSessionState(draftKey + ":reader",
    project.documents.find((d) => d.active !== false && d.reader !== "text")
      ?.reader ?? "copilot_vision",
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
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
    if (!file.size || file.size > 10 * 1024 * 1024) {
      setError(
        "Die Datei muss Inhalt haben und darf höchstens 10 MB groß sein.",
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
      if (name.trim()) data.set("name", name.trim());
      if (replaces) data.set("replaces_document_id", replaces);
      onUpdate(
        await api<Project>(`/api/projects/${project.id}/documents`, {
          method: "POST",
          body: data,
        }),
      );
      setFiles([]);
      setName("");
      setReplaces("");
      onClose();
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
      title="Anlage oder neue Dokumentversion hinzufügen"
      onClose={() => {
        if (!busy) onClose();
      }}
    >
      <form
        className="modal-body"
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <p className="field-hint">
          Ergänzungen bleiben dem richtigen Lieferanten zugeordnet. Eine
          ersetzte Datei bleibt in der Historie; betroffene Bewertungen werden
          erneut geprüft.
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
            value={name}
            maxLength={120}
            required={kind === "offer" && !supplierId}
            onChange={(e) => setName(e.target.value)}
          />
        </label>
        <label className="compact-field">
          <span>Geltung</span>
          <select
            value={replaces}
            onChange={(e) => setReplaces(e.target.value)}
          >
            <option value="">Ergänzt die vorhandenen Unterlagen</option>
            {eligible.map((d) => (
              <option value={d.id} key={d.id}>
                Ersetzt vollständig: {d.name}
              </option>
            ))}
          </select>
        </label>
        <p className="field-hint">
          „Ersetzt vollständig“ nur wählen, wenn die alte Datei insgesamt ihre
          Gültigkeit verliert. Abschnittsbezogene Änderungen als Nachtrag
          ergänzen.
        </p>
        <label className="compact-field">
          <span>Datei (PDF, MD, TXT, Word (.docx) · max. 10 MB)</span>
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
        <p className="field-hint">
          Markdown-, Text- und Word-Dateien werden direkt als Text eingelesen. PDFs werden mit dem
          gewählten Verfahren erfasst.
        </p>
        {error && (
          <p className="run-error" role="alert">
            {error}
          </p>
        )}
        <div className="modal-actions">
          <button
            className="button primary"
            disabled={busy || !file}
            type="submit"
          >
            {busy && <LoaderCircle className="spin" size={15} />}Dokument
            übernehmen
          </button>
        </div>
      </form>
    </Modal>
  );
}
