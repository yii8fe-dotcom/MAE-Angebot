import { api, ApiError } from "../api/api";
import { readSession } from "./sessionState";
import { defaultModelOptions } from "./modelOptions";
import type { ModelOptions, Project, View } from "../api/types";

export type AnalysisDefaults = {
  model: string;
  readerModel: string;
  modelOptions: ModelOptions;
  readerOptions: ModelOptions;
  analysisMode: "targeted" | "exhaustive" | "catalogue_batched";
  mappingModel: string;
  mappingOptions: ModelOptions;
  textConcurrency: number;
};
export type WorkspaceSession = Omit<AnalysisDefaults, "mappingModel" | "mappingOptions" | "textConcurrency">
  & Partial<Pick<AnalysisDefaults, "mappingModel" | "mappingOptions" | "textConcurrency">> & {
  projectId: string;
  view: View;
  mode: "demo" | "copilot";
};
export function runDefaults(run?: Project["run"]): AnalysisDefaults {
  return {
    model: run?.mode === "copilot" ? run.model ?? "" : "",
    readerModel: run?.reader_uses_evaluation_settings ? "" : run?.reader_model ?? "",
    mappingModel: run?.mapping_model ?? "",
    modelOptions: { reasoning_effort: run?.reasoning_effort ?? null, context_tier: run?.context_tier ?? "default" },
    readerOptions: { reasoning_effort: run?.reader_reasoning_effort ?? null, context_tier: run?.reader_context_tier ?? "default" },
    mappingOptions: { reasoning_effort: run?.mapping_reasoning_effort ?? null, context_tier: run?.mapping_context_tier ?? "default" },
    analysisMode: run?.mode ? run.analysis_mode ?? "targeted" : "catalogue_batched",
    textConcurrency: run?.text_concurrency ?? 1,
  };
}
export function workspaceDefaults(saved: WorkspaceSession): AnalysisDefaults {
  const { model, readerModel, modelOptions, readerOptions, analysisMode } = saved;
  return { model, readerModel, modelOptions, readerOptions, analysisMode,
    mappingModel: saved.mappingModel ?? "", mappingOptions: saved.mappingOptions ?? defaultModelOptions(),
    textConcurrency: saved.textConcurrency ?? 1 };
}
export function restoreWorkspace(): WorkspaceSession | null {
  const value = readSession<WorkspaceSession | null>("workspace", null);
  const options = (item: ModelOptions | undefined) => item
    && (item.reasoning_effort === null || typeof item.reasoning_effort === "string")
    && ["default", "long_context"].includes(item.context_tier);
  return value && typeof value.projectId === "string"
    && ["matrix", "decision", "documents", "workflow", "connection", "chat"].includes(value.view)
    && ["demo", "copilot"].includes(value.mode)
    && typeof value.model === "string" && typeof value.readerModel === "string"
    && options(value.modelOptions) && options(value.readerOptions)
    && (value.mappingModel === undefined || typeof value.mappingModel === "string")
    && (value.mappingOptions === undefined || options(value.mappingOptions))
    && (value.textConcurrency === undefined || [1, 2, 3, 4].includes(value.textConcurrency))
    && ["targeted", "exhaustive", "catalogue_batched"].includes(value.analysisMode) ? value : null;
}
export async function loadWorkspaceProject(saved: WorkspaceSession | null): Promise<Project> {
  if (saved?.projectId) {
    try { return await api<Project>(`/api/projects/${encodeURIComponent(saved.projectId)}?summary=true`); }
    catch (error) { if (!(error instanceof ApiError) || error.status !== 404) throw error; }
  }
  return api<Project>("/api/projects/latest?summary=true");
}
