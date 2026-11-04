import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "./browserTestHarness.test";
import { RunProgress } from "./components/RunProgress";
import type { Project } from "./types";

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


test("completed warnings show processing gaps without pretending supplier failure", () => {
  const project = {id: "partial-ui", documents: [], suppliers: [], requirements: [], results: [],
    run: {status: "completed_with_warnings", mode: "copilot", stage: "reviewing"},
    analysis: {processing_issues: {bad: {id: "bad", phase: "scoring", unit_key: "c1", status: "failed",
      reason: "Punkte außerhalb der Skala", attempts: 2, criterion_id: "c1"},
      blocked: {id: "blocked", phase: "comparison", unit_key: "r1:a", status: "blocked",
        reason: "Referenz fehlt", attempts: 0},
      warning: {id: "warning", phase: "scoring", unit_key: "c2", status: "warning",
        reason: "Servicefrist unklar", attempts: 1}}}} as unknown as Project;
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    flushSync(() => root.render(<RunProgress project={project} />));
    const text = container.textContent ?? "";
    assert.ok(text.includes("Fertig mit offenen Punkten"));
    assert.ok(text.includes("1 Verarbeitungspunkte fehlgeschlagen") && text.includes("1 warten auf Vorarbeiten"));
    assert.ok(text.includes("1 fachliche Hinweise") && text.includes("stoppen weitere Bewertungen nicht"));
    assert.ok(text.includes("Servicefrist unklar"));
    assert.ok(text.includes("keine nachgewiesenen Lieferantenabweichungen"));
    assert.ok(!text.includes("In Bearbeitung"));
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
