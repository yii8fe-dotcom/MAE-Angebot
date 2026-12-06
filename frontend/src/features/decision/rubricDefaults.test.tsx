import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../../browserTestHarness.test";
import { DecisionView } from "./DecisionView";
import type { Criterion, MatrixConfiguration } from "../../api/matrixTypes";
import type { Project } from "../../api/types";

test("default rubrics fill only empty drafts, preserve concurrent edits and require explicit save", async () => {
  const criteria: Criterion[] = [
    { id: "default", rubric: "Existing application rule", rubric_default_version: "v1" },
    { id: "custom", rubric: "Custom project rule", rubric_default_version: null },
    { id: "blank", rubric: " \n ", rubric_default_version: null },
  ].map((c, i) => ({
    profile_id: "p", position: `1.${i + 1}`, group_id: "quality",
    title: c.id, explanation: "Criterion explanation", example: "", source: [],
    active: true, must: false, requirement_ids: [], ...c,
  }));
  const matrix: MatrixConfiguration = {
    template: { profiles: [{ id: "p", name: "General", criteria }] },
    profile_id: "p", criteria,
    scenarios: [{ id: "w", name: "Standard", main: { quality: 1 },
      sub: { default: .2, custom: .3, blank: .5 }, mode: "direct",
      rules: { supplier_min: 0, fixed_main: {} }, pairwise_main: {}, pairwise_sub: {} }],
    active_scenario_id: "w", scores: [], mandatory: [], mandatory_reviews: [],
    max_malus: .05, revision: 1, history: [],
  };
  const project = {
    id: `rubric-default-ui-${crypto.randomUUID()}`, matrix, suppliers: [],
    requirements: [], results: [], run: { status: "completed" },
  } as unknown as Project;
  const requests: { url: string; method: string }[] = [];
  let resolveDefault: ((response: Response) => void) | undefined;
  let saved: MatrixConfiguration | undefined;
  let updates = 0;
  const originalFetch = window.fetch;
  window.fetch = async (input, options) => {
    const url = String(input);
    requests.push({ url, method: options?.method ?? "GET" });
    if (url === "/api/matrix/default-rubric") {
      return new Promise<Response>((resolve) => { resolveDefault = resolve; });
    }
    if (url.endsWith("/matrix") && options?.method === "PUT") {
      saved = JSON.parse(String(options.body));
      return Response.json({ ...project, matrix: saved });
    }
    if (url.endsWith("/decision")) {
      return Response.json({ scenario_id: "w", complete: false, warnings: [], rows: [] });
    }
    throw new Error(`Unexpected request: ${url}`);
  };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  function button(label: string) {
    const result = [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === label);
    assert.ok(result);
    return result!;
  }
  function change(input: HTMLInputElement | HTMLTextAreaElement, value: string) {
    flushSync(() => {
      const prototype = input instanceof HTMLTextAreaElement
        ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(prototype, "value")!.set!.call(input, value);
      input.dispatchEvent(new Event("input", { bubbles: true }));
      input.dispatchEvent(new Event("change", { bubbles: true }));
    });
  }
  async function until(check: () => boolean) {
    for (let step = 0; step < 100; step++) {
      if (check()) return;
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    throw new Error("Rubric UI did not reach the expected state");
  }
  const label = "Standardregel";
  try {
    flushSync(() => root.render(
      <DecisionView project={project} onUpdate={() => { updates++; }} onStart={() => {}} onDetail={() => {}} />,
    ));
    flushSync(() => button("Kriterien & Gewichtung").click());
    assert.equal([...container.querySelectorAll(".field-hint")].filter((p) => p.textContent === label).length, 1);
    const editors = [...container.querySelectorAll<HTMLDetailsElement>(".criterion-editor")];
    editors.forEach((editor) => { editor.open = true; });
    const rule = (index: number) => editors[index].querySelectorAll("textarea")[1];
    const scenarioName = [...container.querySelectorAll("label")]
      .find((field) => field.querySelector("span")?.textContent === "Name")!.querySelector("input")!;
    change(scenarioName, "Unsaved scenario name");
    flushSync(() => button("Standardregeln ergänzen").click());
    assert.ok(button("Standardregeln ergänzen").disabled);
    change(rule(0), "User rule edited while defaults load");
    change(scenarioName, "Latest unsaved scenario name");
    assert.equal([...container.querySelectorAll(".field-hint")].filter((p) => p.textContent === label).length, 0);
    resolveDefault!(Response.json({ rubric: "Backend application rule", version: "v2" }));
    await until(() => rule(2).value === "Backend application rule");
    assert.equal(rule(0).value, "User rule edited while defaults load");
    assert.equal(rule(1).value, "Custom project rule");
    assert.equal(scenarioName.value, "Latest unsaved scenario name");
    assert.equal([...container.querySelectorAll(".field-hint")].filter((p) => p.textContent === label).length, 1);
    assert.ok(button("Standardregeln ergänzen").disabled);
    assert.ok(requests.every((request) => request.method === "GET"));
    assert.equal(updates, 0);
    assert.ok(container.textContent?.includes("Ungespeicherte Änderungen"));
    flushSync(() => button("Änderungen speichern").click());
    await until(() => updates === 1);
    assert.equal(saved!.criteria[0].rubric_default_version, null);
    assert.equal(saved!.criteria[1].rubric, "Custom project rule");
    assert.equal(saved!.criteria[2].rubric_default_version, "v2");
    assert.equal(saved!.scenarios[0].name, "Latest unsaved scenario name");
    assert.equal(JSON.stringify(saved!.scenarios[0].sub), JSON.stringify(matrix.scenarios[0].sub));
    assert.ok(!requests.some((request) => /analysis|run|score/.test(request.url)));
  } finally {
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = originalFetch;
  }
});
