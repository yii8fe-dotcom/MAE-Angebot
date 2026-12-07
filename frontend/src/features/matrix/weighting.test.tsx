import { useState } from "react";
import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../../browserTestHarness.test";
import { WeightingEditor } from "./WeightingEditor";
import { LiveAnalysisDialog } from "../workflow/LiveAnalysisDialog";
import { useComparison, type ComparisonController } from "../../shared/hooks/useComparison";
import { weightProblems } from "./matrixLogic";
import { runDefaults } from "../../shared/workspaceSession";
import type { Criterion, MatrixConfiguration, WeightScenario } from "../../api/matrixTypes";
import type { Project } from "../../api/types";

const criteria: Criterion[] = ["quality", "performance", "service", "supplier"].map((id, i) => ({
  id, group_id: id, profile_id: "p", position: `${i + 1}.1`, title: `Kriterium ${i + 1}`,
  explanation: "", example: "", source: [], active: true, must: false, rubric: "", requirement_ids: [],
}));
const defaults: WeightScenario = {
  id: "w", name: "Vorlage", mode: "pairwise",
  main: { quality: .375, performance: 7 / 24, service: .125, supplier: 5 / 24 },
  sub: Object.fromEntries(criteria.map(c => [c.id, 1])),
  rules: { supplier_min: .2, fixed_main: {} }, pairwise_main: {}, pairwise_sub: {},
};
const matrix: MatrixConfiguration = {
  template: { profiles: [{ id: "p", name: "Allgemein", criteria }] }, profile_id: "p", criteria,
  scenarios: [defaults], active_scenario_id: "w", scores: [], mandatory: [], mandatory_reviews: [],
  max_malus: .05, revision: 1, history: [],
};
function fixture(): Project {
  return {
    id: `weights-${crypto.randomUUID()}`, name: "Gewichtungstest", is_demo: false, matrix,
    documents: [], suppliers: [], requirements: [], results: [],
    run: { status: "idle", mode: "copilot", model: "test-model" },
  } as unknown as Project;
}
function mount(element: React.ReactNode) {
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container);
  flushSync(() => root.render(element));
  return { container, close: () => { flushSync(() => root.unmount()); container.remove(); } };
}
function checkbox(container: HTMLElement, text: string): HTMLInputElement {
  return [...container.querySelectorAll("label")].find(l => l.textContent?.includes(text))!.querySelector("input")!;
}
function changeNumber(input: HTMLInputElement, value: string) {
  flushSync(() => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  });
}
async function until(check: () => boolean) {
  for (let i = 0; i < 100; i++) {
    if (check()) return;
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  throw new Error("Gewichtungszustand wurde nicht erreicht");
}

test("weight editor preserves exact defaults, validates edits and resets explicitly", () => {
  let current: WeightScenario | null = null;
  function Probe() {
    const [value, setValue] = useState<WeightScenario | null>(null);
    current = value;
    return <WeightingEditor criteria={criteria} defaults={defaults} value={value} onChange={setValue} />;
  }
  const before = JSON.stringify(defaults);
  const { container, close } = mount(<Probe />);
  try {
    assert.equal(current, null);
    assert.equal(container.querySelectorAll('input[type="number"]').length, 0);
    flushSync(() => checkbox(container, "Gewichtung anpassen").click());
    assert.equal(JSON.stringify(current), before);
    changeNumber(container.querySelector('input[type="number"]')!, "40");
    assert.equal(current!.main.quality, .4);
    assert.ok(weightProblems(current!, criteria).length);
    assert.ok(container.querySelector('[role="alert"]')?.textContent?.includes("100 %"));
    assert.equal(JSON.stringify(defaults), before);
    flushSync(() => [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === "Vorgabewerte wiederherstellen")!.click());
    assert.equal(current, null);
    assert.ok(!checkbox(container, "Gewichtung anpassen").checked);
  } finally { close(); }
});

test("Prüfstation displays rounded default weights without changing saved precision", () => {
  const pruefstationCriteria: Criterion[] = [{
    ...criteria[0],
    id: "cgp-13-pruefstation:1.1",
    profile_id: "cgp-13-pruefstation",
    position: "1.1",
    title: "Qualität des Stations- und Prozesskonzepts",
  }];
  const pruefstationDefaults: WeightScenario = {
    ...structuredClone(defaults),
    main: { quality: .3428571429, performance: .2666666667, service: .1904761904, supplier: .2 },
    sub: { [pruefstationCriteria[0].id]: .1875 },
  };
  function Probe() {
    const [value, setValue] = useState<WeightScenario | null>(null);
    return <WeightingEditor criteria={pruefstationCriteria} defaults={pruefstationDefaults} value={value} onChange={setValue} />;
  }
  const { container, close } = mount(<Probe />);
  try {
    const summary = container.querySelector(".weighting-summary")!.textContent!.replace(/\s/g, "");
    assert.ok(summary.includes("34,29%"));
    assert.ok(summary.includes("20,00%"));
    flushSync(() => checkbox(container, "Gewichtung anpassen").click());
    const inputs = [...container.querySelectorAll<HTMLInputElement>('input[type="number"]')];
    assert.equal(inputs[0].value, "34.29");
    assert.equal(inputs[4].value, "18.75");
    assert.equal(pruefstationDefaults.main.quality, .3428571429);
  } finally { close(); }
});

test("start dialog blocks invalid weights and passes the chosen weights to the run", () => {
  const started: unknown[][] = [];
  const state = {
    connection: { connected: true, models: [{ id: "test-model", name: "Test" }] }, model: "test-model", modelOptions: { reasoning_effort: null, context_tier: "default" },
    readerModel: "", mappingModel: "", analysisMode: "targeted", textConcurrency: 1,
    busy: "", error: "", setConfirmLive: () => {}, run: (...args: unknown[]) => { started.push(args); },
  } as unknown as ComparisonController;
  const { container, close } = mount(<LiveAnalysisDialog state={state} project={fixture()} />);
  try {
    const start = [...container.querySelectorAll("button")].find(b => b.textContent?.includes("starten"))!;
    assert.ok(start.disabled);
    flushSync(() => container.querySelector<HTMLInputElement>(".consent-field input")!.click());
    assert.ok(!start.disabled);
    flushSync(() => container.querySelector<HTMLElement>("summary")!.click());
    flushSync(() => checkbox(container, "Gewichtung anpassen").click());
    changeNumber(container.querySelector('input[type="number"]')!, "40");
    assert.ok(start.disabled);
    flushSync(() => [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === "Auf 100 % normalisieren")!.click());
    assert.ok(!start.disabled);
    flushSync(() => start.click());
    assert.equal(started.length, 1);
    assert.equal(started[0][0], "once");
    assert.equal(weightProblems(started[0][1] as WeightScenario, criteria).length, 0);
  } finally { close(); }
});

test("run saves weights before starting, preserves defaults and stops on a save error", async () => {
  const project = fixture();
  let current: ComparisonController | undefined;
  const original = window.fetch;
  const requests: { path: string; method: string; body: unknown }[] = [];
  let rejectSave = false;
  window.fetch = async (input, options) => {
    const path = String(input);
    if (options?.method) requests.push({ path, method: options.method, body: JSON.parse(String(options.body)) });
    if (path.endsWith("/matrix") && rejectSave) return Response.json({ detail: "Versionskonflikt" }, { status: 409 });
    return Response.json(path.includes("copilot/status") ? { connected: true, configured: true,
      models: [{ id: "test-model", name: "Test" }], start_defaults: runDefaults(project.run) }
      : path === "/api/projects" ? [] : project);
  };
  function Probe() { current = useComparison(); return <span>{current.project?.id}</span>; }
  const { close } = mount(<Probe />);
  try {
    await until(() => current?.project?.id === project.id);
    await current!.run("once");
    assert.equal(requests.length, 1);
    assert.ok(requests[0].path.endsWith("/start"));
    requests.length = 0;
    const edited = structuredClone(defaults);
    edited.mode = "direct";
    edited.main = { quality: .4, performance: .3, service: .1, supplier: .2 };
    await current!.run("once", edited);
    assert.equal(requests.length, 2);
    assert.equal(requests[0].method, "PUT");
    assert.ok(requests[0].path.endsWith("/matrix"));
    assert.equal((requests[0].body as MatrixConfiguration).scenarios[0].main.quality, .4);
    assert.ok(requests[1].path.endsWith("/start"));
    requests.length = 0; rejectSave = true;
    await current!.run("once", edited);
    await until(() => !!current?.error);
    assert.equal(requests.length, 1);
    assert.ok(current!.error.includes("Versionskonflikt"));
  } finally { close(); window.fetch = original; }
});
