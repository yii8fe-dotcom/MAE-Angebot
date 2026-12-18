import { useEffect, useState } from "react";
import { Play, PlugZap } from "lucide-react";
import { startBody, type ComparisonController } from "../../shared/hooks/useComparison";
import { api } from "../../api/api";
import type { Project } from "../../api/types";
import { Modal } from "../../shared/components/Modal";
import { AnalysisOptionsFields } from "../../shared/components/ModelOptionsFields";
import { contextLabel, effortLabel, usesDocumentImages } from "../../shared/modelOptions";
import { useSessionState } from "../../shared/sessionState";
import type { WeightScenario } from "../../api/matrixTypes";
import { WeightingEditor } from "../matrix/WeightingEditor";
import { weightProblems } from "../matrix/matrixLogic";

type StartPreview = { settings_changed: boolean; scoring_changed?: boolean; results_kept: number; pending_pairs: number; pages_to_read: number };

export function LiveAnalysisDialog({
  state,
  project,
}: {
  state: ComparisonController;
  project: Project;
}) {
  const [editing, setEditing] = useState(!state.model);
  const [consent, setConsent] = useState<"once" | "remember">();
  const consentScope = state.profileConsent ? "profile" : consent;
  const [weights, setWeights] = useSessionState<WeightScenario | null>(
    `start:weights:${project.id}:${project.matrix?.revision ?? 0}`, null,
  );
  const defaults = project.matrix?.scenarios.find(s => s.id === project.matrix?.active_scenario_id);
  const invalidWeights = weights && project.matrix ? weightProblems(weights, project.matrix.criteria) : [];
  const demo = state.mode === "demo";
  const body = startBody(state.mode, state);
  const [preview, setPreview] = useState<StartPreview | "error" | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    setPreview(null);
    const timer = window.setTimeout(async () => {
      try {
        const next = await api<StartPreview>(`/api/projects/${project.id}/start-preview`, {
          method: "POST", body, signal: controller.signal,
        });
        if (!controller.signal.aborted) setPreview(next);
      } catch {
        if (!controller.signal.aborted) setPreview("error");
      }
    }, 200);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [project.id, project.revision, body]);
  function describeModel(id: string, options: typeof state.modelOptions) {
    const model = state.connection.models.find(m => m.id === id);
    return `${model?.name ?? id} · ${effortLabel(options.reasoning_effort)} · ${contextLabel(model, options.context_tier)}`;
  }
  const close = () => { if (state.busy !== "start") state.setConfirmLive(false); };
  return (
    <Modal
      title={demo ? "Demo-Analyse vorbereiten" : "Analyse mit GitHub Copilot starten"}
      wide={!!project.matrix}
      onClose={close}
    >
      <div className="modal-body">
        <strong>{project.name}</strong>
        <div role="status">
          {preview === "error" ? <p className="field-hint">Vorschau nicht verfügbar.</p> : preview ? <>
            <p>Bleibt erhalten: {preview.results_kept} Einzelurteile · Neu zu prüfen: {preview.pending_pairs} · PDF-Seiten zu lesen: {preview.pages_to_read}</p>
            {preview.settings_changed && <p className="criterion-warning"><strong>Geänderte Einstellungen: bisherige Einzelurteile werden neu erstellt.</strong></p>}
            {preview.scoring_changed && !preview.settings_changed && <p className="field-hint">Anderes Modell für die Punktevergabe: Punkte werden neu vergeben. Von Ihnen bestätigte oder geänderte Punkte bleiben.</p>}
          </> : <p className="field-hint">Vorschau wird geladen …</p>}
        </div>
        {!demo && <>
        {state.connection.connected ? <>
          {state.model && <section aria-label="Gewählte Analysekonfiguration">
            <p><strong>Bewertung</strong> · {describeModel(state.model, state.modelOptions)}</p>
            {usesDocumentImages(project) && <p><strong>Dokumentbilder</strong> · {state.readerModel
              ? describeModel(state.readerModel, state.readerOptions) : "Wie Bewertung"}</p>}
            <p><strong>Kriterienzuordnung</strong> · {state.mappingModel
              ? describeModel(state.mappingModel, state.mappingOptions) : "Wie Bewertung"}</p>
            <p><strong>Punktevergabe</strong> · {state.scoringModel
              ? describeModel(state.scoringModel, state.scoringOptions) : "Wie Bewertung"}</p>
            <p>{({ catalogue_batched: "Anforderungskatalog in Zehnerpaketen", targeted: "Gezielte Prüfung",
              exhaustive: "Vollständige Gegenprüfung" })[state.analysisMode]} · Parallele Textaufträge: {state.textConcurrency}</p>
          </section>}
          {state.modelProblem && <p role="status">{state.modelProblem}</p>}
          {!state.modelProblem && <button type="button" className="text-button" disabled={!!state.busy}
            onClick={() => setEditing(!editing)}>{editing ? "Auswahl schließen" : "Ändern"}</button>}
          {(editing || state.modelProblem) && <AnalysisOptionsFields state={state} project={project} />}
        </> : <>
          <p role="status">{state.busy === "connection" ? "Verbindung zu GitHub Copilot wird geprüft …" : state.connection.message}</p>
          <button className="button secondary" disabled={!!state.busy} onClick={() => void state.checkConnection()}>Verbindung prüfen</button>
          <button className="text-button" disabled={!!state.busy} onClick={() => {
            close();
            state.setView("connection");
          }}>Zugang einrichten</button>
        </>}
        <div className="information-note">
          <PlugZap size={20} />
          <p>
            Beim Start erhält GitHub Copilot die Dokumenttexte zur Prüfung.
            {project.suppliers.some(s => s.internal_notes?.trim()) && " Auch interne Lieferanteninformationen werden an GitHub Copilot übertragen."}
            {usesDocumentImages(project) && " Für die visuelle Prüfung werden auch Dokumentbilder übertragen."}
            {" "}Die Anfragen nutzen das Kontingent des konfigurierten Zugangs.
          </p>
        </div>
        {state.profileConsent ? <p className="field-hint">
          Die Freigabe für diesen Copilot-Zugang ist im lokalen Profil gespeichert.
        </p> : <fieldset disabled={!!state.busy}>
          <legend>Übertragung an GitHub Copilot freigeben</legend>
          <label className="consent-field">
            <input type="radio" name="consent" value="once" checked={consent === "once"} onChange={() => setConsent("once")} />
            Nur für diesen Start freigeben
          </label>
          <label className="consent-field">
            <input type="radio" name="consent" value="remember" checked={consent === "remember"} onChange={() => setConsent("remember")} />
            Für diesen und künftige Analysestarts mit diesem Zugang im lokalen Profil freigeben
          </label>
          <p className="field-hint">Die gespeicherte Freigabe kann unter „Copilot-Verbindung“ widerrufen werden.</p>
        </fieldset>}
        </>}
        {project.matrix && defaults && <details className="standard-preview">
          <summary>Projektgewichtung {invalidWeights.length ? "korrigieren" : "anpassen"}</summary>
          <WeightingEditor criteria={project.matrix.criteria} defaults={defaults} value={weights}
            onChange={setWeights} disabled={!!state.busy} />
        </details>}
        {state.error && <div className="error-banner" role="alert">{state.error}</div>}
        <div className="modal-actions">
          <button
            className="button secondary"
            disabled={state.busy === "start"}
            onClick={close}
          >
            Zurück
          </button>
          <button
            className="button primary"
            disabled={(!demo && (!consentScope || !state.connection.connected || !!state.modelProblem)) || !!state.busy || invalidWeights.length > 0 || project.run.status === "running"}
            onClick={() => void state.run(demo ? undefined : consentScope, weights ?? undefined)}
          >
            <Play size={16} />
            Analyse starten
          </button>
        </div>
      </div>
    </Modal>
  );
}
