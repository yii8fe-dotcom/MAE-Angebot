import type { ComparisonController } from "../hooks/useComparison";
import type { CopilotModel, ModelOptions, Project } from "../../api/types";
import { contextLabel, effortLabel, usesDocumentImages } from "../modelOptions";

export function ModelOptionsFields({ model, options, onChange, disabled, prefix }: {
  model: CopilotModel | undefined;
  options: ModelOptions;
  onChange: (options: ModelOptions) => void;
  disabled: boolean;
  prefix: string;
}) {
  const efforts = model?.supported_reasoning_efforts ?? [];
  const tiers = model?.context_tiers ?? [{ id: "default" as const, context_tokens: null }];
  const limits = tiers.find(tier => tier.id === options.context_tier);
  return (
    <>
      <div className="model-options">
        <div>
          <label className="field-label" htmlFor={`${prefix}-effort`}>Denkaufwand</label>
          <select id={`${prefix}-effort`} value={options.reasoning_effort ?? ""}
            disabled={disabled || !model || (!efforts.length && !options.reasoning_effort)}
            onChange={e => onChange({ ...options, reasoning_effort: e.target.value || null })}>
            <option value="">Modellstandard{model?.default_reasoning_effort ? ` · ${effortLabel(model.default_reasoning_effort)}` : ""}</option>
            {options.reasoning_effort && !efforts.includes(options.reasoning_effort) &&
              <option value={options.reasoning_effort}>{effortLabel(options.reasoning_effort)} · nicht verfügbar</option>}
            {efforts.map(effort => <option key={effort} value={effort}>{effortLabel(effort)}</option>)}
          </select>
          <p className="field-hint">{efforts.length
            ? "Höhere Stufen können länger dauern."
            : "Für dieses Modell ist der Denkaufwand vorgegeben."}</p>
        </div>
        <div>
          <label className="field-label" htmlFor={`${prefix}-context`}>Kontextfenster</label>
          <select id={`${prefix}-context`} value={options.context_tier}
            disabled={disabled || !model || (tiers.length < 2 && options.context_tier === "default")}
            onChange={e => onChange({ ...options, context_tier: e.target.value as ModelOptions["context_tier"] })}>
            {tiers.map(tier => <option key={tier.id} value={tier.id}>{contextLabel(model, tier.id)}</option>)}
            {!tiers.some(tier => tier.id === options.context_tier) &&
              <option value={options.context_tier}>Gespeicherte Kontextstufe · nicht verfügbar</option>}
          </select>
          {tiers.length < 2 && <p className="field-hint">Erweiterter Kontext nicht verfügbar.</p>}
          {limits?.context_tokens && <p className="field-hint">Gesamtkontext: {limits.context_tokens.toLocaleString("de-DE")} Tokens
            {limits.max_prompt_tokens ? ` · davon maximal ${limits.max_prompt_tokens.toLocaleString("de-DE")} für Eingaben` : ""}.</p>}
        </div>
      </div>
      {model?.notices?.map((notice, index) => <p key={index} className="field-hint">{notice}</p>)}
    </>
  );
}

/** One step of the analysis that can use another model than the evaluation. */
function OwnModelFields({ label, prefix, models, model, setModel, options, setOptions, disabled, hint }: {
  label: string; prefix: string; models: CopilotModel[]; model: string; setModel: (id: string) => void;
  options: ModelOptions; setOptions: (value: ModelOptions) => void; disabled: boolean; hint: string;
}) {
  return <>
    <label className="compact-field">
      <span>{label}</span>
      <select disabled={disabled} value={model} onChange={e => setModel(e.target.value)}>
        <option value="">Wie Bewertungsmodell</option>
        {model && !models.some(m => m.id === model) && <option value={model}>{model} · derzeit nicht verfügbar</option>}
        {models.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}
      </select>
    </label>
    {model && <ModelOptionsFields model={models.find(m => m.id === model)}
      options={options} onChange={setOptions} disabled={disabled} prefix={prefix} />}
    <p className="field-hint">{hint}</p>
  </>;
}

export function AnalysisOptionsFields({ state, project }: { state: ComparisonController; project: Project }) {
  const { connection, model, setModel, readerModel, setReaderModel } = state;
  const disabled = !!state.busy || project.run.status === "running";
  return <fieldset disabled={disabled}>
    <legend>Startvoreinstellung für neue Vergleiche</legend>
    <label className="field-label model-label" htmlFor="model">
      Bewertungs- und Chatmodell
    </label>
    <select
      id="model"
      value={model}
      disabled={disabled}
      onChange={(e) => setModel(e.target.value)}
    >
      <option value="">Modell wählen</option>
      {model && !connection.models.some(m => m.id === model) && <option value={model}>{model} · derzeit nicht verfügbar</option>}
      {connection.models.map((m) => (
        <option key={m.id} value={m.id}>
          {m.name}
          {m.id === "auto" ? " · Automatische Modellwahl" : m.vision ? " · Bildverständnis" : m.vision === false ? " · Text" : ""}
        </option>
      ))}
    </select>
    <ModelOptionsFields prefix="evaluation" model={connection.models.find(m => m.id === model)}
      options={state.modelOptions} onChange={state.setModelOptions} disabled={disabled} />
    <p className="field-hint">Das Bewertungsmodell gilt auch für neue Chatfragen.</p>
    {(usesDocumentImages(project) || readerModel) && (
      <>
        <label
          className="field-label model-label"
          htmlFor="reader-model"
        >
          Lesemodell für Dokumentbilder
        </label>
        <select
          id="reader-model"
          value={readerModel}
          disabled={disabled}
          onChange={(e) => setReaderModel(e.target.value)}
        >
          <option value="">
            Bewertungsmodell verwenden (Bildverständnis erforderlich)
          </option>
          {readerModel && !connection.models.some(m => m.id === readerModel && m.vision) && <option value={readerModel}>{readerModel} · derzeit nicht verfügbar</option>}
          {connection.models
            .filter((m) => m.vision)
            .map((m) => (
              <option key={m.id} value={m.id}>
                {m.name}
              </option>
            ))}
        </select>
        {readerModel ? <ModelOptionsFields prefix="reader" model={connection.models.find(m => m.id === readerModel)}
          options={state.readerOptions} onChange={state.setReaderOptions} disabled={disabled} />
          : <p className="field-hint">Dokumentbilder verwenden Modell, Denkaufwand und Kontext der Bewertung.</p>}
      </>
    )}
    <p className="field-hint">
      Änderungen an Modell, Denkaufwand oder Kontext erzeugen beim nächsten Start eine neue Prüfversion.
      Betroffene Seiten und Bewertungen werden erneut geprüft.
    </p>
    <p className="field-hint">Das Kontextfenster gilt je Anfrage. Längere Dokumente werden abschnittsweise verarbeitet.</p>
    <OwnModelFields label="Modell für die Kriterienzuordnung" prefix="mapping" models={connection.models} disabled={disabled}
      model={state.mappingModel} setModel={state.setMappingModel} options={state.mappingOptions} setOptions={state.setMappingOptions}
      hint="Das Zuordnungsmodell gilt nur für die Kriterienzuordnung." />
    <OwnModelFields label="Modell für die Punktevergabe" prefix="scoring" models={connection.models} disabled={disabled}
      model={state.scoringModel} setModel={state.setScoringModel} options={state.scoringOptions} setOptions={state.setScoringOptions}
      hint="Es vergibt nur die Punkte der Entscheidungsmatrix. Wird nur dieses Modell geändert, bleiben die Einzelurteile erhalten." />
    <label className="compact-field">
      <span>Parallele Textaufträge</span>
      <select disabled={disabled} value={state.textConcurrency} onChange={e => state.setTextConcurrency(Number(e.target.value))}>
        <option value={1}>1 (Standard)</option>
        <option value={2}>2</option>
        <option value={3}>3</option>
        <option value={4}>4</option>
      </select>
    </label>
    <p className="field-hint">Parallele Textaufträge können Copilot-Limits früher erreichen. PDF-Seiten werden einzeln gelesen.</p>
    <label className="compact-field">
      <span>Prüfumfang</span>
      <select
        disabled={disabled}
        value={state.analysisMode}
        onChange={(e) =>
          state.setAnalysisMode(e.target.value as "targeted" | "exhaustive" | "catalogue_batched")
        }
      >
        <option value="catalogue_batched">Katalogprüfung in Zehnerpaketen</option>
        <option value="targeted">
          Gezielte Prüfung
        </option>
        <option value="exhaustive">
          Vollständige Gegenprüfung
        </option>
      </select>
    </label>
    <p className="field-hint">
      {{
        catalogue_batched: "Je Lieferant bleibt das vollständige Angebot für bis zu 100 Anforderungen in derselben Sitzung.",
        targeted: "Unklare oder abweichende Befunde erweitern die Suche. Bei positiven Befunden werden die übrigen Originaltexte auf Gegenbelege geprüft. Mussanforderungen werden vollständig gegengeprüft.",
        exhaustive: "Jede Anforderung wird gegen alle Angebotsabschnitte geprüft. Auch dabei können Aussagen unerkannt bleiben.",
      }[state.analysisMode]}
    </p>
  </fieldset>;
}
