import { useSessionState } from "../sessionState";
import { DocumentUpload } from "../components/DocumentUpload";
import {
  ArrowUpRight,
  Check,
  Download,
  FileSpreadsheet,
  FileText,
  ShieldCheck,
  TriangleAlert,
  Upload,
} from "lucide-react";
import { readerLabels, type Doc, type Project } from "../types";
export function DocumentsView({
  project,
  onUpload,
  onDocument,
  onUpdate,
}: {
  project: Project;
  onUpload: () => void;
  onDocument: (doc: Doc) => void;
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
            className="button secondary"
            onClick={() => setAdding(true)}
            disabled={project.run.status === "running"}
          >
            <Upload size={16} />
            Anlage / neue Version
          </button>
          <a className="button secondary" href="/api/examples">
            <Download size={16} />
            Beispieldateien
          </a>
          <button className="button primary" onClick={onUpload}>
            <Upload size={16} />
            Eigene Dokumente
          </button>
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
          <p>KI-erstellte Gliederung. Vollständige Zuordnung beweist noch keine fachliche Richtigkeit.</p>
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
                  ? "ANFORDERUNGSKATALOG"
                  : doc.kind === "reference"
                    ? "REFERENZLASTENHEFT"
                    : (
                        project.suppliers.find(
                          (s) =>
                            s.document_id === doc.id ||
                            s.document_ids?.includes(doc.id) ||
                            s.id === doc.supplier_id,
                        )?.name ?? "LIEFERANTENUNTERLAGE"
                      ).toUpperCase()}
              </small>
              <h3>{doc.name}</h3>
              {doc.active === false && (
                <p className="document-warning">
                  Ersetzte Version · bleibt als Quelle erhalten
                </p>
              )}
              <p>
                {doc.page_count
                  ? `${doc.sections.length}/${doc.page_count} Seiten erfasst`
                  : `${doc.sections.length} ${doc.kind === "catalog" ? "Anforderungen" : "Textabschnitte"}`}{" "}
                · {(doc.size / 1024).toFixed(1)} KB
              </p>
              <p className="reader-label">{readerLabels[doc.reader]}</p>
              <div className="document-card-bottom">
                <span>
                  <Check size={14} />
                  {doc.read_complete ? "Inhalt erfasst" : "Wartet auf Analyse"}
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
        />
      )}
      <div className="information-note">
        <ShieldCheck size={20} />
        <div>
          <strong>Originale und Ergebnisse bleiben im lokalen Projekt.</strong>
          <p>
            Beim Start erhält Copilot die PDF-Seiten als Bilder, auch bei Scans.
            Alternativ liest der konfigurierte lokale PDF-Extractor die PDFs.
            Word-Dateien werden mit Tabellen und Formatangaben eingelesen; eingebettete Bilder liest Copilot.
            Copilot gliedert die Inhalte vor der fachlichen Prüfung. Über die
            Dokumentkarten kannst du Originalseiten und Erfassung prüfen.
          </p>
        </div>
      </div>
    </>
  );
}
