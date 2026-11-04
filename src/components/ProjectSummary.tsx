import { ArrowRight, Check, FileText, Files, LayoutGrid } from "lucide-react";
import { runLabels, type Project } from "../types";
export function ProjectSummary({
  project,
  onDocuments,
}: {
  project: Project;
  onDocuments: () => void;
}) {
  const references = project.documents.filter(
    (d) => d.kind === "reference" && d.active !== false,
  );
  const referencesRead = references.filter((d) => d.read_complete).length;
  return (
    <section className="project-panel">
      <div className="project-header">
        <div className="project-icon">
          <LayoutGrid size={23} />
        </div>
        <div>
          <h2>{project.name}</h2>
          <p>
            Technische Beschaffung <span>·</span>{" "}
            {project.is_demo ? "Beispielprojekt" : "Eigene Dokumente"}
          </p>
        </div>
        <span
          className={
            "ready-pill " + (project.run.status === "running" ? "running" : "")
          }
        >
          {runLabels[project.run.status]}
        </span>
      </div>
      <div className="document-strip">
        <div>
          <span className="doc-type excel">X</span>
          <span>
            {project.matrix ? "Maschinenkriterien" : "Anforderungskatalog"}
            <small>
              {project.matrix
                ? `${project.matrix.criteria.filter((c) => c.active).length} aktiv · ${project.requirements.length ? `${project.requirements.length} Anforderungen` : "Zuordnung ausstehend"}`
                : `${project.requirements.length} Anforderungen`}
            </small>
          </span>
          <Check size={16} />
        </div>
        <div>
          <span className="doc-type">
            <FileText size={17} />
          </span>
          <span>
            Referenzlastenheft
            <small>
              {references.length > 0 && referencesRead === references.length
                ? "Inhalt erfasst"
                : `${referencesRead} von ${references.length} Dateien erfasst`}
            </small>
          </span>
          <Check size={16} />
        </div>
        <div>
          <span className="doc-type">
            <Files size={18} />
          </span>
          <span>
            {project.suppliers.length} Lieferantenpakete
            <small>Dateien importiert</small>
          </span>
          <Check size={16} />
        </div>
        <button className="text-button" onClick={onDocuments}>
          Dokumente ansehen <ArrowRight size={15} />
        </button>
      </div>
    </section>
  );
}
