import { useSessionState } from "./sessionState";
import { PersistenceNotice } from "./components/PersistenceNotice";
import {
  LoaderCircle,
  Plus,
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
import { chatTopic, discussInChat } from "./chatDraft";
import type { Detail, Doc, Requirement, Supplier } from "./types";

const headings = {
  chat: "Analyse-Chat",
  decision: "Entscheidungsmatrix",
  matrix: "Angebotsvergleich",
  documents: "Dokumente",
  workflow: "Analyseablauf",
  connection: "Copilot-Verbindung",
};

export default function App() {
  const state = useComparison();
  const { project, view, error, busy, pollError } = state;
  const [uploadOpen, setUploadOpen] = useSessionState("upload-open", false);
  const [detailIds, setDetailIds] = useSessionState<{ project: string; requirement: string; supplier: string } | null>("assessment-open", null);
  const [documentId, setDocumentId] = useSessionState<{ project: string; document: string; section?: string } | null>("document-open", null);
  const requirement = project?.requirements.find(r => r.id === detailIds?.requirement);
  const supplier = project?.suppliers.find(s => s.id === detailIds?.supplier);
  const detail = detailIds?.project === project?.id && requirement && supplier ? { requirement, supplier } : null;
  const document = documentId?.project === project?.id ? project?.documents.find(d => d.id === documentId?.document) : null;
  const setDetail = (value: Detail | null) => setDetailIds(value && project ? { project: project.id, requirement: value.requirement.id, supplier: value.supplier.id } : null);
  const setDocument = (value: Doc | null, section?: string) => setDocumentId(value && project ? { project: project.id, document: value.id, section } : null);
  const discuss = (requirement: Requirement, supplier?: Supplier) => {
    if (!project) return;
    discussInChat(project.id, chatTopic(requirement, supplier, project.suppliers));
    setDetail(null);
    state.setView("chat");
  };
  useWebMcp(project);
  useWorkspacePosition(project?.id, view);
  return (
    <div className="app-shell">
      <Sidebar state={state} />
      <main className="main">
        <header className="topbar">
          <h1>{headings[view]}</h1>
          <button className="button secondary" onClick={() => setUploadOpen(true)} disabled={!project || !!busy}>
            <Plus size={16} /> Neuer Vergleich
          </button>
        </header>
        <div className="page-content">
          <PersistenceNotice />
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
              {view === "matrix" && (
                <MatrixView
                  key={project.id}
                  state={state}
                  project={project}
                  onDetail={setDetail}
                  onDiscuss={discuss}
                />
              )}
              {view === "documents" && (
                <DocumentsView
                  key={project.id}
                  project={project}
                  onDocument={setDocument}
                  onStart={state.openStart}
                  onUpdate={state.updateProject}
                />
              )}
              {view === "workflow" && (
                <WorkflowView project={project} onDetail={setDetail} onDiscuss={discuss} />
              )}
              <div hidden={view !== "decision"}>
                <DecisionView
                  key={project.id}
                  project={project}
                  onUpdate={state.updateProject}
                  onDetail={setDetail}
                  onStart={state.openStart}
                />
              </div>
              {view === "connection" && (
                <ConnectionView project={project} state={state} />
              )}
              <div hidden={view !== "chat"}><ChatView key={project.id} state={state} project={project} /></div>
            </>
          )}
        </div>
      </main>
      {uploadOpen && project && (
        <UploadDialog
          onClose={() => setUploadOpen(false)}
          onImport={(p) => {
            state.importedProject(p);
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
          onDocument={setDocument}
          onDiscuss={() => discuss(detail.requirement, detail.supplier)}
        />
      )}
      {document && project && (
        <DocumentDrawer
          key={JSON.stringify([document.id, documentId?.section])}
          doc={document}
          sectionId={documentId?.section}
          projectId={project.id}
          onClose={() => setDocument(null)}
        />
      )}
      {state.confirmLive && project && (
        <LiveAnalysisDialog key={project.id} state={state} project={project} />
      )}
    </div>
  );
}
