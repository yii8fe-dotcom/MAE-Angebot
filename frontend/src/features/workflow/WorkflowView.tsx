import { Check, Workflow } from "lucide-react";
import type { Detail, Project, Requirement } from "../../api/types";
import { RequirementSummary } from "../matrix/RequirementSummary";
import { StatusBadge } from "../../shared/components/StatusBadge";
import { RunMeasurementsPanel } from "./RunMeasurements";
import { UncoveredStatementsPanel } from "./UncoveredStatements";
export function WorkflowView({
  project,
  onDetail,
  onDiscuss,
}: {
  project: Project;
  onDetail: (detail: Detail) => void;
  onDiscuss?: (requirement: Requirement) => void;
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
      <RunMeasurementsPanel key={project.id} projectId={project.id} running={project.run.status === "running"} />
      <UncoveredStatementsPanel key={`uncovered:${project.id}`} project={project} />
      {project.documents.some(d => d.active !== false && d.page_count > 0 && !d.read_complete) && (
        <p className="field-hint">Zuerst werden die PDF-Seiten erfasst, danach die Angebote geprüft.</p>
      )}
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
                <RequirementSummary requirement={req} onDiscuss={onDiscuss && (() => onDiscuss(req))} />
              </div>
              <div className="workflow-suppliers">
                {project.suppliers.map(s => (
                  <button
                    key={s.id}
                    aria-label={`${req.reference ?? req.id} bei ${s.name} prüfen`}
                    title={s.name}
                    onClick={() => onDetail({ requirement: req, supplier: s })}
                  >
                    <span className="supplier-logo">
                      {s.name[0]}
                    </span>
                    <StatusBadge
                      running={project.run.status === "running" && project.run.current_requirement === req.id && project.run.current_supplier === s.id}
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
          <strong>Pause und Stopp</strong>
          <p>
            Eine Pause beginnt nach dem aktuellen Schritt. „Stoppen“ bricht die laufende Anfrage ab. Gespeicherte Bewertungen bleiben erhalten.
          </p>
        </div>
      </div>
    </>
  );
}
