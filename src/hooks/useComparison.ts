import { useEffect, useLayoutEffect, useState } from "react";
import { api } from "../api";
import { compatibleModelOptions, defaultModelOptions } from "../modelOptions";
import type { Connection, HistoryItem, Project, View } from "../types";
import type { WeightScenario } from "../matrixTypes";
import { withValidMandatoryReviews } from "../matrixLogic";
import { writeSession } from "../sessionState";
import { loadWorkspaceProject, restoreWorkspace } from "../workspaceSession";

export function useComparison() {
  const [savedWorkspace] = useState(restoreWorkspace);
  const [project, setProject] = useState<Project | null>(null);
  const [history, setHistory] = useState<HistoryItem[]>([]);
  const [view, setView] = useState<View>("matrix");
  const [connection, setConnection] = useState<Connection>({
    configured: false,
    connected: false,
    models: [],
    message: "Verbindung noch nicht geprüft.",
  });
  const [mode, setMode] = useState<"demo" | "copilot">("demo");
  const [model, setModel] = useState("");
  const [readerModel, setReaderModel] = useState("");
  const [mappingModel, setMappingModel] = useState("");
  const [mappingOptions, setMappingOptions] = useState(defaultModelOptions);
  const [textConcurrency, setTextConcurrency] = useState(1);
  const [modelOptions, setModelOptions] = useState(defaultModelOptions);
  const [readerOptions, setReaderOptions] = useState(defaultModelOptions);
  const [analysisMode, setAnalysisMode] = useState<"targeted" | "exhaustive" | "catalogue_batched">(
    "catalogue_batched",
  );
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const [confirmLive, setConfirmLive] = useState(false);
  const [pollError, setPollError] = useState("");

  const refreshHistory = () =>
    api<HistoryItem[]>("/api/projects").then(setHistory);
  /** A late response never replaces another selected comparison or a newer saved state. */
  function applyProject(next: Project, onlyNewer = false) {
    setProject((current) =>
      current && current.id !== next.id
        ? current
        : current && onlyNewer && next.run.updated_at < current.run.updated_at
          ? current
          : next,
    );
  }
  /** Mutation routes return the raw project; the summary adds progress-only fields. */
  function refreshSummary(id: string) {
    void api<Project>("/api/projects/" + id + "?summary=true")
      .then((next) => applyProject(next, true))
      .catch(() => {});
  }
  function updateProject(next: Project) {
    applyProject(next);
    refreshSummary(next.id);
  }
  function selectProject(next: Project) {
    setProject(next);
    setMode(next.run.mode ?? (next.is_demo ? "demo" : "copilot"));
    setModel(next.run.mode === "copilot" ? (next.run.model ?? "") : "");
    setReaderModel(next.run.reader_uses_evaluation_settings ? "" : next.run.reader_model ?? "");
    setMappingModel(next.run.mapping_model ?? "");
    setMappingOptions({ reasoning_effort: next.run.mapping_reasoning_effort ?? null, context_tier: next.run.mapping_context_tier ?? "default" });
    setTextConcurrency(next.run.text_concurrency ?? 1);
    setModelOptions({ reasoning_effort: next.run.reasoning_effort ?? null, context_tier: next.run.context_tier ?? "default" });
    setReaderOptions({ reasoning_effort: next.run.reader_reasoning_effort ?? null, context_tier: next.run.reader_context_tier ?? "default" });
    setAnalysisMode(next.run.mode ? (next.run.analysis_mode ?? "targeted") : "catalogue_batched");
    setView("matrix");
    setError("");
    setPollError("");
  }
  useEffect(() => {
    let mounted = true;
    Promise.all([
      loadWorkspaceProject(savedWorkspace),
      api<HistoryItem[]>("/api/projects"),
      api<Connection>("/api/copilot/status"),
    ])
      .then(([p, h, c]) => {
        if (mounted) {
          selectProject(p);
          if (savedWorkspace?.projectId === p.id) {
            setView(savedWorkspace.view);
            setMode(savedWorkspace.mode);
            setModel(savedWorkspace.model);
            setReaderModel(savedWorkspace.readerModel);
            setModelOptions(savedWorkspace.modelOptions);
            setReaderOptions(savedWorkspace.readerOptions);
            setAnalysisMode(savedWorkspace.analysisMode);
            setMappingModel(savedWorkspace.mappingModel ?? "");
            setMappingOptions(savedWorkspace.mappingOptions ?? defaultModelOptions());
            setTextConcurrency(savedWorkspace.textConcurrency ?? 1);
          }
          setHistory(h);
          setConnection(c);
        }
      })
      .catch((e) => {
        if (mounted) setError(e.message);
      });
    return () => {
      mounted = false;
    };
  }, []);
  useLayoutEffect(() => {
    if (!project) return;
    writeSession("workspace", {
      projectId: project.id, view, mode, model, readerModel, modelOptions,
      readerOptions, analysisMode, mappingModel, mappingOptions, textConcurrency,
    });
  }, [project?.id, view, mode, model, readerModel, modelOptions, readerOptions, analysisMode, mappingModel, mappingOptions, textConcurrency]);
  useEffect(() => {
    if (!project || project.run.status !== "running") return;
    const controller = new AbortController();
    let pending = false;
    let stamp = `${project.id}:${project.revision ?? 1}:${project.run.id ?? ""}:${project.run.updated_at}`;
    const timer = window.setInterval(async () => {
      if (pending) return;
      pending = true;
      try {
        const progress = await api<{ stamp: string; status: string }>(
          `/api/projects/${project.id}/progress`, { signal: controller.signal },
        );
        if (progress.stamp === stamp) {
          if (!controller.signal.aborted) setPollError("");
          return;
        }
        const next = await api<Project>(
          "/api/projects/" + project.id + "?summary=true",
          {
            signal: controller.signal,
          },
        );
        if (!controller.signal.aborted) {
          applyProject(next, true);
          stamp = `${next.id}:${next.revision ?? 1}:${next.run.id ?? ""}:${next.run.updated_at}`;
          setPollError("");
          if (next.run.status !== "running")
            void refreshHistory().catch(() => {});
        }
      } catch {
        if (!controller.signal.aborted)
          setPollError(
            "Die Verbindung zum lokalen Server ist unterbrochen. Der Fortschritt wird nach Wiederherstellung erneut geladen.",
          );
      } finally {
        pending = false;
      }
    }, 650);
    return () => {
      controller.abort();
      clearInterval(timer);
    };
  }, [project?.id, project?.run.status]);

  async function action(key: string, task: () => Promise<void>) {
    setBusy(key);
    setError("");
    try {
      await task();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Ein Fehler ist aufgetreten.");
    } finally {
      setBusy("");
    }
  }
  const loadDemo = () =>
    action("demo", async () => {
      selectProject(
        await api<Project>("/api/projects/demo", { method: "POST" }),
      );
      await refreshHistory();
    });
  const loadProject = (id: string) =>
    action("history", async () =>
      selectProject(
        await api<Project>("/api/projects/" + id + "?summary=true"),
      ),
    );
  async function run(consented = false, weights?: WeightScenario) {
    if (!project) return;
    if (mode === "copilot" && !consented) {
      if (!connection.connected || !model) {
        setView("connection");
        return;
      }
      setConfirmLive(true);
      return;
    }
    await action("start", async () => {
      if (weights && project.matrix) {
        const saved = await api<Project>(`/api/projects/${project.id}/matrix`, {
          method: "PUT",
          body: JSON.stringify({
            ...withValidMandatoryReviews(project.matrix),
            scenarios: project.matrix.scenarios.map(s => s.id === project.matrix!.active_scenario_id ? weights : s),
          }),
        });
        applyProject(saved);
      }
      updateProject(
        await api<Project>(`/api/projects/${project.id}/start`, {
          method: "POST",
          body: JSON.stringify({
            mode,
            model,
            reader_model: readerModel || undefined,
            ...modelOptions,
            reader_reasoning_effort: readerModel ? readerOptions.reasoning_effort : modelOptions.reasoning_effort,
            reader_context_tier: readerModel ? readerOptions.context_tier : modelOptions.context_tier,
            analysis_mode: analysisMode,
            mapping_model: mappingModel || null,
            mapping_reasoning_effort: mappingModel ? mappingOptions.reasoning_effort : null,
            mapping_context_tier: mappingModel ? mappingOptions.context_tier : "default",
            text_concurrency: textConcurrency,
            consent: consented,
          }),
        }),
      );
      setConfirmLive(false);
    });
  }
  const control = (command: "pause" | "cancel") =>
    action(command, async () => {
      if (project)
        updateProject(
          await api<Project>(`/api/projects/${project.id}/control`, {
            method: "POST",
            body: JSON.stringify({ action: command }),
          }),
        );
    });
  const checkConnection = () =>
    action("connection", async () => {
      const next = await api<Connection>("/api/copilot/check", {
        method: "POST",
      });
      const needsVision = project?.documents.some(
        (d) => d.reader === "copilot_vision" && !d.read_complete,
      );
      const available = next.models;
      setConnection(next);
      if (next.connected && !model && available.length) {
        setModel(available[0].id);
        setModelOptions(defaultModelOptions());
      }
      if (next.connected && needsVision && !readerModel) {
        setReaderModel(next.models.find((m) => m.vision)?.id ?? "");
        setReaderOptions(defaultModelOptions());
      }
    });
  return {
    project,
    history,
    view,
    setView,
    connection,
    mode,
    setMode,
    model,
    setModel: (id: string) => {
      setModel(id);
      setModelOptions(compatibleModelOptions(modelOptions, connection.models.find(m => m.id === id)));
    },
    readerModel,
    setReaderModel: (id: string) => {
      setReaderModel(id);
      setReaderOptions(compatibleModelOptions(readerOptions, connection.models.find(m => m.id === id)));
    },
    modelOptions,
    setModelOptions,
    readerOptions,
    setReaderOptions,
    analysisMode,
    mappingModel,
    setMappingModel: (id: string) => {
      setMappingModel(id);
      setMappingOptions(compatibleModelOptions(mappingOptions, connection.models.find(m => m.id === id)));
    },
    mappingOptions,
    setMappingOptions,
    textConcurrency,
    setTextConcurrency,
    setAnalysisMode,
    error,
    setError,
    busy,
    pollError,
    confirmLive,
    setConfirmLive,
    selectProject,
    updateProject,
    refreshHistory,
    loadDemo,
    loadProject,
    run,
    control,
    checkConnection,
  };
}
export type ComparisonController = ReturnType<typeof useComparison>;
