import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../../browserTestHarness.test";
import { UploadDialog } from "./UploadDialog";
import type { StandardCatalogue, StandardProfile } from "../../api/matrixTypes";

async function until(check: () => boolean) {
  for (let step = 0; step < 150 && !check(); step++) await new Promise(resolve => setTimeout(resolve, 10));
  assert.ok(check());
}

test("custom profiles are labelled and removed only after confirmation", async () => {
  const weights = { id: "w", name: "Standard", mode: "direct" as const,
    main: { quality: .4, performance: .3, service: .1, supplier: .2 }, sub: {},
    rules: { supplier_min: 0, fixed_main: {} }, pairwise_main: {}, pairwise_sub: {} };
  const bundled: StandardProfile = { id: "cgp-01", name: "00_General", custom: false,
    criteria: [], mandatory: [], requirements: [], weights };
  const custom: StandardProfile = { ...bundled, id: "eigen-1", name: "Prüfzelle", custom: true };
  let catalogue: StandardCatalogue = { revision: 2, source: "CGP", profiles: [bundled, custom] };
  const removals: string[] = [];
  const answers = [false, true, true];
  const confirmations: string[] = [];
  const originalFetch = window.fetch;
  const originalConfirm = window.confirm;
  window.confirm = (message?: string) => { confirmations.push(String(message)); return answers.shift()!; };
  window.fetch = async (input, init) => {
    const path = String(input);
    if (path === "/api/matrix/standard") return Response.json(catalogue);
    if (init?.method === "DELETE") {
      removals.push(path);
      if (removals.length === 1) {
        return Response.json({ detail: "Der Standard wurde inzwischen geändert." }, { status: 400 });
      }
      catalogue = { ...catalogue, revision: 3, profiles: [bundled] };
      return Response.json({ revision: 3 });
    }
    throw new Error(`Unexpected request: ${path}`);
  };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const machine = () => container.querySelector<HTMLSelectElement>("#machine-type")!;
  const removeButton = () => [...container.querySelectorAll("button")]
    .find(b => b.textContent?.trim() === "Eigenes Profil entfernen");
  function select(value: string) {
    flushSync(() => {
      machine().value = value;
      machine().dispatchEvent(new Event("change", { bubbles: true }));
    });
  }
  try {
    flushSync(() => root.render(<UploadDialog onClose={() => {}} onImport={() => {}} onDemo={() => {}} />));
    await until(() => machine().options.length === 3 && !machine().disabled);
    const labels = [...machine().options].map(o => o.textContent);
    assert.equal(labels[1], "00_General");
    assert.equal(labels[2], "Prüfzelle · Eigenes Profil");
    select("cgp-01");
    assert.equal(removeButton(), undefined);
    select("eigen-1");
    assert.ok(container.textContent?.includes("Eigenes Profil auf diesem Computer."));

    flushSync(() => removeButton()!.click());
    assert.equal(removals.length, 0);
    assert.ok(confirmations[0].includes("„Prüfzelle“"));

    flushSync(() => removeButton()!.click());
    await until(() => !!container.querySelector('[role="alert"]'));
    assert.ok(container.querySelector('[role="alert"]')!.textContent?.includes("inzwischen geändert"));
    assert.equal(machine().value, "eigen-1");

    flushSync(() => removeButton()!.click());
    await until(() => machine().options.length === 2 && !machine().disabled);
    assert.equal(removals[1], "/api/matrix/profiles/eigen-1?standard_revision=2");
    assert.equal(machine().value, "");
    assert.equal(removeButton(), undefined);
    assert.ok(container.textContent?.includes("Standardversion 3"));
  } finally {
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = originalFetch;
    window.confirm = originalConfirm;
  }
});
