import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../browserTestHarness.test";
import { startBody, useComparison, type ComparisonController } from "./hooks/useComparison";
import { DesktopControls } from "./components/DesktopControls";
import { resetDraftDatabase, useSessionFiles } from "../features/documents/useSessionFiles";
import { useSessionState, readSession, writeSession, persistenceFailed, fileWritesPending } from "./sessionState";
import { loadWorkspaceProject, restoreWorkspace, workspaceDefaults, type WorkspaceSession } from "./workspaceSession";
import type { Project } from "../api/types";

const saved: WorkspaceSession = {
  projectId: "older-project", view: "chat", mode: "copilot", model: "chosen-model",
  readerModel: "chosen-reader", modelOptions: { reasoning_effort: "low", context_tier: "long_context" },
  readerOptions: { reasoning_effort: "high", context_tier: "default" }, analysisMode: "exhaustive",
  mappingModel: "economical-model", mappingOptions: { reasoning_effort: "low", context_tier: "default" }, textConcurrency: 2,
};
const project = (id: string) => ({
  id, name: id, is_demo: true, documents: [], requirements: [], suppliers: [], results: [],
  run: { status: "paused", mode: "demo", model: null },
} as unknown as Project);
function restoredWith(changes: Partial<WorkspaceSession>) {
  writeSession("workspace", { ...saved, ...changes });
  return workspaceDefaults(restoreWorkspace()!);
}
async function until(check: () => boolean) {
  for (let step = 0; step < 100; step++) {
    if (check()) return;
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  throw new Error("UI did not reach the expected state");
}
function mount(element: React.ReactNode) {
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  flushSync(() => root.render(<StrictMode>{element}</StrictMode>));
  return () => { flushSync(() => root.unmount()); container.remove(); };
}

test("the model for the points is sent with its own options and older sessions stay valid", () => {
  const old = restoredWith({});
  assert.equal(old.scoringModel, "");
  const without = JSON.parse(startBody("copilot", old, "once"));
  assert.equal(without.scoring_model, null);
  assert.equal(without.scoring_reasoning_effort, null);
  const chosen = restoredWith({ scoringModel: "points", scoringOptions: { reasoning_effort: "high", context_tier: "long_context" } });
  const body = JSON.parse(startBody("copilot", chosen, "once"));
  assert.equal(body.scoring_model, "points");
  assert.equal(body.scoring_reasoning_effort, "high");
  assert.equal(body.scoring_context_tier, "long_context");
  assert.equal(body.model, "chosen-model");
});

test("reload restores the selected older project, view and unsaved model choices", async () => {
  writeSession("workspace", saved);
  const original = window.fetch;
  const requests: string[] = [];
  window.fetch = async input => {
    const path = String(input); requests.push(path);
    return Response.json(path.includes("status") ? { connected: false, configured: false, models: [] }
      : path === "/api/projects" ? [] : project("older-project"));
  };
  let current: ComparisonController | undefined;
  function Probe() { current = useComparison(); return <span>{current.project?.id}</span>; }
  const unmount = mount(<Probe />);
  try {
    await until(() => !!current?.project);
    assert.equal(current!.project!.id, saved.projectId);
    assert.equal(current!.view, "chat");
    assert.equal(current!.model, saved.model);
    assert.equal(current!.readerModel, saved.readerModel);
    assert.equal(current!.modelOptions.context_tier, "long_context");
    assert.equal(current!.analysisMode, "exhaustive");
    assert.equal(current!.mappingModel, "economical-model");
    assert.equal(current!.mappingOptions.reasoning_effort, "low");
    assert.equal(current!.textConcurrency, 2);
    assert.equal(current!.connection.connected, false);
    assert.ok(!requests.some(path => path.includes("latest") || path.endsWith("/start")));
    assert.ok(requests.includes("/api/copilot/start-defaults"));
    flushSync(() => current!.setView("documents"));
    assert.equal(restoreWorkspace()?.view, "documents");
  } finally { unmount(); window.fetch = original; }
});

test("progress polling skips unchanged summaries and recovers after connection loss and restart", async () => {
  const original = window.fetch;
  const originalInterval = window.setInterval;
  const originalClear = window.clearInterval;
  let tick: (() => Promise<void>) | undefined;
  let summaryCalls = 0, progressCalls = 0, offline = false;
  let latest = { ...project("running"), revision: 1,
    run: { ...project("running").run, id: "run", status: "running", updated_at: "first" } } as Project;
  writeSession("workspace", { ...saved, projectId: "running" });
  window.setInterval = ((callback: () => Promise<void>) => { tick = callback; return 456; }) as typeof window.setInterval;
  window.clearInterval = (() => {}) as typeof window.clearInterval;
  window.fetch = async input => {
    const path = String(input);
    if (path.endsWith("/progress")) {
      progressCalls++;
      if (offline) throw new TypeError("offline");
      return Response.json({ stamp: `${latest.id}:1:run:${latest.run.updated_at}`, status: latest.run.status });
    }
    if (path.includes("status")) return Response.json({ connected: false, configured: false, models: [] });
    if (path === "/api/projects") return Response.json([]);
    summaryCalls++; return Response.json(latest);
  };
  let current: ComparisonController | undefined;
  function Probe() { current = useComparison(); return <span>{current.project?.run.status}</span>; }
  const unmount = mount(<Probe />);
  try {
    await until(() => !!tick && !!current?.project);
    const initial = summaryCalls;
    await tick!(); await tick!();
    assert.equal(summaryCalls, initial);
    offline = true; await tick!();
    await until(() => !!current!.pollError);
    offline = false;
    latest = { ...latest, run: { ...latest.run, status: "paused", updated_at: "restart" } };
    await tick!();
    await until(() => current!.project!.run.status === "paused");
    assert.equal(current!.pollError, "");
    assert.equal(summaryCalls, initial + 1);
    assert.equal(progressCalls, 4);
  } finally {
    unmount(); window.fetch = original; window.setInterval = originalInterval; window.clearInterval = originalClear;
  }
});

test("missing saved project falls back, while a network failure keeps the saved selection", async () => {
  const original = window.fetch;
  try {
    const requests: string[] = [];
    window.fetch = async input => {
      requests.push(String(input));
      return String(input).includes("older-project")
        ? Response.json({ detail: "missing" }, { status: 404 }) : Response.json(project("latest"));
    };
    assert.equal((await loadWorkspaceProject(saved)).id, "latest");
    assert.equal(requests.length, 2);
    window.fetch = async () => { throw new TypeError("offline"); };
    let rejected = false;
    try { await loadWorkspaceProject(saved); } catch { rejected = true; }
    assert.ok(rejected);
  } finally { window.fetch = original; }
});

test("existing session drafts survive the rename and newer edits take precedence", () => {
  const key = "rename:existing-draft";
  sessionStorage.removeItem("mae-session-v1:" + key);
  sessionStorage.setItem("mea-session-v1:" + key, JSON.stringify("Vorhandener Entwurf"));
  assert.equal(readSession(key, ""), "Vorhandener Entwurf");
  writeSession(key, "Neuer Entwurf");
  assert.equal(readSession(key, ""), "Neuer Entwurf");
  writeSession(key, "");
  assert.equal(readSession(key, ""), "");
  sessionStorage.removeItem("mea-session-v1:" + key);
  sessionStorage.removeItem("mae-session-v1:" + key);
});

test("damaged session values cannot break initial navigation", () => {
  sessionStorage.setItem("mae-session-v1:workspace", '{"view":"invalid"}');
  assert.equal(restoreWorkspace(), null);
  sessionStorage.setItem("mae-session-v1:workspace", "{invalid-json");
  assert.equal(restoreWorkspace(), null);
  sessionStorage.setItem("mae-session-v1:test-number", '"bad"');
  assert.equal(readSession("test-number", 0), 0);
});

test("draft edits are saved synchronously and stay separate for each project", () => {
  let update: (value: string) => void = () => {};
  let visible = "";
  function Draft({ id }: { id: string }) {
    [visible, update] = useSessionState(`test-draft:${id}`, "");
    return <input value={visible} onChange={event => update(event.target.value)} />;
  }
  let unmount = mount(<Draft id="a" />);
  flushSync(() => update("Ungespeicherte Anforderung"));
  assert.equal(readSession("test-draft:a", ""), "Ungespeicherte Anforderung");
  unmount();
  unmount = mount(<Draft id="b" />);
  assert.equal(visible, ""); unmount();
  unmount = mount(<Draft id="a" />);
  assert.equal(visible, "Ungespeicherte Anforderung"); unmount();
});

test("Beenden waits for native confirmation and leaves the page open when cancelled", async () => {
  const originalFetch = window.fetch;
  const originalClose = window.close;
  let closed = 0;
  let finish: ((response: Response) => void) | undefined;
  window.close = () => { closed++; };
  window.fetch = async input => String(input).includes("/status")
    ? Response.json({ desktop: true }) : new Promise(resolve => { finish = resolve; });
  const unmount = mount(<DesktopControls />);
  const exit = () => Array.from(document.querySelectorAll("button")).find(button => button.textContent?.trim() === "Beenden")!;
  try {
    await until(() => !!exit());
    flushSync(() => exit().click());
    assert.equal(closed, 0);
    assert.ok(exit().disabled);
    finish!(Response.json({ close_window: false, pending: false }));
    await until(() => !exit().disabled);
    assert.equal(closed, 0);
    assert.ok(document.body.textContent?.includes("Beenden abgebrochen"));
    flushSync(() => exit().click());
    finish!(Response.json({ close_window: true, pending: false }));
    await until(() => closed === 1);
  } finally { unmount(); window.fetch = originalFetch; window.close = originalClose; }
});

test("files selected before the rename remain readable and can be cleared", async () => {
  const session = readSession("file-session", "") || crypto.randomUUID();
  writeSession("file-session", session);
  const file = new File(["Bestehendes Angebot äöü"], "Vorhandenes Angebot.txt", { type: "text/plain", lastModified: 5678 });
  // Simulate an installation from before the rename, independent of earlier tests.
  await resetDraftDatabase();
  await new Promise<void>((resolve, reject) => {
    const request = indexedDB.deleteDatabase("mae-upload-drafts");
    request.onsuccess = () => resolve();
    request.onblocked = () => resolve();
    request.onerror = () => reject(request.error);
  });
  await new Promise<void>((resolve, reject) => {
    const request = indexedDB.open("mea-upload-drafts", 1);
    request.onupgradeneeded = () => request.result.createObjectStore("files");
    request.onerror = () => reject(request.error);
    request.onsuccess = () => {
      const db = request.result;
      const transaction = db.transaction("files", "readwrite");
      transaction.objectStore("files").put([file], `${session}:rename:existing-upload`);
      transaction.oncomplete = () => { db.close(); resolve(); };
      transaction.onabort = () => { db.close(); reject(transaction.error); };
    };
  });
  let value!: ReturnType<typeof useSessionFiles>;
  function Files() { value = useSessionFiles("rename:existing-upload"); return <span>{value[0].length}</span>; }
  let unmount = mount(<Files />);
  try {
    await until(() => value[2]);
    assert.equal(value[0].length, 1);
    assert.equal(value[0][0].name, file.name);
    assert.equal(value[0][0].lastModified, file.lastModified);
    assert.equal(await value[0][0].text(), await file.text());
    flushSync(() => value[1]([]));
    await until(() => !fileWritesPending());
    unmount(); unmount = mount(<Files />);
    await until(() => value[2]);
    assert.equal(value[0].length, 0);
  } finally { unmount(); }
});

test("selected upload files survive remount with their exact bytes and names", async () => {
  let value!: ReturnType<typeof useSessionFiles>;
  function Files() { value = useSessionFiles("test-upload"); return <span>{value[0].length}</span>; }
  let unmount = mount(<Files />);
  try {
    await until(() => value[2]);
    const file = new File(["Vollständiger Inhalt äöü"], "Angebot Test.txt", { type: "text/plain", lastModified: 1234 });
    flushSync(() => value[1]([file]));
    await until(() => !fileWritesPending());
    unmount(); unmount = mount(<Files />);
    await until(() => value[2]);
    assert.equal(value[0].length, 1);
    assert.equal(value[0][0].name, file.name);
    assert.equal(value[0][0].lastModified, file.lastModified);
    assert.equal(await value[0][0].text(), await file.text());
    flushSync(() => value[1]([]));
    await until(() => !fileWritesPending());
    unmount(); unmount = mount(<Files />);
    await until(() => value[2]);
    assert.equal(value[0].length, 0);
    assert.equal(persistenceFailed(), false);
  } finally { unmount(); }
});

test("a real page reload restores an unsaved input and selected file with exact bytes", async () => {
  let text = "";
  let change: (value: string) => void = () => {};
  let files!: ReturnType<typeof useSessionFiles>;
  function Draft() {
    [text, change] = useSessionState("actual-reload:draft", "");
    files = useSessionFiles("actual-reload:file");
    return <input value={text} readOnly />;
  }
  const unmount = mount(<Draft />);
  await until(() => files[2]);
  if (!readSession("actual-reload:started", false)) {
    flushSync(() => change("Entwurf nach F5 unverändert"));
    flushSync(() => files[1]([new File(["Datei bleibt vollständig äöü"], "Referenz.txt", { type: "text/plain" })]));
    await until(() => !fileWritesPending());
    writeSession("actual-reload:started", true);
    location.reload();
    await new Promise<void>(() => {});
  }
  assert.equal(text, "Entwurf nach F5 unverändert");
  assert.equal(files[0][0].name, "Referenz.txt");
  assert.equal(await files[0][0].text(), "Datei bleibt vollständig äöü");
  flushSync(() => files[1]([]));
  await until(() => !fileWritesPending());
  unmount();
});
