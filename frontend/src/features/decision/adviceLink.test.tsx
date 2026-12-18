import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../../browserTestHarness.test";
import type { Project } from "../../api/types";
import { DecisionView } from "./DecisionView";

function scoredProject(linked: string[], status = "completed"): Project {
  const criteria = ["quality", "performance", "service", "supplier"].map((group, g) => ({
    id: group, group_id: group, profile_id: "p", position: `${g + 1}.1`, title: group, explanation: "", example: "",
    source: [], active: true, must: false, rubric: "Regel", requirement_ids: linked,
  }));
  return {
    id: crypto.randomUUID(), name: "Vorschlag", is_demo: false, revision: 1, documents: [], results: [], run: { status },
    suppliers: [{ id: "a", name: "Alpha", document_id: "d" }],
    requirements: [{ id: "r1", title: "Taktzeit", text: "18 s", category: "", priority: "Muss", source: "" }],
    matrix: {
      template: { profiles: [{ id: "p", name: "Profil", criteria }] }, profile_id: "p", criteria, active_scenario_id: "w",
      scenarios: [{ id: "w", name: "Standard", mode: "direct", rules: { supplier_min: 0, fixed_main: {} }, pairwise_main: {},
        pairwise_sub: {}, main: { quality: .25, performance: .25, service: .25, supplier: .25 },
        sub: Object.fromEntries(criteria.map(c => [c.id, 1])) }],
      scores: [{ supplier_id: "a", criterion_id: "quality", points: 10, rationale: "Gut", confirmed: false }],
      mandatory: [], mandatory_reviews: [], max_malus: 0, revision: 1, history: [],
    },
  } as unknown as Project;
}

const offline = { now: false };
function mount(project: Project, stored: object = { status: "idle" }) {
  const calls: string[] = [];
  const originalFetch = window.fetch;
  window.fetch = async (input, options) => {
    const method = options?.method ?? "GET";
    if (method !== "GET") calls.push(`${method} ${String(input).split("/matrix")[1]}`);
    if (String(input).endsWith("/weights/advice") && method === "GET" && offline.now) throw new Error("Keine Verbindung");
    if (String(input).endsWith("/weights/advice"))
      return Response.json(method === "POST" ? { status: "failed", error: "Testende", items: [] } : stored);
    return Response.json({ complete: true, warnings: [], rows: [{ supplier_id: "a", name: "Alpha", eligibility: "eligible",
      score: 987, ranking_score: 987, rank: 1, malus: 0, warnings: [], contributions: [] }] });
  };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const show = (next: Project) =>
    flushSync(() => root.render(<DecisionView project={next} onUpdate={() => {}} onDetail={() => {}} onStart={() => {}} />));
  show(project);
  return { container, calls, show,
    tab: (name: string) => flushSync(() => [...container.querySelectorAll<HTMLElement>(".decision-tabs button")].find(b => b.textContent === name)!.click()),
    link: () => [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === "KI-Vorschlag zur Gewichtung"),
    async until(check: () => boolean) {
      for (let i = 0; i < 200; i++) { if (check()) return; await new Promise(r => setTimeout(r, 10)); }
      throw new Error("Zustand nicht erreicht: " + container.textContent);
    },
    close() { flushSync(() => root.unmount()); container.remove(); window.fetch = originalFetch; } };
}

test("the ranking comes first and the suggestion is requested only on a click", async () => {
  const app = mount(scoredProject(["r1"]));
  try {
    await app.until(() => app.container.querySelector(".ranking-table")?.textContent?.includes("987") ?? false);
    assert.equal(app.calls.length, 0);
    flushSync(() => app.link()!.click());
    await app.until(() => !!app.container.querySelector('.weight-advice [role="alert"]'));
    assert.equal(app.calls.join(), "POST /weights/advice");
  } finally { app.close(); }
});

test("a suggestion that is still valid is shown again without a new request", async () => {
  const item = { importance: "same", reason: "Grund", requirement_ids: ["r1"], weight: 1, factor: 1, suggested_weight: 1, criterion_id: "quality" };
  const app = mount(scoredProject(["r1"]), { status: "completed", outdated: false, items: [item],
    skipped: ["performance", "service", "supplier"].map(criterion_id => ({ criterion_id, cause: "no_counterpart" })) });
  try {
    flushSync(() => app.link()!.click());
    await app.until(() => !!app.container.querySelector(".advice-table"));
    await new Promise(r => setTimeout(r, 50));
    assert.equal(app.calls.length, 0);
  } finally { app.close(); }
});

test("the suggestion is not offered without mapped requirements or during an analysis", () => {
  for (const project of [scoredProject([]), scoredProject(["r1"], "running")]) {
    const app = mount(project);
    try { assert.equal(app.link(), undefined); } finally { app.close(); }
  }
});

test("a click that led to nothing never turns into a later request", async () => {
  const project = scoredProject(["r1"]);
  const app = mount(project);
  try {
    offline.now = true;
    flushSync(() => app.link()!.click());
    await app.until(() => app.container.textContent!.includes("Keine Verbindung"));
    offline.now = false;
    app.show({ ...project, revision: 2 });
    await app.until(() => !app.container.textContent!.includes("Keine Verbindung"));
    await new Promise(r => setTimeout(r, 80));
    assert.equal(app.calls.length, 0);
    app.tab("Entscheidung");
    app.tab("Kriterien & Gewichtung");
    await new Promise(r => setTimeout(r, 80));
    // Leaving the tab before the panel has loaded cancels the wish as well.
    app.tab("Entscheidung");
    flushSync(() => app.link()!.click());
    app.tab("Entscheidung");
    app.tab("Kriterien & Gewichtung");
    await new Promise(r => setTimeout(r, 80));
    assert.equal(app.calls.length, 0);
  } finally { offline.now = false; app.close(); }
});

test("a draft based on an older project state never triggers a request", async () => {
  const project = scoredProject(["r1"]);
  const { template: _template, ...draft } = project.matrix!;
  sessionStorage.setItem(`mae-session-v1:decision:${project.id}:draft`, JSON.stringify(draft));
  sessionStorage.setItem(`mae-session-v1:decision:${project.id}:dirty`, "true");
  sessionStorage.setItem(`mae-session-v1:decision:${project.id}:baseline`, JSON.stringify("alt"));
  const app = mount(project);
  try {
    assert.ok(app.container.textContent!.includes("Neuer Projektstand verfügbar"));
    flushSync(() => app.link()!.click());
    await new Promise(r => setTimeout(r, 80));
    assert.equal(app.calls.length, 0);
  } finally { app.close(); }
});
