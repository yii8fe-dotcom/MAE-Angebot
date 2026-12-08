import { ChevronRight, Download, Search } from "lucide-react";
import type { Detail, Project, Requirement } from "../../api/types";
import { RequirementSummary } from "./RequirementSummary";
import { StatusBadge, statusLabel } from "../../shared/components/StatusBadge";

export function MatrixTable({
  project,
  requirements,
  onDetail,
  onDiscuss,
  onReset,
  canDownloadReports,
  includeDeviations,
}: {
  project: Project;
  requirements: Requirement[];
  onDetail: (detail: Detail) => void;
  onDiscuss?: (requirement: Requirement) => void;
  onReset: () => void;
  canDownloadReports: boolean;
  includeDeviations: boolean;
}) {
  const results = new Map(
    project.results.map((r) => [`${r.requirement_id}|${r.supplier_id}`, r]),
  );
  return (
    <div className="matrix-scroll">
      <table className="matrix" aria-label="Anforderungen nach Lieferant" style={{ minWidth: `${17 + 10 * project.suppliers.length}rem` }}>
        <colgroup>
          <col className="requirement-column" />
          {project.suppliers.map(s => <col key={s.id} />)}
        </colgroup>
        <thead>
          <tr>
            <th scope="col">
              Anforderung <span>{project.requirements.length}</span>
            </th>
            {project.suppliers.map(s => (
              <th key={s.id} scope="col">
                {s.name}
                {project.results.length > 0 && <small>
                  {project.results.filter(r => r.supplier_id === s.id && r.status === "fulfilled").length} von {project.requirements.length} erfüllt
                </small>}
                {canDownloadReports && (
                  <a
                    className="supplier-report-link"
                    aria-label={`Fehlende Informationen als PDF für ${s.name}`}
                    href={`/api/projects/${encodeURIComponent(project.id)}/suppliers/${encodeURIComponent(s.id)}/missing-information.pdf${includeDeviations ? "?include_deviations=true" : ""}`}
                  >
                    <Download size={13} aria-hidden="true" />
                    Fehlende Angaben PDF
                  </a>
                )}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {requirements.map((req) => (
            <tr
              key={req.id}
              className={
                project.run.current_requirement === req.id ? "active-row" : ""
              }
            >
              <th scope="row" title={req.text}>
                <RequirementSummary requirement={req} onDiscuss={onDiscuss && (() => onDiscuss(req))} />
              </th>
              {project.suppliers.map((supplier) => {
                const result = results.get(`${req.id}|${supplier.id}`);
                const active =
                  project.run.status === "running" &&
                  project.run.current_requirement === req.id &&
                  project.run.current_supplier === supplier.id;
                return (
                  <td key={supplier.id}>
                    <button
                      className="assessment-cell"
                      aria-label={`${req.reference ?? req.id}, ${supplier.name}: ${statusLabel(result?.status, active)} – Details öffnen`}
                      onClick={() => onDetail({ requirement: req, supplier })}
                    >
                      <StatusBadge status={result?.status} running={active} />
                      {result && (
                        <span className="cell-evidence">
                          {result.evidence.length
                            ? `${result.evidence.length} ${result.evidence.length === 1 ? "Beleg" : "Belege"}`
                            : "Ohne Beleg"}
                        </span>
                      )}
                      <ChevronRight size={14} className="cell-arrow" aria-hidden="true" />
                    </button>
                  </td>
                );
              })}
            </tr>
          ))}
          {!requirements.length && (
            <tr>
              <td colSpan={project.suppliers.length + 1}>
                <div className="empty-search">
                  <Search size={23} />
                  <strong>
                    {!project.requirements.length && project.matrix
                      ? "Prüfkatalog ausstehend"
                      : "Keine passenden Anforderungen"}
                  </strong>
                  {!project.requirements.length && project.matrix && <span>Die Analyse ermittelt Anforderungen aus dem Lastenheft.</span>}
                  {!!project.requirements.length && (
                    <button className="text-button" onClick={onReset}>
                      Filter zurücksetzen
                    </button>
                  )}
                </div>
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
