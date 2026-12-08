import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../../browserTestHarness.test";
import { DecisionView } from "./DecisionView";
import type { MatrixConfiguration, DecisionSummary } from "../../api/matrixTypes";
import type { Project } from "../../api/types";

function editValue(input: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const prototype = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  flushSync(() => {
    Object.getOwnPropertyDescriptor(prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function mountScoreRow() {
  const criterion = { id: "c", title: "Wartung", position: "1.1", active: true, requirement_ids: [] };
  const matrix = { template: { profiles: [] }, profile_id: "p", criteria: [criterion], scenarios: [],
    active_scenario_id: "w", mandatory: [], mandatory_reviews: [], max_malus: 0, revision: 1, history: [], scores: [
      { supplier_id: "a", criterion_id: "c", points: 10, rationale: "Vor Ort", confirmed: true },
      { supplier_id: "b", criterion_id: "c", points: 8, rationale: "Fernwartung", confirmed: false },
    ] } as unknown as MatrixConfiguration;
  const p = { id: crypto.randomUUID(), matrix, run: { status: "completed" }, requirements: [], results: [],
    suppliers: [{ id: "a", name: "A" }, { id: "b", name: "B" }] } as unknown as Project;
  const saved: MatrixConfiguration[] = [];
  const originalFetch = window.fetch;
  window.fetch = async (url, options) => {
    if (String(url).endsWith("/matrix") && options?.method === "PUT") {
      saved.push(JSON.parse(String(options.body)));
      return Response.json({ ...p, matrix: saved.at(-1) });
    }
    return Response.json({ complete: false, warnings: [], rows: [] });
  };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  flushSync(() => root.render(<DecisionView project={p} onStart={() => {}} onUpdate={() => {}} onDetail={() => {}} />));
  flushSync(() => [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === "Punkte & Muss-Prüfung")!.click());
  const row = container.querySelector(".criteria-table tbody tr")!;
  return { row, saved, points: row.querySelectorAll<HTMLInputElement>('input[type="number"]'),
    async save() {
      flushSync(() => container.querySelector<HTMLButtonElement>(".decision-savebar .primary")!.click());
      for (let i = 0; i < 100 && !container.querySelector(".decision-notice"); i++) await new Promise(r => setTimeout(r, 10));
      assert.equal(saved.length, 1);
    }, close() { flushSync(() => root.unmount()); container.remove(); window.fetch = originalFetch; },
  };
}

test("two suppliers exchange the best score in a single criteria row and a single matrix save", async () => {
  const app = mountScoreRow();
  try {
    assert.equal(app.points.length, 2);
    editValue(app.points[0], "9");
    assert.ok(app.row.querySelector("th .criterion-warning"));
    editValue(app.points[1], "10");
    assert.equal(app.row.querySelector("th .criterion-warning"), null);
    assert.equal(app.saved.length, 0);
    await app.save();
    assert.equal(app.saved[0].scores.find(s => s.supplier_id === "a")?.points, 9);
    assert.equal(app.saved[0].scores.find(s => s.supplier_id === "b")?.points, 10);
    assert.ok(app.saved[0].scores.every(s => s.manual && !s.confirmed));
  } finally { app.close(); }
});

test("rationale corrections are marked manual, confirmation has its own label and clearing points removes protection", async () => {
  const app = mountScoreRow();
  try {
    const cells = app.row.querySelectorAll("td");
    const reasons = cells[0].querySelector("details")!;
    assert.ok(!reasons.open);
    reasons.querySelector("summary")!.click();
    editValue(reasons.querySelector("textarea")!, "Vor Ort und telefonisch");
    assert.equal(cells[0].querySelector("small")?.textContent, "Manuell korrigiert");
    flushSync(() => reasons.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
    assert.equal(cells[0].querySelector("small")?.textContent, "Manuell geprüft");
    assert.equal(cells[1].querySelector("small")?.textContent, "KI-Bewertung");
    editValue(app.points[1], "7");
    editValue(app.points[1], "");
    await app.save();
    const a = app.saved[0].scores.find(s => s.supplier_id === "a")!;
    const b = app.saved[0].scores.find(s => s.supplier_id === "b")!;
    assert.ok(a.manual && a.confirmed);
    assert.equal(a.rationale, "Vor Ort und telefonisch");
    assert.equal(b.points, null);
    assert.equal(b.manual, false);
  } finally { app.close(); }
});

test("supplier notes keep separate drafts, save with the project revision and preserve an open matrix draft", async () => {
  const criterion = {
    id: "c", position: "4.1", title: "Liefertreue", group_id: "supplier", profile_id: "p",
    explanation: "", example: "", source: [], rubric: "", active: true, must: false, requirement_ids: [],
  };
  const matrix: MatrixConfiguration = {
    template: { profiles: [] }, profile_id: "p", criteria: [criterion], scenarios: [],
    active_scenario_id: "w", mandatory: [], mandatory_reviews: [], max_malus: 0,
    scores: [{ supplier_id: "a", criterion_id: "c", points: 6.5, confirmed: false, rationale: "Altstand" }],
    revision: 2, history: [],
  };
  let project = {
    id: crypto.randomUUID(), revision: 6, matrix, run: { status: "completed" }, requirements: [], results: [],
    suppliers: [{ id: "a", name: "A", internal_notes: "Bisherige Erfahrung" }, { id: "b", name: "B" }],
  } as unknown as Project;
  const base = `/api/projects/${project.id}`;
  const requests: { revision: number; internal_notes: string }[] = [];
  let savedMatrix: MatrixConfiguration | undefined;
  let starts = 0;
  const originalFetch = window.fetch;
  window.fetch = async (input, options) => {
    if (String(input) === base + "/decision") return Response.json({ complete: false, warnings: [], rows: [] });
    if (String(input) === base + "/suppliers/a/notes" && options?.method === "PUT") {
      const body = JSON.parse(String(options.body));
      requests.push(body);
      if (requests.length === 1) return Response.json({ detail: "Bitte erneut speichern." }, { status: 400 });
      return Response.json({
        ...project, revision: project.revision! + 1,
        matrix: { ...project.matrix, revision: project.matrix!.revision + 1, history: [{ reason: "Notiz" }] },
        suppliers: project.suppliers.map(s => s.id === "a" ? { ...s, internal_notes: body.internal_notes.trim() } : s),
      });
    }
    if (String(input) === base + "/matrix" && options?.method === "PUT") {
      savedMatrix = JSON.parse(String(options.body));
      return Response.json({ ...project, matrix: savedMatrix });
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  function render(next: Project) {
    project = next;
    root.render(<DecisionView project={next} onUpdate={render} onStart={() => starts++} onDetail={() => {}} />);
  }
  const notes = () => container.querySelector<HTMLTextAreaElement>(".supplier-notes textarea")!;
  const save = () => flushSync(() => container.querySelector<HTMLButtonElement>(".supplier-notes button")!.click());
  function supplier(id: string) {
    flushSync(() => {
      const select = container.querySelector("select")!;
      select.value = id;
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
  }
  async function until(check: () => boolean) {
    for (let step = 0; step < 100 && !check(); step++) await new Promise(resolve => setTimeout(resolve, 10));
    assert.ok(check());
  }
  try {
    flushSync(() => render(project));
    flushSync(() => [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === "Punkte & Muss-Prüfung")!.click());
    assert.equal(notes().value, "Bisherige Erfahrung");
    assert.equal(notes().maxLength, 8000);
    const rationale = container.querySelector<HTMLTextAreaElement>(".criteria-table textarea")!;
    editValue(rationale, "Neue Herleitung");
    editValue(notes(), " Liefert pünktlich ");
    supplier("b");
    assert.equal(notes().value, "");
    editValue(notes(), "Zweiter Entwurf");
    supplier("a");
    assert.equal(notes().value, " Liefert pünktlich ");
    save();
    await until(() => container.querySelector('[role="alert"]')?.textContent === "Bitte erneut speichern.");
    assert.equal(notes().value, " Liefert pünktlich ");
    save();
    await until(() => !!container.querySelector(".supplier-notes .decision-notice button"));
    flushSync(() => container.querySelector<HTMLButtonElement>(".supplier-notes .decision-notice button")!.click());
    assert.equal(starts, 1);
    assert.equal(requests[1].revision, 6);
    assert.equal(requests[1].internal_notes, " Liefert pünktlich ");
    assert.equal(notes().value, "Liefert pünktlich");
    assert.equal(rationale.value, "Neue Herleitung");
    supplier("b");
    assert.equal(notes().value, "Zweiter Entwurf");
    supplier("a");
    editValue(notes(), "");
    save();
    await until(() => project.revision === 8);
    assert.equal(requests[2].revision, 7);
    assert.equal(requests[2].internal_notes, "");
    flushSync(() => container.querySelector<HTMLButtonElement>(".decision-savebar .primary")!.click());
    await until(() => !!savedMatrix);
    assert.equal(savedMatrix!.revision, 4);
    assert.equal(savedMatrix!.scores[0].rationale, "Neue Herleitung");
    assert.equal(savedMatrix!.scores[0].points, 6.5);
    assert.equal(savedMatrix!.scores[0].manual, true);
  } finally {
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = originalFetch;
  }
});

test("decision and review use the technical matrix without cost or risk inputs", async () => {
  const criterion = {
    id: "quality", profile_id: "p", position: "1.1", group_id: "quality",
    title: "Stabilität", explanation: "Mechanische Stabilität", example: "", source: [],
    active: true, must: false, rubric: "", requirement_ids: [],
  };
  const matrix: MatrixConfiguration = {
    template: { profiles: [{ id: "p", name: "Allgemein", criteria: [criterion] }] },
    profile_id: "p", criteria: [criterion],
    scenarios: [{ id: "w", name: "Standard", main: { quality: 1 }, sub: { quality: 1 },
      mode: "direct", rules: { supplier_min: 0, fixed_main: {} }, pairwise_main: {}, pairwise_sub: {} }],
    active_scenario_id: "w", scores: [], mandatory: [], mandatory_reviews: [],
    max_malus: 0.05, revision: 1, history: [],
  };
  const project = {
    id: `technical-decision-ui-${crypto.randomUUID()}`, matrix, suppliers: [{ id: "s", name: "Lieferant A" }],
    requirements: [], results: [], run: { status: "completed" },
  } as unknown as Project;
  const summary: DecisionSummary = {
    scenario_id: "w", complete: true, warnings: [], rows: [{
      supplier_id: "s", name: "Lieferant A", eligibility: "eligible", score: 1000,
      malus: 0, rank: 1, ready: true, warnings: [], missing_criteria: [],
      contributions: [{ criterion_id: "quality", points: 10, contribution: 1000, weight: 1 }],
    }],
  };
  const original = window.fetch;
  window.fetch = async () => Response.json(summary);
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  function shows(text: string) {
    if (!container.textContent?.includes(text)) {
      throw new Error(`Missing ${text}: ${container.textContent}`);
    }
  }
  try {
    flushSync(() => root.render(<DecisionView project={project} onUpdate={() => {}} onStart={() => {}} onDetail={() => {}} />));
    for (let step = 0; step < 100 && !container.textContent?.includes("Rangfolge · Vollständig"); step++) {
      await new Promise(resolve => setTimeout(resolve, 10));
    }
    shows("Rangfolge · Vollständig");
    shows("Kriterienmatrix mit Belegen");
    const headers = [...container.querySelectorAll("thead")][0].textContent;
    assert.ok(headers?.includes("Technischer Rang") && headers.includes("Malus"));
    assert.ok(!/TCO|Kosten|Risiko/.test(container.textContent ?? ""));
    const review = [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === "Punkte & Muss-Prüfung");
    assert.ok(review);
    flushSync(() => review!.click());
    shows("Punkte je Kriterium");
    shows("Technischer Malus");
    assert.ok(!/TCO|Kostenbasis|Risiken|Währung|Kostenposten/.test(container.textContent ?? ""));
  } finally {
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = original;
  }
});

test("partial decisions rank flagged suppliers and label AI scores, manual reviews and rows without a 10", async () => {
  const criteria = ["Service", "Ersatzteile"].map((title, index) => ({
    id: `service-${index}`, profile_id: "p", position: `3.${index + 1}`, group_id: "service",
    title, explanation: title, example: "", source: [], active: true, must: false,
    rubric: "Compare documented commitments; best comparable supplier receives 10.",
    requirement_ids: index === 0 ? ["r1", "r2"] : [],
  }));
  const matrix: MatrixConfiguration = {
    template: { profiles: [{ id: "p", name: "Allgemein", criteria }] },
    profile_id: "p", criteria,
    scenarios: [{ id: "w", name: "Standard", main: { service: 1 },
      sub: { "service-0": 0.5, "service-1": 0.5 }, mode: "direct",
      rules: { supplier_min: 0, fixed_main: {} }, pairwise_main: {}, pairwise_sub: {} }],
    active_scenario_id: "w", scores: [{ supplier_id: "a", criterion_id: "service-0",
      points: 8, rationale: "Service ist belegt; eine Frist bleibt unklar.", confirmed: false,
      warnings: ["Servicefrist unklar"] },
      { supplier_id: "b", criterion_id: "service-0", points: 10, rationale: "Belegt", confirmed: true },
      { supplier_id: "b", criterion_id: "service-1", points: 2, rationale: "Belegt", confirmed: false, manual: true }],
    mandatory: [], mandatory_reviews: [],
    max_malus: 0.05, revision: 1, history: [],
  };
  const project = {
    id: `provisional-decision-ui-${crypto.randomUUID()}`, matrix,
    suppliers: [{ id: "a", name: "Lieferant A" }, { id: "b", name: "Lieferant B" }],
    requirements: [{ id: "r1", title: "Frist" }, { id: "r2", title: "Kontakt" }],
    results: [
      { supplier_id: "a", requirement_id: "r1", status: "partial", reviewed_at: "2026-01-01" },
      { supplier_id: "b", requirement_id: "r1", status: "fulfilled" },
    ], run: { status: "completed_with_warnings" },
  } as unknown as Project;
  const summary: DecisionSummary = {
    scenario_id: "w", complete: false, provisional: true,
    comparison_coverage: 0.5, comparison_criterion_ids: ["service-0"], warnings: ["Vergleich bleibt vorläufig"],
    criteria_without_best: ["service-1"],
    rows: [{ supplier_id: "a", name: "Lieferant A", eligibility: "flagged", score: 400,
      scoring_coverage: 0.5, ranking_score: 400, malus: 0.05, rank: 2, ready: false,
      provisional: true, missing_criteria: ["service-1"], warnings: ["Servicefrist unklar"],
      contributions: [
        { criterion_id: "service-0", points: 8, contribution: 400, weight: 0.5, confirmed: false },
        { criterion_id: "service-1", points: null, contribution: null, weight: 0.5, confirmed: false },
      ] },
    { supplier_id: "b", name: "Lieferant B", eligibility: "eligible", score: 600,
      scoring_coverage: 1, ranking_score: 500, malus: 0, rank: 1, ready: false,
      provisional: true, missing_criteria: [], warnings: [],
      contributions: [
        { criterion_id: "service-0", points: 10, contribution: 500, weight: 0.5, confirmed: true },
        { criterion_id: "service-1", points: 2, contribution: 100, weight: 0.5, confirmed: false },
      ] }],
  };
  const original = window.fetch;
  window.fetch = async () => Response.json(summary);
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  try {
    flushSync(() => root.render(<DecisionView project={project} onUpdate={() => {}} onStart={() => {}} onDetail={() => {}} />));
    for (let step = 0; step < 100 && !container.textContent?.includes("Gemeinsame Vergleichsbasis: 50 %"); step++) {
      await new Promise(resolve => setTimeout(resolve, 10));
    }
    const text = container.textContent ?? "";
    assert.ok(text.includes("Gemeinsame Vergleichsbasis: 50 %"));
    assert.ok(text.includes("8 / 10") && text.includes("10 / 10") && text.includes("Offen / 10"));
    const matrixRows = container.querySelectorAll(".criteria-table tbody tr");
    const links = matrixRows[0].querySelectorAll("td details");
    assert.equal(links.length, 2);
    assert.equal(links[0].querySelector("summary")?.textContent, "2 Anforderungen");
    assert.ok(!links[0].hasAttribute("open"));
    links[0].querySelector("summary")!.click();
    assert.equal(links[0].querySelectorAll("button")[0].textContent, "r1 · Teilweise · manuell geprüft");
    assert.equal(links[0].querySelectorAll("button")[1].textContent, "r2 · ausstehend");
    assert.equal(links[1].querySelector("button")?.textContent, "r1 · Erfüllt");
    assert.ok(matrixRows[0].querySelectorAll("td")[0].textContent?.includes("KI-Bewertung"));
    assert.ok(matrixRows[0].querySelectorAll("td")[1].textContent?.includes("Manuell geprüft"));
    assert.ok(matrixRows[1].querySelectorAll("td")[1].textContent?.includes("Manuell korrigiert"));
    assert.ok(!matrixRows[0].querySelector(".criterion-warning"));
    assert.ok(matrixRows[1].querySelector("th")?.textContent?.includes("Keine 10 in dieser Zeile"));
    assert.ok(!text.includes("Rangfolge · Vollständig"));
    const rows = container.querySelector("table")!.querySelectorAll("tbody tr");
    const firstCells = rows[0].querySelectorAll("td");
    const secondCells = rows[1].querySelectorAll("td");
    assert.equal(firstCells[0].querySelector(".status-badge.partial")?.textContent, "Zugelassen · Muss-Hinweis");
    assert.ok(firstCells[1].textContent?.includes("400") && firstCells[1].textContent.includes("50 %"));
    assert.equal(secondCells[2].textContent, "500");
    assert.equal(firstCells[4].textContent, "2Vorläufig");
    assert.equal(secondCells[4].textContent, "1Vorläufig");
    assert.ok(firstCells[3].textContent?.includes("5 %") && firstCells[3].textContent.includes("Vorläufig"));
    const review = [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === "Punkte & Muss-Prüfung");
    flushSync(() => review!.click());
    const warning = container.querySelector('[aria-label="Hinweise zur Punktebewertung"]');
    assert.ok(warning?.textContent?.includes("Servicefrist unklar"));
    const confirmation = container.querySelector<HTMLInputElement>('.criteria-table input[type="checkbox"]')!;
    assert.ok(confirmation.closest("label")?.textContent?.includes("Manuell geprüft (optional)"));
    assert.ok(!confirmation.disabled && !confirmation.checked);
    flushSync(() => confirmation.click());
    assert.ok(container.querySelector('[aria-label="Hinweise zur Punktebewertung"]')?.textContent?.includes("Servicefrist unklar"));
    assert.ok(container.querySelector<HTMLInputElement>('.criteria-table input[type="checkbox"]')?.checked);
    const editors = container.querySelectorAll(".criteria-table tbody tr");
    const assigned = editors[0].querySelector<HTMLDetailsElement>(".requirement-links")!;
    assert.equal(assigned.querySelector("summary")?.textContent, "2 zugeordnete Anforderungen");
    assert.ok(!assigned.open && !editors[0].querySelector(".status-counts")?.closest(".requirement-links"));
    assigned.querySelector("summary")!.click();
    assert.equal(assigned.querySelectorAll("button")[0].textContent, "r1 · Frist · Teilweise · manuell geprüft");
    assert.equal(assigned.querySelectorAll("button")[1].textContent, "r2 · Kontakt · ausstehend");
    assert.ok(!editors[0].querySelector("th .criterion-warning"));
    assert.ok(editors[1].querySelector("th .criterion-warning"));
    const points = editors[1].querySelector<HTMLInputElement>('input[type="number"]')!;
    assert.equal(points.step, "1");
    editValue(points, "10");
    assert.ok(!editors[1].querySelector("th .criterion-warning"));
    editValue(points, "");
    assert.ok(editors[1].querySelector("th .criterion-warning"));
  } finally {
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = original;
  }
});

test("a standard comparison is saved as a new profile and a rejection keeps the name", async () => {
  const criterion = {
    id: "quality", profile_id: "p", position: "1.1", group_id: "quality",
    title: "Stabilität", explanation: "", example: "", source: [],
    active: true, must: false, rubric: "Regel", requirement_ids: [],
  };
  const matrix: MatrixConfiguration = {
    template: { profiles: [{ id: "p", name: "Allgemein", criteria: [criterion] }] },
    profile_id: "p", criteria: [criterion],
    scenarios: [{ id: "w", name: "Standard", main: { quality: 1, performance: 0, service: 0, supplier: 0 },
      sub: { quality: 1 }, mode: "direct", rules: { supplier_min: 0, fixed_main: {} },
      pairwise_main: {}, pairwise_sub: {} }],
    active_scenario_id: "w", scores: [], mandatory: [], mandatory_reviews: [],
    max_malus: 0.05, revision: 7, history: [],
    standard_snapshot: { revision: 3, template_sha256: "sha", additions: {} },
  };
  const project = {
    id: `custom-profile-ui-${crypto.randomUUID()}`, matrix, suppliers: [{ id: "s", name: "Lieferant A" }],
    requirements: [], results: [], run: { status: "completed" },
  } as unknown as Project;
  const base = `/api/projects/${project.id}`;
  let standardRevision = 4;
  const saved: { name: string; standard_revision: number; matrix_revision: number }[] = [];
  const original = window.fetch;
  window.fetch = async (input, options) => {
    const path = String(input);
    if (path === "/api/matrix/standard") return Response.json({ revision: standardRevision, source: "CGP", profiles: [] });
    if (path === base + "/decision") return Response.json({ scenario_id: "w", complete: false, warnings: [], rows: [] });
    if (path === base + "/matrix/profile" && options?.method === "POST") {
      saved.push(JSON.parse(String(options.body)));
      if (saved.length === 1) {
        standardRevision = 5;
        return Response.json({ detail: "Ein Profil mit dem Namen „Prüfzelle“ gibt es bereits." }, { status: 400 });
      }
      return Response.json({ revision: 6, profile_id: "eigen-1", name: "Prüfzelle 2" });
    }
    throw new Error(`Unexpected request: ${path}`);
  };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  async function until(check: () => boolean) {
    for (let step = 0; step < 100 && !check(); step++) await new Promise(resolve => setTimeout(resolve, 10));
    assert.ok(check());
  }
  try {
    flushSync(() => root.render(<DecisionView project={project} onUpdate={() => {}} onStart={() => {}} onDetail={() => {}} />));
    flushSync(() => [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === "Kriterien & Gewichtung")!.click());
    const panel = [...container.querySelectorAll("section")].find(s => s.querySelector("h2")?.textContent === "Standardvorlage ergänzen")!;
    const name = panel.querySelector<HTMLInputElement>(`#custom-profile-${project.id}`)!;
    const save = [...panel.querySelectorAll("button")].find(b => b.textContent?.trim() === "Als neues Profil speichern")!;
    assert.equal(name.maxLength, 120);
    await until(() => !name.disabled);
    assert.ok(save.disabled);
    editValue(name, "Prüfzelle");
    await until(() => !save.disabled);
    flushSync(() => save.click());
    await until(() => !!panel.querySelector('[role="alert"]'));
    assert.ok(panel.querySelector('[role="alert"]')!.textContent?.includes("gibt es bereits"));
    assert.equal(name.value, "Prüfzelle");
    assert.equal(saved[0].standard_revision, 4);
    assert.equal(saved[0].matrix_revision, 7);
    editValue(name, "Prüfzelle 2");
    await until(() => !save.disabled);
    flushSync(() => save.click());
    await until(() => !!panel.querySelector('[role="status"]'));
    assert.equal(saved[1].standard_revision, 5);
    assert.equal(saved[1].name, "Prüfzelle 2");
    assert.ok(panel.querySelector('[role="status"]')!.textContent?.includes("„Prüfzelle 2“ gespeichert"));
    assert.equal(panel.querySelector('[role="alert"]'), null);
    assert.equal(name.value, "");
  } finally {
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = original;
  }
});

test("a profile saved after a promotion uses the promoted standard version and closes the preview", async () => {
  const criterion = {
    id: "quality", profile_id: "p", position: "1.1", group_id: "quality",
    title: "Stabilität", explanation: "", example: "", source: [],
    active: true, must: false, rubric: "Regel", requirement_ids: [],
  };
  const matrix: MatrixConfiguration = {
    template: { profiles: [{ id: "p", name: "Allgemein", criteria: [criterion] }] },
    profile_id: "p", criteria: [criterion],
    scenarios: [{ id: "w", name: "Standard", main: { quality: 1, performance: 0, service: 0, supplier: 0 },
      sub: { quality: 1 }, mode: "direct", rules: { supplier_min: 0, fixed_main: {} },
      pairwise_main: {}, pairwise_sub: {} }],
    active_scenario_id: "w", scores: [], mandatory: [], mandatory_reviews: [],
    max_malus: 0.05, revision: 7, history: [],
    standard_snapshot: { revision: 3, template_sha256: "sha", additions: {} },
  };
  const project = {
    id: `promotion-then-profile-${crypto.randomUUID()}`, matrix, suppliers: [{ id: "s", name: "Lieferant A" }],
    requirements: [], results: [], run: { status: "completed" },
  } as unknown as Project;
  const base = `/api/projects/${project.id}`;
  let standardRevision = 4;
  const published: { standard_revision: number }[] = [];
  const profiles: { standard_revision: number }[] = [];
  const original = window.fetch;
  window.fetch = async (input, options) => {
    const path = String(input);
    if (path === "/api/matrix/standard") return Response.json({ revision: standardRevision, source: "CGP", profiles: [] });
    if (path === base + "/decision") return Response.json({ scenario_id: "w", complete: false, warnings: [], rows: [] });
    if (path === base + "/matrix/standard-preview") return Response.json({ revision: standardRevision, criteria: [], mandatory: [],
      requirements: [{ id: "manual-x", title: "Service", text: "Fernwartung", priority: "Soll", criterion_ids: [] }] });
    if (path === base + "/matrix/standard" && options?.method === "POST") {
      published.push(JSON.parse(String(options.body)));
      standardRevision = 9;
      return Response.json({ revision: 9 });
    }
    if (path === base + "/matrix/profile" && options?.method === "POST") {
      profiles.push(JSON.parse(String(options.body)));
      return Response.json({ revision: 10, profile_id: "eigen-1", name: "Prüfzelle" });
    }
    throw new Error(`Unexpected request: ${path}`);
  };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  async function until(check: () => boolean) {
    for (let step = 0; step < 100 && !check(); step++) await new Promise(resolve => setTimeout(resolve, 10));
    assert.ok(check());
  }
  try {
    flushSync(() => root.render(<DecisionView project={project} onUpdate={() => {}} onStart={() => {}} onDetail={() => {}} />));
    flushSync(() => [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === "Kriterien & Gewichtung")!.click());
    const panel = [...container.querySelectorAll("section")].find(s => s.querySelector("h2")?.textContent === "Standardvorlage ergänzen")!;
    const button = (text: string) => [...panel.querySelectorAll("button")].find(b => b.textContent?.trim() === text);
    const check = () => flushSync(() => button("Ergänzungen prüfen")!.click());
    check();
    await until(() => !!button("In Standardvorlage übernehmen"));
    flushSync(() => button("In Standardvorlage übernehmen")!.click());
    await until(() => !!panel.querySelector('[role="status"]')?.textContent?.includes("Standardversion 9"));
    assert.equal(published[0].standard_revision, 4);
    check();
    await until(() => !!button("In Standardvorlage übernehmen"));
    editValue(panel.querySelector<HTMLInputElement>(`#custom-profile-${project.id}`)!, "Prüfzelle");
    const save = button("Als neues Profil speichern")!;
    await until(() => !save.disabled);
    flushSync(() => save.click());
    await until(() => !!panel.querySelector('[role="status"]')?.textContent?.includes("„Prüfzelle“ gespeichert"));
    assert.equal(profiles[0].standard_revision, 9);
    assert.equal(button("In Standardvorlage übernehmen"), undefined);
  } finally {
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = original;
  }
});
