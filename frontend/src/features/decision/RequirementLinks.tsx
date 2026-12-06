import { ArrowUpRight } from "lucide-react";
import { labels, type Detail, type Requirement, type Result, type Supplier } from "../../api/types";

export function RequirementLinks({ requirements, supplier, results, showTitles, onDetail }: {
  requirements: Requirement[];
  supplier: Supplier;
  results: Result[];
  showTitles?: boolean;
  onDetail: (detail: Detail) => void;
}) {
  const count = requirements.length;
  if (!count) return null;
  const byRequirement = new Map(results.map(r => [r.requirement_id, r]));
  return (
    <details className="requirement-links">
      <summary>
        {count} {showTitles && "zugeordnete "}{count === 1 ? "Anforderung" : "Anforderungen"}
      </summary>
      <div className="source-links">
        {requirements.map(requirement => {
          const result = byRequirement.get(requirement.id);
          return (
            <button type="button" className="text-button" key={requirement.id}
              onClick={() => onDetail({ requirement, supplier })}>
              {requirement.reference ?? requirement.id} · {showTitles && requirement.title + " · "}
              {result ? labels[result.status] : "ausstehend"}
              {result?.reviewed_at && " · manuell geprüft"}
              {showTitles && <ArrowUpRight size={13} />}
            </button>
          );
        })}
      </div>
    </details>
  );
}
