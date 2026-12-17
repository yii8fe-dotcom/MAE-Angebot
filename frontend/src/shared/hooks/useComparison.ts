import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { api, ApiError } from "../../api/api";
import { compatibleModelOptions, startModelProblem } from "../modelOptions";
import type { Connection, HistoryItem, ModelOptions, Project, View } from "../../api/types";
import type { WeightScenario } from "../../api/matrixTypes";
import { withValidMandatoryReviews } from "../../features/matrix/matrixLogic";
import { withReadingOrder } from "../requirementOrder";
import { writeSession } from "../sessionState";
import { loadWorkspaceProject, restoreWorkspace, runDefaults, workspaceDefaults, type AnalysisDefaults } from "../workspaceSession";

export type ConsentScope = "once" | "remember" | "profile";

export function startBody(mode: "demo" | "copilot", options: AnalysisDefaults, consentScope?: ConsentScope) {
  const { readerModel, mappingModel, scoringModel, modelOptions } = options;
  const reader = readerModel ? options.readerOptions : modelOptions;
  return JSON.stringify({
    mode, model: options.model, reader_model: readerModel || undefined, ...modelOptions,
    reader_reasoning_effort: reader.reasoning_effort, reader_context_tier: reader.context_tier,
    analysis_mode: options.analysisMode, mapping_model: mappingModel || null,
    mapping_reasoning_effort: mappingModel ? options.mappingOptions.reasoning_effort : null,
    mapping_context_tier: mappingModel ? options.mappingOptions.context_tier : "default",
    scoring_model: scoringModel || null,
    scoring_reasoning_effort: scoringModel ? options.scoringOptions.reasoning_effort : null,
    scoring_context_tier: scoringModel ? options.scoringOptions.context_tier : "default",
    text_concurrency: options.textConcurrency, consent: mode === "copilot" && !!consentScope,
    consent_scope: consentScope ?? "once",
  });
}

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
  const profileDefaults = useRef<AnalysisDefaults | null>(null);
  const savingDefaults = useRef<Promise<void>>(Promise.resolve());
  const starting = useRef(false);
  const [options, setOptions] = useState(() => runDefaults());
  const [profileConsent, setProfileConsent] = useState(false);
  const { model, readerModel, mappingModel, scoringModel, modelOptions, readerOptions, mappingOptions, scoringOptions, analysisMode, textConcurrency } = options;
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const [confirmLive, setConfirmLive] = useState(false);
  const [pollError, setPollError] = useState("");
  const connectionRef = useRef(connection);
  connectionRef.current = connection;

  const refreshHistory = () =>
    api<HistoryItem[]>("/api/projects").then(setHistory);
  /** A late response never replaces another selected comparison or a newer saved state. */
  function applyProject(received: Project, onlyNewer = false) {
    const next = withReadingOrder(received);
    setProject((current) =>
      current && (current.id !== next.id || (next.revision ?? 1) < (current.revision ?? 1))
        ? current
        : current && onlyNewer && next.run.updated_at < current.run.updated_at
          ? current
          : next,
    );
  }
  /** Mutation routes return the raw project; the summary adds progress-only fields. */
  function refreshSummary(id: string): Promise<boolean> {
    return api<Project>("/api/projects/" + id + "?summary=true")
      .then((next) => { applyProject(next, true); return true; })
      .catch(() => false);
  }
  function updateProject(next: Project) {
    applyProject(next);
    void refreshSummary(next.id);
  }
  function selectProject(received: Project) {
    const next = withReadingOrder(received);
    setProject(next);
    setMode(next.run.mode ?? (next.is_demo ? "demo" : "copilot"));
    setOptions(next.run.mode === "copilot" ? runDefaults(next.run) : profileDefaults.current ?? runDefaults());
    setConfirmLive(false);
    setView("matrix");
    setError("");
    setPollError("");
  }
  useEffect(() => {
    let mounted = true;
    Promise.all([
      loadWorkspaceProject(savedWorkspace),
      api<HistoryItem[]>("/api/projects"),
      api<Connection & { start_defaults?: AnalysisDefaults; profile_consent?: boolean }>("/api/copilot/status"),
    ])
      .then(([p, h, c]) => {
        if (mounted) {
          profileDefaults.current = c.start_defaults ?? null;
          if (!profileDefaults.current) {
            if (savedWorkspace?.projectId === p.id && savedWorkspace.model) {
              saveDefaults(workspaceDefaults(savedWorkspace));
            } else if (p.run.mode === "copilot" && p.run.model) {
              saveDefaults(runDefaults(p.run));
            }
          }
          setProfileConsent(c.profile_consent === true);
          selectProject(p);
          if (savedWorkspace?.projectId === p.id) {
            setView(savedWorkspace.view);
            setMode(savedWorkspace.mode);
            setOptions(workspaceDefaults(savedWorkspace));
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
  useEffect(() => {
    // The token is saved in the desktop settings window, outside this page.
    // Re-read the status when the page comes back into view.
    const onVisible = () => { if (document.visibilityState === "visible") void refreshStatus().catch(() => {}); };
    window.addEventListener("focus", onVisible);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.removeEventListener("focus", onVisible);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, []);
  useLayoutEffect(() => {
    if (!project) return;
    writeSession("workspace", {
      projectId: project.id, view, mode, model, readerModel, modelOptions,
      readerOptions, analysisMode, mappingModel, mappingOptions, scoringModel, scoringOptions, textConcurrency,
    });
  }, [project?.id, view, mode, model, readerModel, modelOptions, readerOptions, analysisMode, mappingModel, mappingOptions, scoringModel, scoringOptions, textConcurrency]);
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
  /** A changed or newly saved token discards the old result; an unchanged one keeps it. */
  async function refreshStatus() {
    const status = await api<Connection>("/api/copilot/status");
    setProfileConsent(status.profile_consent === true);
    const current = connectionRef.current;
    const changed = current.configured !== status.configured || current.credential !== status.credential;
    if (changed) setConnection(status);
    return changed ? status : current;
  }
  function openStart(startMode = mode) {
    setError("");
    setConfirmLive(true);
    if (startMode !== "copilot") return;
    void refreshStatus()
      .then(current => { if (current.configured && !current.connected) void checkConnection(); })
      .catch(() => {});
  }
  function importedProject(next: Project) {
    selectProject(next);
    openStart(next.run.mode ?? (next.is_demo ? "demo" : "copilot"));
  }
  const modelProblem = project ? startModelProblem(connection, options, project) : "";
  async function run(consentScope?: ConsentScope, weights?: WeightScenario) {
    // A ref, not the busy state: a handler from an earlier render would still see "busy".
    if (!project || starting.current || project.run.status === "running") return;
    if (mode === "copilot") {
      if (!consentScope) {
        openStart();
        return;
      }
      if (!connection.connected || modelProblem || (consentScope === "profile" && !profileConsent)) return;
    }
    starting.current = true;
    try {
      await startRun(project, consentScope, weights);
    } finally {
      starting.current = false;
    }
  }
  async function startRun(project: Project, consentScope?: ConsentScope, weights?: WeightScenario) {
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
      try {
        const started = await api<Project>(`/api/projects/${project.id}/start`, {
          method: "POST",
          body: startBody(mode, options, consentScope),
        });
        if (mode === "copilot" && consentScope === "remember") setProfileConsent(true);
        updateProject(started);
        setConfirmLive(false);
      } catch (error) {
        if (error instanceof ApiError && error.status === 412) setProfileConsent(false);
        throw error;
      }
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
      setConnection(next);
      if (typeof next.profile_consent === "boolean") setProfileConsent(next.profile_consent);
    });

  function saveDefaults(next: AnalysisDefaults) {
    profileDefaults.current = next;
    // Keep quick edits in input order, even if a previous write failed.
    savingDefaults.current = savingDefaults.current.then(async () => {
      await api("/api/copilot/start-defaults", { method: "PUT", body: JSON.stringify(next), keepalive: true });
    }).catch(e => setError("Startvoreinstellung konnte nicht gespeichert werden. " + e.message));
  }
  function changeOptions(patch: Partial<AnalysisDefaults>) {
    const next = { ...options, ...patch };
    setOptions(next);
    saveDefaults(next);
  }
  const optionsFor = (id: string, current: ModelOptions) =>
    compatibleModelOptions(current, connection.models.find(m => m.id === id));
  const revokeConsent = () => action("consent", async () => {
    await api("/api/copilot/start-consent", { method: "DELETE" });
    setProfileConsent(false);
  });
  return {
    project,
    history,
    view,
    setView,
    connection,
    mode,
    setMode,
    ...options,
    setModel: (id: string) => changeOptions({ model: id, modelOptions: optionsFor(id, modelOptions) }),
    setReaderModel: (id: string) => changeOptions({ readerModel: id, readerOptions: optionsFor(id, readerOptions) }),
    setMappingModel: (id: string) => changeOptions({ mappingModel: id, mappingOptions: optionsFor(id, mappingOptions) }),
    setScoringModel: (id: string) => changeOptions({ scoringModel: id, scoringOptions: optionsFor(id, scoringOptions) }),
    setModelOptions: (value: ModelOptions) => changeOptions({ modelOptions: value }),
    setReaderOptions: (value: ModelOptions) => changeOptions({ readerOptions: value }),
    setMappingOptions: (value: ModelOptions) => changeOptions({ mappingOptions: value }),
    setScoringOptions: (value: ModelOptions) => changeOptions({ scoringOptions: value }),
    setTextConcurrency: (value: number) => changeOptions({ textConcurrency: value }),
    setAnalysisMode: (value: AnalysisDefaults["analysisMode"]) => changeOptions({ analysisMode: value }),
    modelProblem,
    profileConsent,
    revokeConsent,
    importedProject,
    openStart: () => openStart(),
    error,
    setError,
    busy,
    pollError,
    confirmLive,
    setConfirmLive,
    selectProject,
    updateProject,
    /** Re-read the saved comparison, e.g. after the chat changed it. */
    reloadProject: () => (project ? refreshSummary(project.id) : Promise.resolve(false)),
    refreshHistory,
    loadDemo,
    loadProject,
    run,
    control,
    checkConnection,
  };
}
export type ComparisonController = ReturnType<typeof useComparison>;
