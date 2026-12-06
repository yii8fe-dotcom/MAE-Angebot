import { ArrowRight, FileText, Files, ListChecks } from "lucide-react";
import { runLabels, type Project } from "../../api/types";

export function ProjectSummary({ project, onDocuments, onDemo, demoDisabled, demoMode }: {
  project: Project;
  onDocuments: () => void;
  onDemo: () => void;
  demoDisabled: boolean;
  demoMode: boolean;
}) {
  const references = project.documents.filter(d => d.kind === "reference" && d.active !== false);
  const referencesRead = references.filter(d => d.read_complete).length;
  return (
    <section className="project-panel" aria-label="Projektübersicht">
      <div className="project-header">
        <h2>{project.name}</h2>
        {project.is_demo && <span className="project-mode">
          {demoMode ? "Beispielprojekt · Vorbereitete Bewertungen" : "Beispielprojekt"}
        </span>}
        <span className={`ready-pill ${project.run.status}`}>{runLabels[project.run.status]}</span>
      </div>
      <div className="document-strip">
        <span><ListChecks size={16} />
          {project.matrix && `${project.matrix.criteria.filter(c => c.active).length} aktive Kriterien · `}
          {project.matrix && !project.requirements.length ? "Zuordnung ausstehend" : `${project.requirements.length} Anforderungen`}
        </span>
        <span><FileText size={16} />
          {references.length ? `Referenz ${referencesRead}/${references.length} erfasst` : "Keine Referenz"}
        </span>
        <span><Files size={16} />{project.suppliers.length} Lieferanten</span>
        <div className="project-actions">
          {project.is_demo && <button className="text-button" onClick={onDemo} disabled={demoDisabled}>Neues Beispiel anlegen</button>}
          <button className="text-button" onClick={onDocuments}>Dokumente öffnen <ArrowRight size={14} /></button>
        </div>
      </div>
    </section>
  );
}
