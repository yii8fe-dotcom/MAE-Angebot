import { api, ApiError } from "./api";
import { readSession } from "./sessionState";
import type { ModelOptions, Project, View } from "./types";

export type WorkspaceSession = {
  projectId: string;
  view: View;
  mode: "demo" | "copilot";
  model: string;
  readerModel: string;
  modelOptions: ModelOptions;
  readerOptions: ModelOptions;
  analysisMode: "targeted" | "exhaustive" | "catalogue_batched";
  mappingModel?: string;
  mappingOptions?: ModelOptions;
  textConcurrency?: number;
};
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
    && ["targeted", "exhaustive", "catalogue_batched"].includes(value.analysisMode) ? value : null;
}
export async function loadWorkspaceProject(saved: WorkspaceSession | null): Promise<Project> {
  if (saved?.projectId) {
    try { return await api<Project>(`/api/projects/${encodeURIComponent(saved.projectId)}?summary=true`); }
    catch (error) { if (!(error instanceof ApiError) || error.status !== 404) throw error; }
  }
  return api<Project>("/api/projects/latest?summary=true");
}
