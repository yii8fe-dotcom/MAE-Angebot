import type { CopilotModel, ModelOptions } from "../types";
import { contextLabel, effortLabel } from "../modelOptions";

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
          <label className="field-label" htmlFor={`${prefix}-effort`}>Denkaufwand (Effort)</label>
          <select id={`${prefix}-effort`} value={options.reasoning_effort ?? ""}
            disabled={disabled || !model || !efforts.length}
            onChange={e => onChange({ ...options, reasoning_effort: e.target.value || null })}>
            <option value="">Modellstandard{model?.default_reasoning_effort ? ` · ${effortLabel(model.default_reasoning_effort)}` : ""}</option>
            {options.reasoning_effort && !efforts.includes(options.reasoning_effort) &&
              <option value={options.reasoning_effort}>{effortLabel(options.reasoning_effort)} · nicht verfügbar</option>}
            {efforts.map(effort => <option key={effort} value={effort}>{effortLabel(effort)}</option>)}
          </select>
          <p className="field-hint">{efforts.length
            ? "Legt den Denkaufwand des Modells fest. Höhere Stufen können länger dauern."
            : "Copilot meldet für diese Auswahl keine einstellbaren Effort-Stufen."}</p>
        </div>
        <div>
          <label className="field-label" htmlFor={`${prefix}-context`}>Kontextfenster</label>
          <select id={`${prefix}-context`} value={options.context_tier}
            disabled={disabled || !model || tiers.length < 2}
            onChange={e => onChange({ ...options, context_tier: e.target.value as ModelOptions["context_tier"] })}>
            {tiers.map(tier => <option key={tier.id} value={tier.id}>{contextLabel(model, tier.id)}</option>)}
            {!tiers.some(tier => tier.id === options.context_tier) &&
              <option value={options.context_tier}>Gespeicherte Kontextstufe · nicht verfügbar</option>}
          </select>
          <p className="field-hint">{tiers.length > 1
            ? "Wähle das normale oder erweiterte Kontextfenster des Modells."
            : "Ein erweitertes Kontextfenster ist für diese Auswahl nicht gemeldet."}</p>
          {limits?.context_tokens && <p className="field-hint">Gesamtkontext: {limits.context_tokens.toLocaleString("de-DE")} Tokens
            {limits.max_prompt_tokens ? ` · davon maximal ${limits.max_prompt_tokens.toLocaleString("de-DE")} für Eingaben` : ""}.</p>}
        </div>
      </div>
      {model?.notices?.map((notice, index) => <p key={index} className="field-hint">{notice}</p>)}
    </>
  );
}
