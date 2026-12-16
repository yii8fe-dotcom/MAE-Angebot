import { useState } from "react";
import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../../browserTestHarness.test";
import type { Criterion, MatrixConfiguration, WeightAdvice, WeightAdviceItem, WeightScenario } from "../../api/matrixTypes";
import type { Project } from "../../api/types";
import { applyAdvice, followsAdvice, weightProblems } from "./matrixLogic";
import { WeightAdvicePanel } from "./WeightAdvicePanel";

const criterion = (id: string, group_id: string, linked: string[] = []): Criterion => ({
  id, group_id, profile_id: "p", position: id, title: `Kriterium ${id}`, explanation: "", example: "",
  source: [], active: true, must: false, rubric: "", requirement_ids: linked,
});
const criteria = [criterion("a", "quality", ["r1"]), criterion("b", "quality", ["r2"]), criterion("c", "quality", ["r3"]),
  criterion("d", "quality"), criterion("p", "performance"), criterion("s", "service"), criterion("l", "supplier")];
const scenario: WeightScenario = {
  id: "w", name: "Standard", mode: "pairwise", rules: { supplier_min: 0, fixed_main: {} }, pairwise_main: {}, pairwise_sub: {},
  main: { quality: .4, performance: .2, service: .2, supplier: .2 },
  sub: { a: .25, b: .25, c: .25, d: .25, p: 1, s: 1, l: 1 },
};
const item = (criterion_id: string, suggested_weight: number, importance: WeightAdviceItem["importance"]): WeightAdviceItem =>
  ({ criterion_id, suggested_weight, importance, reason: `Grund ${criterion_id}`, requirement_ids: ["r1"],
    weight: .25, factor: { much_lower: .5, lower: 2 / 3, same: 1, higher: 1.5, much_higher: 2 }[importance] });
const items = [item("a", .354, "higher"), item("b", .236, "same"), item("c", .16, "lower")];

test("accepting one by one reaches the same weights as accepting all and leaves other criteria alone", () => {
  for (const order of [["a", "b", "c"], ["c", "a", "b"], ["b", "c", "a"]]) {
    let current = scenario;
    for (const id of order) {
      current = applyAdvice(current, criteria, items, id);
      assert.equal(weightProblems(current, criteria).length, 0);
      assert.equal(current.sub.d, .25);
    }
    assert.ok(items.every(i => followsAdvice(current, i)));
    assert.equal(current.mode, "direct");
  }
});

test("a manual change after the suggestion still ends at valid weights", () => {
  const edited = { ...scenario, sub: { ...scenario.sub, d: .7, a: .1, b: .1, c: .1 } };
  const all = items.reduce((current, i) => applyAdvice(current, criteria, items, i.criterion_id), edited);
  assert.equal(weightProblems(all, criteria).length, 0);
  assert.ok(items.every(i => followsAdvice(all, i)));
});

function mount(answers: { get: WeightAdvice; post?: WeightAdvice }, linked = true, change: Partial<MatrixConfiguration> = {}) {
  const project = { id: crypto.randomUUID(), run: { status: "completed" },
    requirements: [{ id: "r1", title: "Taktzeit höchstens 18 s", priority: "Muss" }] } as unknown as Project;
  const matrix = { criteria: linked ? criteria : criteria.map(c => ({ ...c, requirement_ids: [] })),
    scenarios: [scenario], active_scenario_id: "w", ...change } as unknown as MatrixConfiguration;
  const sent: { method: string; body?: unknown }[] = [];
  const originalFetch = window.fetch;
  window.fetch = async (_url, options) => {
    const method = options?.method ?? "GET";
    if (method !== "GET") sent.push({ method, body: options?.body && JSON.parse(String(options.body)) });
    return Response.json(method === "POST" ? answers.post : method === "DELETE" ? { status: "idle" } : answers.get);
  };
  let latest = matrix;
  function Host() {
    const [config, setConfig] = useState(matrix);
    latest = config;
    return <WeightAdvicePanel project={project} config={config} disabled={false} onChange={setConfig} />;
  }
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  flushSync(() => root.render(<Host />));
  const button = (name: string) => [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === name);
  return { container, sent, button, config: () => latest,
    click: (name: string) => flushSync(() => button(name)!.click()),
    async until(check: () => boolean) {
      for (let i = 0; i < 200; i++) { if (check()) return; await new Promise(r => setTimeout(r, 10)); }
      throw new Error("Zustand nicht erreicht: " + container.textContent);
    },
    close() { flushSync(() => root.unmount()); container.remove(); window.fetch = originalFetch; } };
}
const completed: WeightAdvice = { status: "completed", outdated: false, items,
  skipped: ["d", "p", "s", "l"].map(criterion_id => ({ criterion_id, cause: "no_requirements" })) };

test("the panel requests, explains and applies a suggestion only on the user's click", async () => {
  const app = mount({ get: { status: "idle" }, post: completed });
  try {
    app.click("Vorschlag anfordern");
    await app.until(() => !!app.container.querySelector(".advice-table"));
    assert.equal(JSON.stringify(app.sent), JSON.stringify([{ method: "POST", body: { scenario_id: "w", weights: scenario.sub } }]));
    assert.equal(app.config().scenarios[0], scenario);
    for (const expected of ["35,4", "Wichtiger", "4 Kriterien ohne Vorschlag", "Keine zugeordnete Anforderung im Lastenheft"])
      assert.ok(app.container.textContent!.includes(expected), expected);
    assert.ok(!app.container.textContent!.includes("Grund a"));
    app.click("Warum?");
    const detail = app.container.querySelector(".advice-detail")!.textContent!.replace(/\u00a0/g, " ");
    for (const expected of ["Warum wichtiger?", "Grund a", "Taktzeit höchstens 18 s (Muss)",
      "25 % × 1,5 = 37,5 %", "auf 79,2 %", "zusammen haben sie 75 % der Gruppe", "angepasst: 35,4 %"])
      assert.ok(detail.includes(expected), `${expected} in ${detail}`);
    app.click("Warum?");
    assert.equal(app.container.querySelector(".advice-detail"), null);
    assert.equal(app.sent.length, 1);
    app.click("Übernehmen");
    assert.ok(followsAdvice(app.config().scenarios[0], items[0]));
    assert.ok(!followsAdvice(app.config().scenarios[0], items[1]));
    assert.equal(app.container.querySelectorAll(".advice-followed").length, 1);
    app.click("Alle übernehmen");
    assert.ok(items.every(i => followsAdvice(app.config().scenarios[0], i)));
    assert.ok(app.button("Alle übernehmen")!.disabled);
  } finally { app.close(); }
});

test("an outdated suggestion cannot be accepted and a stored one returns after a reload", async () => {
  const app = mount({ get: { ...completed, outdated: true } });
  try {
    await app.until(() => !!app.container.querySelector(".advice-table"));
    assert.ok(app.button("Alle übernehmen")!.disabled);
    assert.ok(app.button("Übernehmen")!.disabled);
    assert.ok(app.container.textContent!.includes("neu anfordern"));
  } finally { app.close(); }
});

test("without mapped requirements the request is not offered, and a failure is shown", async () => {
  const empty = mount({ get: { status: "idle" } }, false);
  try { assert.ok(empty.button("Vorschlag anfordern")!.disabled); } finally { empty.close(); }
  const failed = mount({ get: { status: "failed", error: "Copilot hat nicht rechtzeitig geantwortet.", items: [] } });
  try {
    await failed.until(() => !!failed.container.querySelector('[role="alert"]'));
    assert.ok(!failed.button("Vorschlag anfordern")!.disabled);
  } finally { failed.close(); }
});

test("switching a criterion off or on after the suggestion makes it outdated", async () => {
  const without = (id: string) => criteria.map(c => c.id === id ? { ...c, active: false } : c);
  const off = { scenarios: [{ ...scenario, sub: { ...scenario.sub, a: .5, c: 0 } }], criteria: without("c") };
  const on = { scenarios: [{ ...scenario, sub: { ...scenario.sub, d: .15, e: .1 } }], criteria: [...criteria, criterion("e", "quality", ["r1"])] };
  const swapped = { scenarios: [{ ...scenario, sub: { ...scenario.sub, c: 0, e: .25 } }], criteria: [...without("c"), criterion("e", "quality", ["r1"])] };
  for (const change of [off, on, swapped]) {
    const app = mount({ get: completed }, true, change);
    try {
      await app.until(() => !!app.container.querySelector(".advice-table"));
      assert.ok(app.button("Alle übernehmen")!.disabled);
      assert.ok(app.container.textContent!.includes("haben sich seitdem geändert"));
    } finally { app.close(); }
  }
});

test("the arrow compares with the current weight and disappears once accepted", async () => {
  const raised = { ...scenario, sub: { ...scenario.sub, a: .4, b: .2, c: .15 } };
  const app = mount({ get: completed }, true, { scenarios: [raised] });
  try {
    await app.until(() => !!app.container.querySelector(".advice-table"));
    const arrow = () => app.container.querySelector(".advice-table tbody tr:nth-child(2) td:nth-child(3) span")?.textContent?.trim();
    assert.equal(arrow(), "↓");
    app.click("Übernehmen");
    assert.equal(arrow(), undefined);
  } finally { app.close(); }
});

test("a suggestion made for another scenario says so", async () => {
  const copy = { ...scenario, id: "copy", name: "Kopie" };
  for (const [scenario_id, expected] of [["w", true], ["copy", false]] as const) {
    const app = mount({ get: { ...completed, scenario_id } }, true, { scenarios: [scenario, copy], active_scenario_id: "copy" });
    try {
      await app.until(() => !!app.container.querySelector(".advice-table"));
      assert.equal(app.container.textContent!.includes("mit den Gewichten eines anderen Szenarios"), expected);
      assert.ok(!app.button("Alle übernehmen")!.disabled);
    } finally { app.close(); }
  }
});

test("criteria without a suggestion are named before a manual change lets them move", async () => {
  const edited = { ...scenario, sub: { ...scenario.sub, d: .4, a: .2, b: .2, c: .2 } };
  const app = mount({ get: completed }, true, { scenarios: [edited] });
  const warning = (view: typeof app) => view.container.querySelector(".advice-side-effects")?.textContent?.replace(/\u00a0/g, " ");
  try {
    await app.until(() => !!app.container.querySelector(".advice-table"));
    assert.ok(warning(app)!.includes("Kriterium d (40 % → 25 %)"), warning(app));
    app.click("Alle übernehmen");
    assert.ok(Math.abs(app.config().scenarios[0].sub.d! - .25) < 1e-9);
    assert.equal(warning(app), undefined);
  } finally { app.close(); }
  const plain = mount({ get: completed });
  try {
    await plain.until(() => !!plain.container.querySelector(".advice-table"));
    plain.click("Übernehmen");
    assert.equal(warning(plain), undefined);
    assert.equal(plain.config().scenarios[0].sub.d, .25);
  } finally { plain.close(); }
});
