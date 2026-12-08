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

function editValue(input: HTMLInputElement, value: string) {
  flushSync(() => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

test("a new machine type is created from a basis and selected", async () => {
  const weights = { id: "w", name: "Standard", mode: "direct" as const,
    main: { quality: .4, performance: .3, service: .1, supplier: .2 }, sub: {},
    rules: { supplier_min: 0, fixed_main: {} }, pairwise_main: {}, pairwise_sub: {} };
  const general: StandardProfile = { id: "cgp-01", name: "00_General", custom: false,
    criteria: [], mandatory: [], requirements: [], weights };
  const assembly: StandardProfile = { ...general, id: "cgp-02", name: "01_Montage" };
  const created: StandardProfile = { ...assembly, id: "eigen-2", name: "Prüfzelle", custom: true };
  let catalogue: StandardCatalogue = { revision: 2, source: "CGP", profiles: [general, assembly] };
  const posts: { name: string; base_profile_id: string; standard_revision: number }[] = [];
  let catalogueLoads = 0;
  const originalFetch = window.fetch;
  window.fetch = async (input, init) => {
    const path = String(input);
    if (path === "/api/matrix/standard") {
      catalogueLoads++;
      return Response.json(catalogue);
    }
    if (path === "/api/matrix/profiles" && init?.method === "POST") {
      posts.push(JSON.parse(String(init.body)));
      if (posts.length === 1) {
        // Somebody changed the standard meanwhile; the reload must pick up revision 3.
        catalogue = { ...catalogue, revision: 3 };
        return Response.json(
          { detail: "Der Standard wurde inzwischen geändert. Bitte neu laden und erneut versuchen." },
          { status: 400 });
      }
      catalogue = { ...catalogue, revision: 4, profiles: [general, assembly, created] };
      return Response.json({ revision: 4, profile_id: "eigen-2", name: "Prüfzelle" });
    }
    throw new Error(`Unexpected request: ${init?.method ?? "GET"} ${path}`);
  };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const machine = () => container.querySelector<HTMLSelectElement>("#machine-type")!;
  const typeForm = () => container.querySelector<HTMLElement>(".new-machine-type");
  const nameInput = () => container.querySelector<HTMLInputElement>("#new-machine-type-name")!;
  const basis = () => container.querySelector<HTMLSelectElement>("#new-machine-type-base")!;
  const button = (label: string) => [...container.querySelectorAll("button")]
    .find(b => b.textContent?.trim() === label);
  function select(value: string) {
    flushSync(() => {
      machine().value = value;
      machine().dispatchEvent(new Event("change", { bubbles: true }));
    });
  }
  let submits = 0;
  const countSubmit = () => { submits++; };
  try {
    flushSync(() => root.render(<UploadDialog onClose={() => {}} onImport={() => {}} onDemo={() => {}} />));
    await until(() => machine().options.length === 3 && !machine().disabled);
    container.querySelector("form")!.addEventListener("submit", countSubmit);
    select("");
    assert.equal(typeForm(), null);

    flushSync(() => button("Neuen Maschinentyp anlegen")!.click());
    assert.ok(typeForm());
    assert.equal(basis().value, "cgp-01");
    assert.equal([...basis().options].map(o => o.value).join(), "cgp-01,cgp-02");
    editValue(nameInput(), "Wird verworfen");
    flushSync(() => button("Abbrechen")!.click());
    assert.equal(typeForm(), null);
    assert.equal(posts.length, 0);

    select("cgp-02");
    flushSync(() => button("Neuen Maschinentyp anlegen")!.click());
    assert.equal(basis().value, "cgp-02");
    assert.equal(nameInput().value, "");
    assert.equal(nameInput().maxLength, 120);
    assert.ok(button("Anlegen")!.disabled);

    editValue(nameInput(), "00_general");
    flushSync(() => button("Anlegen")!.click());
    await until(() => !!typeForm()?.querySelector('[role="alert"]'));
    await until(() => !!container.textContent?.includes("Standardversion 3") && !machine().disabled);
    assert.ok(typeForm()!.querySelector('[role="alert"]')!.textContent?.includes("inzwischen geändert"));
    assert.equal(JSON.stringify(posts[0]),
      JSON.stringify({ name: "00_general", base_profile_id: "cgp-02", standard_revision: 2 }));
    assert.equal(nameInput().value, "00_general");
    assert.equal(basis().value, "cgp-02");
    assert.equal(machine().value, "cgp-02");
    assert.equal(catalogueLoads, 2);

    editValue(nameInput(), "Prüfzelle");
    const enter = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    flushSync(() => nameInput().dispatchEvent(enter));
    assert.ok(enter.defaultPrevented);
    await until(() => machine().options.length === 4 && machine().value === "eigen-2" && !machine().disabled);
    assert.equal(JSON.stringify(posts[1]),
      JSON.stringify({ name: "Prüfzelle", base_profile_id: "cgp-02", standard_revision: 3 }));
    assert.equal(posts.length, 2);
    assert.equal(submits, 0);
    assert.equal(typeForm(), null);
    assert.equal(machine().options[3].textContent, "Prüfzelle · Eigenes Profil");
    assert.ok(container.textContent?.includes("Standardversion 4"));
    assert.ok(container.textContent?.includes("Eigenes Profil auf diesem Computer."));
    assert.ok(button("Neuen Maschinentyp anlegen"));
    select("");
  } finally {
    container.querySelector("form")?.removeEventListener("submit", countSubmit);
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = originalFetch;
  }
});
