import { useSessionState } from "./sessionState";
import { PersistenceNotice } from "./components/PersistenceNotice";
import {
  ArrowRight,
  LoaderCircle,
  Plus,
  ShieldCheck,
  Sparkles,
  TriangleAlert,
  X,
} from "lucide-react";
import { useComparison } from "./hooks/useComparison";
import { useWebMcp } from "./hooks/useWebMcp";
import { useWorkspacePosition } from "./hooks/useWorkspacePosition";
import { Sidebar } from "./components/Sidebar";
import { UploadDialog } from "./components/UploadDialog";
import { AssessmentDrawer } from "./components/AssessmentDrawer";
import { DocumentDrawer } from "./components/DocumentDrawer";
import { LiveAnalysisDialog } from "./components/LiveAnalysisDialog";
import { MatrixView } from "./views/MatrixView";
import { DocumentsView } from "./views/DocumentsView";
import { WorkflowView } from "./views/WorkflowView";
import { ConnectionView } from "./views/ConnectionView";
import { DecisionView } from "./views/DecisionView";
import { ChatView } from "./views/ChatView";
import type { Detail, Doc } from "./types";

const headings = {
  chat: ["Analyse-Chat", "Deine Analyse. Im Gespräch.", "Ergebnisse hinterfragen, Angebote vergleichen und offene Punkte mit Quellen klären."],
  decision: [
    "Entscheidungsmatrix",
    "Kriterien. Gewichte. Entscheidung.",
    "Maschinenprofile anpassen und belegte Bewertungen nachvollziehbar gewichten.",
  ],
  matrix: [
    "Angebotsvergleich",
    "Anforderungen. Im Vergleich.",
    "Angebote systematisch prüfen. Unterschiede mit Belegen verstehen.",
  ],
  documents: [
    "Dokumente",
    "Die Basis für deinen Vergleich.",
    "Anforderungskatalog, Referenzlastenheft und Lieferantenangebote an einem Ort.",
  ],
  workflow: [
    "Analyseablauf",
    "Schritt für Schritt. Nachvollziehbar.",
    "Jede Anforderung wird einzeln gegen jedes Angebot geprüft und gespeichert.",
  ],
  connection: [
    "Copilot-Verbindung",
    "Dein Zugang zu GitHub Copilot.",
    "Verbinde den freigegebenen Firmenzugang für die Analyse eigener Dokumente.",
  ],
};

export default function App() {
  const state = useComparison();
  const { project, view, error, busy, mode, pollError } = state;
  const [uploadOpen, setUploadOpen] = useSessionState("upload-open", false);
  const [detailIds, setDetailIds] = useSessionState<{ project: string; requirement: string; supplier: string } | null>("assessment-open", null);
  const [documentId, setDocumentId] = useSessionState<{ project: string; document: string } | null>("document-open", null);
  const requirement = project?.requirements.find(r => r.id === detailIds?.requirement);
  const supplier = project?.suppliers.find(s => s.id === detailIds?.supplier);
  const detail = detailIds?.project === project?.id && requirement && supplier ? { requirement, supplier } : null;
  const document = documentId?.project === project?.id ? project?.documents.find(d => d.id === documentId?.document) : null;
  const setDetail = (value: Detail | null) => setDetailIds(value && project ? { project: project.id, requirement: value.requirement.id, supplier: value.supplier.id } : null);
  const setDocument = (value: Doc | null) => setDocumentId(value && project ? { project: project.id, document: value.id } : null);
  const [name, title, subtitle] = headings[view];
  useWebMcp(project);
  useWorkspacePosition(project?.id, view);
  return (
    <div className="app-shell">
      <Sidebar state={state} />
      <main className="main">
        <header className="topbar">
          <span>
            Arbeitsbereich <span className="breadcrumb-separator">/</span>{" "}
            <strong>{name}</strong>
          </span>
          <span className="test-pill">
            <span />
            {project?.run.mode === "copilot" ? "Copilot-Auswertung" : project?.is_demo ? "Testumgebung" : "Arbeitsbereich"}
          </span>
        </header>
        <div className="page-content">
          <PersistenceNotice />
          <div className="page-heading">
            <div>
              <div className="eyebrow">TECHNISCHER ANGEBOTSVERGLEICH</div>
              <h1>{title}</h1>
              <p>{subtitle}</p>
            </div>
            <button
              className="button secondary"
              onClick={() => setUploadOpen(true)}
              disabled={!!busy}
            >
              <Plus size={17} />
              Neuer Vergleich
            </button>
          </div>
          {error && (
            <div className="error-banner" role="alert">
              <TriangleAlert size={19} />
              <span>{error}</span>
              <button
                className="icon-button"
                onClick={() => state.setError("")}
                aria-label="Fehlermeldung schließen"
              >
                <X size={16} />
              </button>
            </div>
          )}
          {pollError && (
            <div className="error-banner" role="status">
              <TriangleAlert size={18} />
              {pollError}
            </div>
          )}
          {!project ? (
            <div className="loading-panel">
              {error ? (
                <>
                  <TriangleAlert size={28} />
                  <p>Der lokale Server ist nicht erreichbar.</p>
                  <button
                    className="button secondary"
                    onClick={() => location.reload()}
                  >
                    Erneut laden
                  </button>
                </>
              ) : (
                <>
                  <LoaderCircle className="spin" size={26} />
                  <p>Vergleich wird geladen …</p>
                </>
              )}
            </div>
          ) : (
            <>
              {project.is_demo && (
                <div className="demo-banner">
                  <Sparkles size={18} />
                  <span>
                    <strong>Einfach ausprobieren.</strong> Fiktive
                    Beispieldaten. Die Analysebewertungen sind vorbereitet.
                    {view === "chat" ? " Der Chat nutzt echte Antworten von GitHub Copilot." : " Im Demomodus entstehen keine KI-Bewertungen."}
                  </span>
                  <button
                    onClick={() => void state.loadDemo()}
                    disabled={!!busy || project.run.status === "running"}
                  >
                    Beispiel neu laden <ArrowRight size={15} />
                  </button>
                </div>
              )}
              {view === "matrix" && (
                <MatrixView
                  key={project.id}
                  state={state}
                  project={project}
                  onDetail={setDetail}
                />
              )}
              {view === "documents" && (
                <DocumentsView
                  key={project.id}
                  project={project}
                  onUpload={() => setUploadOpen(true)}
                  onDocument={setDocument}
                  onUpdate={state.updateProject}
                />
              )}
              {view === "workflow" && (
                <WorkflowView project={project} onDetail={setDetail} />
              )}
              <div hidden={view !== "decision"}>
                <DecisionView
                  key={project.id}
                  project={project}
                  onUpdate={state.updateProject}
                  onDetail={setDetail}
                />
              </div>
              {view === "connection" && (
                <ConnectionView project={project} state={state} />
              )}
              <div hidden={view !== "chat"}><ChatView key={project.id} state={state} project={project} /></div>
              <div className="bottom-note">
                <ShieldCheck size={16} />
                <span>
                  {project.run.mode === "copilot" || mode === "copilot" || view === "chat"
                    ? "GitHub Copilot · Ergebnisse fachlich prüfen"
                    : "Demomodus · Fiktive Daten · Keine KI-Anfragen"}
                </span>
                <span>
                  FastAPI / Uvicorn <span className="version">v0.1</span>
                </span>
              </div>
            </>
          )}
        </div>
      </main>
      {uploadOpen && (
        <UploadDialog
          onClose={() => setUploadOpen(false)}
          onImport={(p) => {
            state.selectProject(p);
            if (p.matrix) state.setView("decision");
            setUploadOpen(false);
            void state.refreshHistory().catch(() => {});
          }}
          onDemo={() => {
            setUploadOpen(false);
            void state.loadDemo();
          }}
        />
      )}
      {detail && project && (
        <AssessmentDrawer
          key={detail.requirement.id + detail.supplier.id}
          project={project}
          detail={detail}
          onUpdate={state.updateProject}
          onClose={() => setDetail(null)}
          onDocument={(d) => {
            setDocument(d);
            setDetail(null);
          }}
        />
      )}
      {document && project && (
        <DocumentDrawer
          key={document.id}
          doc={project.documents.find((d) => d.id === document.id) ?? document}
          projectId={project.id}
          onClose={() => setDocument(null)}
        />
      )}
      {state.confirmLive && project && (
        <LiveAnalysisDialog state={state} project={project} />
      )}
    </div>
  );
}
