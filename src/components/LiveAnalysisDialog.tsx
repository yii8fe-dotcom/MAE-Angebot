import { useState } from "react";
import { Play, PlugZap } from "lucide-react";
import type { ComparisonController } from "../hooks/useComparison";
import type { Project } from "../types";
import { Modal } from "./Modal";
import { ModelOptionsFields } from "./ModelOptionsFields";
import { contextLabel, effortLabel } from "../modelOptions";
import { useSessionState } from "../sessionState";
import type { WeightScenario } from "../matrixTypes";
import { WeightingEditor } from "./WeightingEditor";
import { weightProblems } from "../matrixLogic";
export function LiveAnalysisDialog({
  state,
  project,
}: {
  state: ComparisonController;
  project: Project;
}) {
  const [consent, setConsent] = useState(false);
  const [weights, setWeights] = useSessionState<WeightScenario | null>(
    `start:weights:${project.id}:${project.matrix?.revision ?? 0}`, null,
  );
  const defaults = project.matrix?.scenarios.find(s => s.id === project.matrix?.active_scenario_id);
  const invalidWeights = weights && project.matrix ? weightProblems(weights, project.matrix.criteria) : [];
  const total = project.requirements.length * project.suppliers.length;
  const pages = project.documents
    .filter(
      (d) =>
        d.active !== false && d.reader === "copilot_vision" && !d.read_complete,
    )
    .reduce((count, d) => count + d.page_count - d.sections.length, 0);
  return (
    <Modal
      title="Analyse mit GitHub Copilot starten"
      wide={!!project.matrix}
      onClose={() => state.setConfirmLive(false)}
    >
      <div className="modal-body">
        <p>
          Für <strong>{project.name}</strong> werden noch{" "}
          <strong>
            {pages > 0 ? `${pages} PDF-Seiten visuell gelesen und ` : ""}
            {Math.max(0, total - project.results.length)} bisher bekannte
            Einzelbewertungen
          </strong>{" "}
          mit{" "}
          <strong>
            {state.connection.models.find((m) => m.id === state.model)?.name ??
              state.model}
          </strong>{" "}
          bearbeitet. Bei der Erschließung des Lastenhefts können weitere
          Anforderungen und Prüfschritte entstehen.
        </p>
        <p className="field-hint">
          Effort: {effortLabel(state.modelOptions.reasoning_effort)}. Kontext: {contextLabel(state.connection.models.find(m => m.id === state.model), state.modelOptions.context_tier)}.
        </p>
        <div className="information-note">
          <PlugZap size={20} />
          <p>
            Copilot erhält die zu lesenden PDF-Seiten als Bilder. Referenz und
            Angebote werden in begrenzten, zusammengehörigen Abschnitten
            geprüft. Die Anfragen nutzen das Copilot-Kontingent des
            konfigurierten Zugangs.
          </p>
        </div>
        {pages > 0 && (
          <p className="field-hint">
            PDF-Lesemodell:{" "}
            {state.connection.models.find(
              (m) => m.id === (state.readerModel || state.model),
            )?.name ??
              (state.readerModel || state.model)}
            . Bewertungsmodell:{" "}
            {state.connection.models.find((m) => m.id === state.model)?.name ??
              state.model}
            .
            {" "}PDF-Effort: {effortLabel((state.readerModel ? state.readerOptions : state.modelOptions).reasoning_effort)}.
            {" "}PDF-Kontext: {contextLabel(state.connection.models.find(m => m.id === (state.readerModel || state.model)), (state.readerModel ? state.readerOptions : state.modelOptions).context_tier)}.
          </p>
        )}
        <label className="compact-field">
          <span>Modell für die Kriterienzuordnung</span>
          <select value={state.mappingModel} onChange={e => state.setMappingModel(e.target.value)}>
            <option value="">Wie Bewertungsmodell</option>
            {state.connection.models.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}
          </select>
        </label>
        {state.mappingModel && <ModelOptionsFields
          model={state.connection.models.find(m => m.id === state.mappingModel)}
          options={state.mappingOptions} onChange={state.setMappingOptions}
          disabled={!!state.busy} prefix="mapping" />}
        <p className="field-hint">Für die Kriterienzuordnung kann ein günstigeres freigegebenes Modell gewählt werden. Die fachlichen Vergleiche verwenden weiterhin das Bewertungsmodell.</p>
        <label className="compact-field">
          <span>Parallele Textaufträge</span>
          <select value={state.textConcurrency} onChange={e => state.setTextConcurrency(Number(e.target.value))}>
            <option value={1}>1 · konservativer Standard</option>
            <option value={2}>2</option>
            <option value={3}>3</option>
            <option value={4}>4</option>
          </select>
        </label>
        <p className="field-hint">Mehr gleichzeitige Aufträge können schneller sein und früher Copilot-Limits erreichen. PDF-Seiten werden weiterhin einzeln gelesen.</p>
        <label className="compact-field">
          <span>Prüfumfang</span>
          <select
            value={state.analysisMode}
            onChange={(e) =>
              state.setAnalysisMode(e.target.value as "targeted" | "exhaustive" | "catalogue_batched")
            }
          >
            <option value="catalogue_batched">Anforderungskatalog · Zehnerpakete · höchstens 100 je Session</option>
            <option value="targeted">
              Gezielte Prüfung mit erweitertem Durchlauf
            </option>
            <option value="exhaustive">
              Vollständige Gegenprüfung jeder Anforderung (mehr Aufwand)
            </option>
          </select>
        </label>
        <p className="field-hint">
          {state.analysisMode === "catalogue_batched" ? "Das vollständige Angebot bleibt für mehrere Zehnerpakete in derselben Lieferanten-Session. Nach höchstens 100 Anforderungen beginnt eine neue Session. Bereits gespeicherte Bewertungen bleiben erhalten. Unterschiedliche Lieferanten können parallel bearbeitet werden." : <>Die bisherigen Verfahren erschließen zunächst alle Unterlagen. Die gezielte
          Prüfung erweitert die Suche bei unklaren oder abweichenden Befunden und prüft nach positiven Befunden alle übrigen Originaltexte auf Gegenbelege. Mussanforderungen werden vollständig gegengeprüft.
          Die vollständige Gegenprüfung bearbeitet für jede Anforderung
          sämtliche Angebotsabschnitte. Fachliche Vollständigkeit bleibt zu
          prüfen.</>}
        </p>
        <label className="consent-field">
          <input
            type="checkbox"
            checked={consent}
            onChange={(e) => setConsent(e.target.checked)}
          />
          <span>
            Die Nutzung dieser Dokumente mit dem konfigurierten
            GitHub-Copilot-Zugang ist freigegeben.
          </span>
        </label>
        {project.matrix && defaults && <WeightingEditor criteria={project.matrix.criteria}
          defaults={defaults} value={weights} onChange={setWeights} disabled={!!state.busy} />}
        {state.error && <div className="error-banner" role="alert">{state.error}</div>}
        <div className="modal-actions">
          <button
            className="button secondary"
            onClick={() => state.setConfirmLive(false)}
          >
            Zurück
          </button>
          <button
            className="button primary"
            disabled={!consent || !!state.busy || invalidWeights.length > 0}
            onClick={() => void state.run(true, weights ?? undefined)}
          >
            <Play size={16} />
            Analyse starten
          </button>
        </div>
      </div>
    </Modal>
  );
}
