import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../../browserTestHarness.test";
import { RunProgress } from "./RunProgress";
import { MatrixView } from "../matrix/MatrixView";
import type { ComparisonController } from "../../shared/hooks/useComparison";
import type { Project } from "../../api/types";

test("only failed or blocked processing issues offer a retry in the comparison", () => {
  const issue = { id: "i", phase: "mapping", unit_key: "c", reason: "Zuordnung offen", attempts: 1, status: "warning" as const };
  const project = { id: crypto.randomUUID(), documents: [], suppliers: [], requirements: [], results: [],
    run: { status: "completed_with_warnings" }, analysis: { processing_issues: { i: issue } } } as unknown as Project;
  const rootElement = document.createElement("div");
  const root = createRoot(rootElement);
  const state = { mode: "copilot", connection: { connected: true } } as ComparisonController;
  try {
    for (const status of ["warning", "blocked", "failed", "resolved"] as const) {
      project.analysis!.processing_issues!.i.status = status;
      flushSync(() => root.render(<MatrixView state={state} project={project} onDetail={() => {}} />));
      const retry = [...rootElement.querySelectorAll("button")].some(b => b.textContent?.trim() === "Offene Punkte erneut prüfen");
      assert.equal(retry, status === "blocked" || status === "failed");
      if (status === "warning") assert.ok(rootElement.querySelector("details")?.textContent?.includes("1 Hinweis"));
    }
  } finally { flushSync(() => root.unmount()); }
});

test("progress distinguishes provider maximum, unresolved limit and explicit legacy budget", () => {
  const project = {
    id: "budget-ui", documents: [], suppliers: [], requirements: [], results: [],
    run: { status: "running", mode: "copilot", stage: "document_structuring",
      requested_input_tokens: 250000, requested_output_tokens: null, output_tokens: null,
      context_reserve_tokens: 8192, limits_source: "pending-model-discovery" },
  } as unknown as Project;
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  function render() {
    flushSync(() => root.render(<RunProgress project={project} />));
    return container.textContent ?? "";
  }
  try {
    let text = render();
    assert.ok(text.includes("Providermaximum angefordert") && text.includes("Grenze noch unbekannt"));
    assert.ok(!text.includes("16.000"));
    project.run.output_tokens = 128000;
    project.run.limits_source = "copilot-model-metadata";
    text = render();
    assert.ok(text.includes("Providermaximum angefordert") && text.includes("128.000 Token Obergrenze"));
    assert.ok(!text.includes("Grenze noch unbekannt"));
    project.run.requested_output_tokens = project.run.output_tokens = 16000;
    text = render();
    assert.ok(text.includes("16.000 Token angefordert") && !text.includes("Providermaximum angefordert"));
  } finally {
    flushSync(() => root.unmount());
    container.remove();
  }
});


test("processing issues group by status and reason, count occurrences and disclose all targets", () => {
  const warnings = Object.fromEntries(["r1", "r2", "r3", "r4"].map(id => [id, {
    requirement_id: id, supplier_id: "a", status: "warning", reason: "Referenz fehlt", attempts: 0,
  }]));
  const project = {id: "partial-ui", documents: [{ id: "doc", name: "Angebot.pdf" }],
    suppliers: [{id: "a", name: "Firma A"}], requirements: [], results: [],
    run: {status: "completed_with_warnings", stage: "reviewing"},
    analysis: {processing_issues: {...warnings,
      resolved: {status: "resolved", reason: "Erledigt"},
      blocked: {document_id: "doc", status: "blocked", reason: "Referenz fehlt"},
      failed: {criterion_id: "c1", status: "failed", reason: "Punkte außerhalb der Skala", attempts: 2},
    }}} as unknown as Project;
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const render = () => flushSync(() => root.render(<RunProgress project={project} />));
  try {
    render();
    const issues = container.querySelector("details")!;
    assert.ok(issues.open);
    assert.equal(issues.querySelector("summary")?.textContent, "1 Fehler · 1 Blockierung · 4 Hinweise");
    const groups = issues.querySelectorAll("li");
    assert.equal(groups.length, 3);
    assert.ok(groups[0].textContent?.includes("Punkte außerhalb der Skala · c1 (2 Modellversuche)"));
    assert.ok(groups[1].textContent?.includes("Referenz fehlt · Angebot.pdf"));
    assert.equal(groups[2].querySelector("strong")?.textContent, "4 Hinweise · Referenz fehlt");
    const targets = groups[2].querySelector("details")!;
    assert.ok(!targets.open);
    targets.querySelector("summary")!.click();
    assert.ok(targets.open);
    for (const id of Object.keys(warnings)) assert.ok(targets.innerText.includes(id + " · Firma A"));
    delete project.analysis!.processing_issues!.failed;
    render();
    assert.ok(issues.open);
    delete project.analysis!.processing_issues!.blocked;
    render();
    assert.ok(!issues.open);
    assert.equal(issues.querySelector("summary")?.textContent, "4 Hinweise");
    issues.querySelector("summary")!.click();
    assert.ok(issues.open);
  } finally { flushSync(() => root.unmount()); container.remove(); }
});

test("coverage shows five distinct warnings and only nonzero open points", () => {
  const project = { documents: [], suppliers: [], requirements: [], results: [],
    run: {status: "completed_with_warnings"}, analysis: {
      warnings: ["A", "B", "A", "C", "D", "E", "F", "G", "G"], review_required: [],
    }} as unknown as Project;
  const container = document.createElement("div");
  const root = createRoot(container);
  const render = () => flushSync(() => root.render(<RunProgress project={project} />));
  try {
    render();
    const coverage = container.querySelector("details")!;
    coverage.querySelector("summary")!.click();
    assert.equal(coverage.querySelectorAll("li").length, 5);
    assert.equal(coverage.querySelector("ul")?.textContent, "ABCDE");
    assert.ok(!coverage.textContent?.includes("offene Punkte"));
    const more = coverage.querySelector("button")!;
    assert.equal(more.textContent, "2 weitere anzeigen");
    flushSync(() => more.click());
    assert.equal(coverage.querySelector("ul")?.textContent, "ABCDEFG");
    flushSync(() => more.click());
    assert.equal(coverage.querySelectorAll("li").length, 5);
    project.analysis!.review_required = ["r1", "r2"];
    render();
    assert.ok(coverage.textContent?.includes("2 offene Punkte"));
  } finally { flushSync(() => root.unmount()); }
});

test("duplicate progress describes catalogue-only work and retained requirement count", () => {
  const project = {id: "duplicates-ui", documents: [], suppliers: [], requirements: [], results: [],
    run: {status: "running", mode: "copilot", stage: "requirement_deduplication"},
    analysis: {metrics: {extracted_requirements: 4, merged_duplicates: 1,
      deduplicated_requirements: 3}}} as unknown as Project;
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    flushSync(() => root.render(<RunProgress project={project} />));
    const text = container.textContent ?? "";
    assert.ok(text.includes("Offensichtliche Dopplungen zusammenführen"));
    assert.ok(text.includes("Der Referenztext wird nicht erneut gelesen"));
    assert.ok(text.includes("4 extrahierte Anforderungen") && text.includes("3 verbleiben"));
    assert.ok(text.includes("keine Prüfung der Extraktionsqualität"));
    assert.ok(!text.includes("0 %"));
  } finally { flushSync(() => root.unmount()); }
});

test("batched progress separates saved results, open pairs, SDK calls and unknown cache", () => {
  const project = {id: "batch-ui", documents: [], suppliers: [], requirements: [], results: [],
    run: {status: "running", mode: "copilot", stage: "comparison_planning", analysis_mode: "catalogue_batched",
      comparison_batch_size: 10, comparison_session_limit: 100},
    analysis: {comparison_progress: {requirements_processed: 20, requirements_total: 900, valid_results: 19,
      open_pairs: 1, packets_processed: 2, packets_planned: 90, sessions_this_run: 1, calls_this_run: 3,
      corrections_this_run: 1, cache_unknown_calls: 3, cache_read_tokens: null}}} as unknown as Project;
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    flushSync(() => root.render(<RunProgress project={project} />));
    const text = container.textContent ?? "";
    assert.ok(text.includes("Fachliche Vergleichspakete planen"));
    assert.ok(text.includes("höchstens 100 je Session"));
    assert.ok(text.includes("20 von 900") && text.includes("19 gültige Bewertungen") && text.includes("1 offen"));
    assert.ok(text.includes("3 Modellaufrufe, davon 1 Korrekturen"));
    assert.ok(text.includes("Verbrauch unbekannt") && text.includes("3 Aufrufe ohne Cache-Angabe"));
  } finally { flushSync(() => root.unmount()); }
});
