import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "./browserTestHarness.test";
import { DecisionView } from "./views/DecisionView";
import type { MatrixConfiguration, DecisionSummary } from "./matrixTypes";
import type { Project } from "./types";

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
    flushSync(() => root.render(<DecisionView project={project} onUpdate={() => {}} onDetail={() => {}} />));
    for (let step = 0; step < 100 && !container.textContent?.includes("vollständig berechnet"); step++) {
      await new Promise(resolve => setTimeout(resolve, 10));
    }
    shows("Entscheidung vollständig berechnet");
    shows("Kriterienmatrix mit Belegen");
    const headers = [...container.querySelectorAll("thead")][0].textContent;
    assert.ok(headers?.includes("Technischer Rang") && headers.includes("Malus"));
    assert.ok(!/TCO|Kosten|Risiko/.test(container.textContent ?? ""));
    const review = [...container.querySelectorAll("button")].find(b => b.textContent === "Punkte & Muss-Prüfung");
    assert.ok(review);
    flushSync(() => review!.click());
    shows("Fachliche Bewertung");
    shows("Technischer Malus");
    assert.ok(!/TCO|Kostenbasis|Risiken|Währung|Kostenposten/.test(container.textContent ?? ""));
  } finally {
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = original;
  }
});

test("provisional decisions expose numeric proposals, partial coverage and warnings without requiring confirmation", async () => {
  const criteria = ["Service", "Ersatzteile"].map((title, index) => ({
    id: `service-${index}`, profile_id: "p", position: `3.${index + 1}`, group_id: "service",
    title, explanation: title, example: "", source: [], active: true, must: false,
    rubric: "Compare documented commitments; best comparable supplier receives 10.", requirement_ids: [],
  }));
  const matrix: MatrixConfiguration = {
    template: { profiles: [{ id: "p", name: "Allgemein", criteria }] },
    profile_id: "p", criteria,
    scenarios: [{ id: "w", name: "Standard", main: { service: 1 },
      sub: { "service-0": 0.5, "service-1": 0.5 }, mode: "direct",
      rules: { supplier_min: 0, fixed_main: {} }, pairwise_main: {}, pairwise_sub: {} }],
    active_scenario_id: "w", scores: [{ supplier_id: "a", criterion_id: "service-0",
      points: 8, rationale: "Service ist belegt; eine Frist bleibt unklar.", confirmed: false,
      warnings: ["Servicefrist unklar"] }], mandatory: [], mandatory_reviews: [],
    max_malus: 0.05, revision: 1, history: [],
  };
  const project = {
    id: `provisional-decision-ui-${crypto.randomUUID()}`, matrix,
    suppliers: [{ id: "a", name: "Lieferant A" }, { id: "b", name: "Lieferant B" }],
    requirements: [], results: [], run: { status: "completed_with_warnings" },
  } as unknown as Project;
  const summary: DecisionSummary = {
    scenario_id: "w", complete: false, provisional: true,
    comparison_coverage: 0.5, comparison_criterion_ids: ["service-0"], warnings: ["Vergleich bleibt vorläufig"],
    rows: [{ supplier_id: "a", name: "Lieferant A", eligibility: "unclear", score: 400,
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
        { criterion_id: "service-0", points: 10, contribution: 500, weight: 0.5, confirmed: false },
        { criterion_id: "service-1", points: 2, contribution: 100, weight: 0.5, confirmed: false },
      ] }],
  };
  const original = window.fetch;
  window.fetch = async () => Response.json(summary);
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  try {
    flushSync(() => root.render(<DecisionView project={project} onUpdate={() => {}} onDetail={() => {}} />));
    for (let step = 0; step < 100 && !container.textContent?.includes("Gemeinsame Vergleichsbasis: 50 %"); step++) {
      await new Promise(resolve => setTimeout(resolve, 10));
    }
    const text = container.textContent ?? "";
    assert.ok(text.includes("Gemeinsame Vergleichsbasis: 50 %"));
    assert.ok(text.includes("8 / 10") && text.includes("10 / 10") && text.includes("Offen / 10"));
    assert.ok(text.includes("Punktevorschlag · fachlich unbestätigt"));
    assert.ok(!text.includes("Entscheidung vollständig berechnet"));
    const rows = container.querySelector("table")!.querySelectorAll("tbody tr");
    const firstCells = rows[0].querySelectorAll("td");
    const secondCells = rows[1].querySelectorAll("td");
    assert.ok(firstCells[1].textContent?.includes("400") && firstCells[1].textContent.includes("50 %"));
    assert.equal(secondCells[2].textContent, "500");
    assert.equal(firstCells[4].textContent, "2Vorläufig");
    assert.equal(secondCells[4].textContent, "1Vorläufig");
    assert.ok(firstCells[3].textContent?.includes("5 %") && firstCells[3].textContent.includes("Vorläufig"));
    const review = [...container.querySelectorAll("button")].find(b => b.textContent === "Punkte & Muss-Prüfung");
    flushSync(() => review!.click());
    const warning = container.querySelector('[aria-label="Hinweise zur Punktebewertung"]');
    assert.ok(warning?.textContent?.includes("Servicefrist unklar"));
    const confirmation = container.querySelector<HTMLInputElement>('.criterion-editor input[type="checkbox"]')!;
    assert.ok(!confirmation.disabled && !confirmation.checked);
    flushSync(() => confirmation.click());
    assert.ok(container.querySelector('[aria-label="Hinweise zur Punktebewertung"]')?.textContent?.includes("Servicefrist unklar"));
    assert.ok(container.querySelector<HTMLInputElement>('.criterion-editor input[type="checkbox"]')?.checked);
  } finally {
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = original;
  }
});
