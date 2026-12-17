import { useEffect, useState } from "react";
import { api } from "../../api/api";
import type { Project, UncoveredStatement, UncoveredStatements } from "../../api/types";
import { DocumentDrawer } from "../documents/DocumentDrawer";

const FIRST = 20;
const reasons: Record<UncoveredStatement["reason"], string> = { binding: "Vorgabe", measure: "Messwert" };

/** Places of the specification that may lack a requirement, for a person to check. */
export function UncoveredStatementsPanel({ project }: { project: Project }) {
  const [data, setData] = useState<UncoveredStatements | null>(null);
  const [all, setAll] = useState(false);
  const [source, setSource] = useState<UncoveredStatement | null>(null);
  const running = project.run.status === "running";
  const count = project.requirements.length;
  useEffect(() => {
    // During a run the list still belongs to the previous requirements.
    if (running) return;
    const controller = new AbortController();
    api<UncoveredStatements>(`/api/projects/${project.id}/uncovered-statements`, { signal: controller.signal })
      .then(next => { if (!controller.signal.aborted) setData(next); })
      .catch(() => { if (!controller.signal.aborted) setData(null); });
    return () => controller.abort();
  }, [project.id, project.revision, running, count]);

  if (running || !data?.available || !data.checked) return null;
  const { places, checked } = data;
  if (!places.length) return (
    <p className="field-hint">Lückenprüfung: Alle {checked} Vorgaben und Messwerte des Lastenhefts sind einer Anforderung zugeordnet.</p>
  );
  const document = source && project.documents.find(item => item.id === source.document_id);
  const several = new Set(places.map(place => place.document_id)).size > 1;
  return (
    <details className="uncovered-statements">
      <summary>Mögliche Lücken: {places.length} von {checked} Stellen im Lastenheft ohne Anforderung</summary>
      <p className="field-hint">
        Diese Sätze und Tabellenzeilen enthalten eine Vorgabe oder einen Messwert, aber keine Anforderung bezieht sich darauf.
        Nicht jede Stelle ist ein Fehler. Die Prüfung nutzt keine KI und kostet nichts.
      </p>
      <ul>
        {(all ? places : places.slice(0, FIRST)).map(place => (
          <li key={`${place.document_id}:${place.section_id}:${place.text}`}>
            <button type="button" className="text-button" title={`${place.document_name} öffnen`} onClick={() => setSource(place)}>
              {several && `${place.document_name} · `}{place.label}
            </button>
            <small>{reasons[place.reason]}</small>
            <p>{place.text}</p>
          </li>
        ))}
      </ul>
      {!all && places.length > FIRST && (
        <button type="button" className="text-button" onClick={() => setAll(true)}>Alle {places.length} Stellen anzeigen</button>
      )}
      {source && document && (
        <DocumentDrawer key={`${source.document_id}:${source.section_id}`} doc={document} projectId={project.id}
          sectionId={source.section_id} onClose={() => setSource(null)} />
      )}
    </details>
  );
}
