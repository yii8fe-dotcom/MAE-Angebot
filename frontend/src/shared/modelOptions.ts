import type { Connection, CopilotModel, ModelOptions, Project } from "../api/types";
import type { AnalysisDefaults } from "./workspaceSession";

export function usesDocumentImages(project: Project) {
  return project.documents.some(doc => doc.active !== false && (
    doc.reader === "copilot_vision" || doc.images?.some(image => image.status !== "unsupported")
  ));
}

export function startModelProblem(connection: Connection, options: AnalysisDefaults, project: Project): string {
  if (!connection.connected) return "Bitte den Copilot-Zugang verbinden.";
  if (!options.model) return "Bitte ein Bewertungsmodell wählen.";
  function problem(id: string, values: ModelOptions, label: string) {
    const model = connection.models.find(m => m.id === id);
    if (!model) return `${label} „${id}“ ist nicht mehr verfügbar. Bitte die Auswahl ändern.`;
    const supported = compatibleModelOptions(values, model);
    return supported.reasoning_effort !== values.reasoning_effort || supported.context_tier !== values.context_tier
      ? `Bitte Denkaufwand und Kontext für ${label} „${id}“ aktualisieren.` : "";
  }
  const evaluation = problem(options.model, options.modelOptions, "Bewertungsmodell");
  if (evaluation) return evaluation;
  const reader = options.readerModel || options.model;
  const readerOptions = options.readerModel ? options.readerOptions : options.modelOptions;
  const sameReaderOptions = readerOptions.reasoning_effort === (project.run.reader_reasoning_effort ?? null)
    && readerOptions.context_tier === (project.run.reader_context_tier ?? "default");
  const needsReader = project.documents.some(doc => doc.active !== false && (
    (doc.reader === "copilot_vision" && (!doc.read_complete || doc.reader_model !== reader || !sameReaderOptions))
    || doc.images?.some(image => image.status !== "unsupported")
  ));
  if (needsReader) {
    if (!connection.models.find(m => m.id === reader)?.vision)
      return "Bitte ein Lesemodell mit Bildverständnis für die Dokumentbilder wählen.";
    if (options.readerModel) {
      const issue = problem(reader, options.readerOptions, "Lesemodell");
      if (issue) return issue;
    }
  }
  return (options.mappingModel && problem(options.mappingModel, options.mappingOptions, "Zuordnungsmodell"))
    || (options.scoringModel && problem(options.scoringModel, options.scoringOptions, "Punktemodell"));
}

export const defaultModelOptions = (): ModelOptions => ({
  reasoning_effort: null,
  context_tier: "default",
});

export function compatibleModelOptions(
  options: ModelOptions,
  model: CopilotModel | undefined,
): ModelOptions {
  return {
    reasoning_effort: model?.supported_reasoning_efforts?.includes(options.reasoning_effort ?? "")
      ? options.reasoning_effort : null,
    context_tier: model?.context_tiers?.some(tier => tier.id === options.context_tier)
      ? options.context_tier : "default",
  };
}

export function effortLabel(effort: string | null | undefined): string {
  const labels: Record<string, string> = {
    none: "Aus (none)", minimal: "Minimal", low: "Niedrig (low)",
    medium: "Mittel (medium)", high: "Hoch (high)", xhigh: "Sehr hoch (xhigh)",
    max: "Maximum (max)",
  };
  return effort ? labels[effort] ?? effort : "Modellstandard";
}

export function contextLabel(model: CopilotModel | undefined, tier: ModelOptions["context_tier"]): string {
  const limits = model?.context_tiers?.find(item => item.id === tier);
  if (tier === "default" && limits?.max_prompt_tokens)
    return `Standard · ${Math.round(limits.max_prompt_tokens / 1000)}K Eingabe`;
  const size = limits?.context_tokens;
  return `${tier === "long_context" ? "Erweitert" : "Standard"} · ${size
    ? size >= 1000000 ? `≈ ${(size / 1000000).toLocaleString("de-DE", { maximumFractionDigits: 0 })}M Kontext` : `${Math.round(size / 1000)}K Kontext`
    : "Größe nicht gemeldet"}`;
}
