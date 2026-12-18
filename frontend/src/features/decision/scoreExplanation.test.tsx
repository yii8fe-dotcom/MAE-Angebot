import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../../browserTestHarness.test";
import type { Project } from "../../api/types";
import { DecisionView } from "./DecisionView";
import cases from "./scoreExplanations.fixture.json";

test("the Kriterienmatrix shows the full reason with the same text as the Excel export", async () => {
  const suppliers = [...cases.map((_, index) => ({ id: `s${index}`, name: `Lieferant ${index + 1}` })),
    { id: "open", name: "Noch offen" }];
  const project = {
    id: crypto.randomUUID(), suppliers, requirements: [], results: [], run: { status: "completed" },
    matrix: {
      template: { profiles: [] }, profile_id: "p", scenarios: [], active_scenario_id: "w", mandatory: [],
      mandatory_reviews: [], max_malus: 0, revision: 1, history: [],
      criteria: [{ id: "c1", position: "1.1", title: "Stationskonzept", active: true, requirement_ids: [] }],
      scores: cases.map((c, index) => ({ ...c.score, supplier_id: `s${index}`, criterion_id: "c1", confirmed: false })),
    },
  } as unknown as Project;
  const originalFetch = window.fetch;
  window.fetch = async () => Response.json({ complete: false, warnings: [], rows: [] });
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  try {
    flushSync(() => root.render(<DecisionView project={project} onStart={() => {}} onUpdate={() => {}} onDetail={() => {}} />));
    const cells = container.querySelectorAll(".criteria-table tbody td");
    cases.forEach((c, index) => {
      const reason = cells[index].querySelector(".score-explanation")!;
      assert.equal(reason.textContent, c.text);
      assert.equal(cells[index].textContent!.split(c.text).length, 2);
    });
    assert.equal(cells[cases.length].querySelector(".score-explanation"), null);
  } finally { flushSync(() => root.unmount()); container.remove(); window.fetch = originalFetch; }
});
