import { ChevronRight, Search } from "lucide-react";
import { labels, type Detail, type Project, type Requirement } from "../types";
import { StatusBadge } from "./StatusBadge";

export function MatrixTable({
  project,
  requirements,
  onDetail,
  onReset,
}: {
  project: Project;
  requirements: Requirement[];
  onDetail: (detail: Detail) => void;
  onReset: () => void;
}) {
  const results = new Map(
    project.results.map((r) => [`${r.requirement_id}|${r.supplier_id}`, r]),
  );
  return (
    <div className="matrix-scroll">
      <table className="matrix">
        <thead>
          <tr>
            <th>
              Anforderung <span>{project.requirements.length}</span>
            </th>
            {project.suppliers.map((s, i) => (
              <th key={s.id}>
                <div className={"supplier-logo supplier-" + i}>{s.name[0]}</div>
                <div>
                  {s.name}
                  <small>
                    {project.results.length
                      ? `${project.results.filter((r) => r.supplier_id === s.id && r.status === "fulfilled").length} von ${project.requirements.length} erfüllt`
                      : `Lieferant ${String.fromCharCode(65 + i)}`}
                  </small>
                </div>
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
              <td>
                <small className="requirement-id">
                  {req.id} <span>{req.category}</span>
                  <b>{req.priority}</b>
                </small>
                <strong>{req.title}</strong>
                <small className="requirement-text" title={req.text}>
                  {req.text}
                </small>
              </td>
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
                      aria-label={`${req.id}, ${supplier.name}: ${result ? labels[result.status] : "Ausstehend"} – Details öffnen`}
                      onClick={() => onDetail({ requirement: req, supplier })}
                    >
                      <StatusBadge status={result?.status} running={active} />
                      {result && (
                        <span className="cell-evidence">
                          {result.evidence.length
                            ? `${result.evidence.length} ${result.evidence.length === 1 ? "Beleg" : "Belege"}`
                            : "Ohne Beleg"}
                          <ChevronRight size={12} />
                        </span>
                      )}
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
                      ? "Der Prüfkatalog entsteht bei der Analyse"
                      : "Keine passenden Anforderungen"}
                  </strong>
                  <span>
                    {!project.requirements.length && project.matrix
                      ? "Das Lastenheft wird zuerst erfasst und den aktiven Maschinenkriterien zugeordnet. Danach erscheinen die einzelnen Angebotsprüfungen hier."
                      : "Ändere den Suchbegriff oder den Filter."}
                  </span>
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
