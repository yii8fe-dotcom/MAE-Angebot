import { useSessionState } from "../../shared/sessionState";
import { DocumentUpload } from "./DocumentUpload";
import {
  ArrowUpRight,
  Check,
  Clock3,
  Download,
  FileSpreadsheet,
  FileText,
  ShieldCheck,
  TriangleAlert,
  Upload,
} from "lucide-react";
import type { Doc, Project } from "../../api/types";
export function DocumentsView({
  project,

  onDocument,
  onStart,
  onUpdate,
}: {
  project: Project;

  onDocument: (doc: Doc) => void;
  onStart: () => void;
  onUpdate: (project: Project) => void;
}) {
  const [adding, setAdding] = useSessionState(`documents:${project.id}:adding`, false);
  const [showOld, setShowOld] = useSessionState(`documents:${project.id}:old`, false);
  const plans = Object.values(project.analysis?.document_plans ?? {}).filter((plan) =>
    project.documents.some((d) => d.id === plan.document_id && (showOld || d.active !== false)),
  );
  return (
    <>
      <div className="documents-actions">
        <span>
          {project.documents.length} Dokumente · {project.requirements.length}{" "}
          Anforderungen
        </span>
        <div className="action-group">
          <button
            className="button primary"
            onClick={() => setAdding(true)}
            disabled={project.run.status === "running"}
          >
            <Upload size={16} />
            Dokument hinzufügen
          </button>
          <a className="button secondary" href="/api/examples">
            <Download size={16} />
            Beispieldateien
          </a>
        </div>
      </div>
      {!!plans.length && (
        <details className="coverage-details">
          <summary>Fachliche Dokumentgliederung</summary>
          {plans.map((plan) => (
            <div key={plan.document_id}>
              <h3>{project.documents.find((d) => d.id === plan.document_id)?.name}</h3>
              <ul>{plan.groups.map((group, i) => <li key={i}>
                {group.topic} · {group.primary_ids.length} Quellelemente
                {group.context_ids.length > 0 ? ` · ${group.context_ids.length} Kontextbezüge` : ""}
                {group.uncertainty && <p>{group.uncertainty}</p>}
              </li>)}</ul>
              {plan.uncertainties.map((warning, i) => <p key={i}>{warning}</p>)}
            </div>
          ))}
          <p>KI-Gliederung · fachlich ungeprüft</p>
        </details>
      )}
      {project.documents.some((d) => d.active === false) && (
        <label className="check-field">
          <input
            type="checkbox"
            checked={showOld}
            onChange={(e) => setShowOld(e.target.checked)}
          />
          Ersetzte Dokumentversionen anzeigen
        </label>
      )}
      <div className="document-grid">
        {project.documents
          .filter((d) => showOld || d.active !== false)
          .map((doc) => (
            <button
              key={doc.id}
              className="document-card"
              onClick={() => onDocument(doc)}
            >
              <div className="document-card-top">
                <span
                  className={
                    "document-symbol " + (doc.kind === "catalog" ? "excel" : "")
                  }
                >
                  {doc.kind === "catalog" ? (
                    <FileSpreadsheet size={25} />
                  ) : (
                    <FileText size={25} />
                  )}
                </span>
                <span className="file-extension">
                  {doc.name.split(".").pop()?.toUpperCase()}
                </span>
              </div>
              <small>
                {doc.kind === "catalog"
                  ? "Anforderungskatalog"
                  : doc.kind === "reference"
                    ? "Referenzlastenheft"
                    : (
                        project.suppliers.find(
                          (s) =>
                            s.document_id === doc.id ||
                            s.document_ids?.includes(doc.id) ||
                            s.id === doc.supplier_id,
                        )?.name ?? "Lieferantenunterlage"
                      )}
              </small>
              <h3>{doc.name}</h3>
              {doc.active === false && (
                <p className="document-warning">
                  Ersetzt · als Quelle verfügbar
                </p>
              )}

              <div className="document-card-bottom">
                <span>
                  {doc.read_complete ? <Check size={14} /> : <Clock3 size={14} />}
                  {doc.page_count
                    ? `${doc.sections.length}/${doc.page_count} Seiten erfasst`
                    : `${doc.sections.length} ${doc.kind === "catalog" ? "Anforderungen" : "Abschnitte"}`}
                  {!doc.read_complete && " · Erfassung offen"}
                </span>
                <ArrowUpRight size={17} />
              </div>
              {!!doc.warnings.length && (
                <span className="document-warning">
                  <TriangleAlert size={14} />
                  Hinweise zur Erfassung
                </span>
              )}
            </button>
          ))}
      </div>
      {adding && (
        <DocumentUpload
          project={project}
          onUpdate={onUpdate}
          onClose={() => setAdding(false)}
          onStart={() => { setAdding(false); onStart(); }}
        />
      )}
      <div className="information-note">
        <ShieldCheck size={20} />
        <div>
          <strong>Originale und Ergebnisse sind lokal gespeichert.</strong>
          <p>
            Bei einer Copilot-Analyse werden Dokumenttexte zur Prüfung übertragen.
            {project.documents.some(d => d.active !== false && d.reader === "copilot_vision") && " Bei visueller PDF-Erfassung erhält Copilot Seitenbilder."}
            {project.documents.some(d => d.active !== false && d.reader === "pdf_extractor") && " Bei lokaler PDF-Erfassung erhält Copilot den erfassten Inhalt."}
            {project.documents.some(d => d.active !== false && d.images?.length) && " Eingebettete Dokumentbilder werden ebenfalls übertragen."}
          </p>
        </div>
      </div>
    </>
  );
}
