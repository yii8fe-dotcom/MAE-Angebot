import type { CopilotModel, ModelOptions } from "./types";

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
