import { Check, Workflow } from "lucide-react";
import type { Detail, Project } from "../types";
import { StatusBadge } from "../components/StatusBadge";
export function WorkflowView({
  project,
  onDetail,
}: {
  project: Project;
  onDetail: (detail: Detail) => void;
}) {
  const results = new Map(
    project.results.map((r) => [`${r.requirement_id}|${r.supplier_id}`, r]),
  );
  return (
    <>
      <div className="workflow-summary">
        <div>
          <span className="summary-number">{project.requirements.length}</span>
          <span>Anforderungen</span>
        </div>
        <span className="summary-times">×</span>
        <div>
          <span className="summary-number">{project.suppliers.length}</span>
          <span>Angebote</span>
        </div>
        <span className="summary-times">=</span>
        <div>
          <span className="summary-number">
            {project.requirements.length * project.suppliers.length}
          </span>
          <span>Einzelbewertungen</span>
        </div>
        <span className="workflow-mode">
          {project.run.mode === "copilot" || !project.is_demo
            ? "GitHub Copilot"
            : "Demomodus"}
          <small>{project.results.length} bereits gespeichert</small>
        </span>
      </div>
      <p className="field-hint">
        PDFs werden zuerst Seite für Seite gelesen. Erst danach beginnt der
        Anforderungsvergleich mit den vollständig erfassten Inhalten.
      </p>
      <div className="workflow-list">
        {project.requirements.map((req, i) => {
          const count = project.results.filter(
            (r) => r.requirement_id === req.id,
          ).length;
          return (
            <div
              className={
                "workflow-row " +
                (project.run.current_requirement === req.id ? "current" : "")
              }
              key={req.id}
            >
              <span
                className={
                  "step-index " +
                  (count === project.suppliers.length ? "finished" : "")
                }
              >
                {count === project.suppliers.length ? (
                  <Check size={17} />
                ) : (
                  String(i + 1).padStart(2, "0")
                )}
              </span>
              <div className="workflow-title">
                <small>
                  {req.id} · {req.category}
                </small>
                <strong>{req.title}</strong>
              </div>
              <div className="workflow-suppliers">
                {project.suppliers.map((s, j) => (
                  <button
                    key={s.id}
                    aria-label={`${req.id} bei ${s.name} prüfen`}
                    title={s.name}
                    onClick={() => onDetail({ requirement: req, supplier: s })}
                  >
                    <span className={"supplier-logo supplier-" + j}>
                      {s.name[0]}
                    </span>
                    <StatusBadge
                      status={results.get(`${req.id}|${s.id}`)?.status}
                    />
                  </button>
                ))}
              </div>
              <span className="step-count">
                {count}/{project.suppliers.length}
              </span>
            </div>
          );
        })}
      </div>
      <div className="information-note">
        <Workflow size={20} />
        <div>
          <strong>Fortsetzen, wo du aufgehört hast.</strong>
          <p>
            Jede abgeschlossene Bewertung wird gespeichert. Eine Pause beendet
            den aktuellen Schritt; „Stoppen“ bricht die laufende Anfrage ab.
            Bereits gespeicherte Ergebnisse bleiben erhalten.
          </p>
        </div>
      </div>
    </>
  );
}
