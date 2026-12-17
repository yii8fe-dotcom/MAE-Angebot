import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import test, { assert } from "./browserTestHarness.test";
import App from "./App";
import { startModelProblem } from "./shared/modelOptions";
import { runDefaults } from "./shared/workspaceSession";
import type { AnalysisDefaults } from "./shared/workspaceSession";
import type { Project } from "./api/types";

const weights = { id: "w", name: "Standard", mode: "direct", main: { quality: .4, performance: .3, service: .1, supplier: .2 }, sub: {},
  rules: { supplier_min: 0, fixed_main: {} }, pairwise_main: {}, pairwise_sub: {} };
const profile = { id: "machine", name: "Montageanlage", criteria: [], mandatory: [], requirements: [], weights };
function project(name: string): Project {
  return { id: crypto.randomUUID(), name, revision: 1, is_demo: false, requirements: [],
    documents: ["reference", "offer"].map(kind => ({ id: kind, kind, name: kind + ".txt",
      reader: "text", read_complete: true, sections: [], page_count: 0, warnings: [] })),
    results: [], suppliers: [{ id: "a", name: "Lieferant A", document_id: "offer" }],
    run: { mode: null, status: "idle", stage: "comparing", updated_at: new Date().toISOString() },
    matrix: { template: { profiles: [profile] }, profile_id: profile.id, criteria: [], mandatory: [],
      mandatory_reviews: [], scores: [], max_malus: .05, history: [], scenarios: [weights], active_scenario_id: "w", revision: 1 },
  } as unknown as Project;
}
async function until(check: () => boolean) {
  for (let i = 0; i < 150; i++) {
    if (check()) return;
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  throw new Error("Erwarteter Zustand im Startablauf fehlt.");
}

test("upload opens the start dialog, preserves settings and reuses only explicit profile consent", async () => {
  const original = window.fetch;
  let current = project("Vorhandener Vergleich");
  let defaults: AnalysisDefaults | null = null;
  let consent = false;
  const starts: { consent: boolean; consent_scope: string; model: string; reasoning_effort: string }[] = [];
  const models = [{ id: "preferred", name: "Mein Modell", vision: true, supported_reasoning_efforts: ["high"] }];
  window.fetch = async (input, init) => {
    const path = String(input);
    if (path.endsWith("/copilot/status")) return Response.json({
      configured: true, connected: false, models: [], start_defaults: defaults, profile_consent: consent,
    });
    if (path.endsWith("/copilot/check")) return Response.json({ configured: true, connected: true, models });
    if (path.endsWith("/start-preview")) return Response.json({ settings_changed: false, results_kept: 0, pending_pairs: 1, pages_to_read: 0 });
    if (path.endsWith("/start-defaults")) { defaults = JSON.parse(String(init?.body)); return Response.json({ saved: true }); }
    if (path.endsWith("/matrix/standard")) return Response.json({ revision: 1, profiles: [profile] });
    if (path.endsWith("/import")) {
      const data = init?.body as FormData;
      assert.ok(!data.has("model") && !data.has("consent"));
      assert.equal(data.get("profile_id"), profile.id);
      assert.ok(data.get("reference") instanceof File && data.get("offers") instanceof File);
      current = project(String(data.get("name")));
      return Response.json(current);
    }
    if (path.endsWith("/start")) {
      assert.equal(path, `/api/projects/${current.id}/start`);
      const body = JSON.parse(String(init?.body)); starts.push(body);
      if (body.consent_scope === "profile" && !consent) return Response.json({ detail: "Freigabe widerrufen" }, { status: 412 });
      consent = true;
      current = { ...current, run: { ...current.run, mode: "copilot", model: body.model, status: "running" } };
      return Response.json(current);
    }
    if (path.endsWith("/api/projects")) return Response.json([]);
    if (path.endsWith("/desktop/status")) return Response.json({ desktop: false });
    if (path.endsWith("/decision")) return Response.json({ complete: false, warnings: [], rows: [] });
    if (path.endsWith("/chat")) return Response.json({ conversations: [], conversation: null });
    if (path.includes("summary=true")) return Response.json(current);
    throw new Error("Unerwartete Anfrage " + path);
  };
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container);
  const button = (text: string) => [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === text)!;
  const click = (b: HTMLButtonElement) => flushSync(() => b.click());
  function select(id: string, value: string) {
    const element = container.querySelector<HTMLSelectElement>("#" + id)!;
    flushSync(() => { element.value = value; element.dispatchEvent(new Event("change", { bubbles: true })); });
  }
  async function upload(name: string) {
    click(button("Neuer Vergleich"));
    await until(() => !!container.querySelector("#machine-type:not(:disabled)") &&
      container.querySelectorAll('input[type="file"]:not(:disabled)').length === 2);
    const input = container.querySelector<HTMLInputElement>("#project-name")!;
    flushSync(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, name);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    select("machine-type", profile.id);
    for (const file of container.querySelectorAll<HTMLInputElement>('input[type="file"]')) {
      const transfer = new DataTransfer();
      const name = file.multiple ? "angebot" : "referenz";
      transfer.items.add(new File([name], name + ".txt"));
      flushSync(() => { file.files = transfer.files; file.dispatchEvent(new Event("change", { bubbles: true })); });
    }
    assert.ok(!button("Vergleich anlegen").disabled);
    click(button("Vergleich anlegen"));
    await until(() => !!button("Analyse starten"));
  }
  try {
    flushSync(() => root.render(<App />));
    await until(() => container.textContent!.includes("Vorhandener Vergleich"));
    click(button("Copilot verbinden"));
    click(button("Verbindung prüfen"));
    await until(() => !!container.querySelector("#model"));
    select("model", "preferred");
    select("evaluation-effort", "high");
    await upload("Erster Vergleich");
    assert.equal(starts.length, 0);
    assert.equal(container.querySelector("dialog #model"), null);
    assert.ok(container.querySelector("dialog")!.textContent!.includes("Mein Modell"));
    assert.ok(button("Analyse starten").disabled);
    flushSync(() => container.querySelector<HTMLInputElement>('dialog input[value="remember"]')!.click());
    click(button("Analyse starten"));
    await until(() => starts.length === 1 && !container.querySelector("dialog"));
    assert.equal(starts[0].consent, true);
    assert.equal(starts[0].consent_scope, "remember");
    assert.equal(starts[0].model, "preferred");
    assert.equal(starts[0].reasoning_effort, "high");
    // A new app instance receives an unchecked connection and the server-side defaults.
    flushSync(() => root.render(null));
    current = project("Neustart");
    flushSync(() => root.render(<App />));
    await until(() => container.textContent!.includes("Neustart"));
    await upload("Zweiter Vergleich");
    await until(() => !button("Analyse starten").disabled);
    assert.equal(container.querySelector("dialog .consent-field"), null);
    assert.equal(container.querySelector("dialog #model"), null);
    click(button("Ändern"));
    assert.equal(container.querySelector<HTMLSelectElement>("dialog #model")!.value, "preferred");
    click(button("Auswahl schließen"));
    click(button("Analyse starten"));
    await until(() => starts.length === 2 && !container.querySelector("dialog"));
    assert.equal(starts[1].consent_scope, "profile");
    assert.equal(starts[1].consent, true);
    assert.equal(starts[1].reasoning_effort, "high");
    await upload("Nach Widerruf in anderem Fenster");
    consent = false;
    click(button("Analyse starten"));
    await until(() => !!container.querySelector("dialog .consent-field input"));
    assert.ok(button("Analyse starten").disabled);
  } finally {
    flushSync(() => root.unmount()); container.remove(); window.fetch = original;
  }
});

const preview = { settings_changed: false, results_kept: 2, pending_pairs: 3, pages_to_read: 4 };

function mountComparison(p: Project, respond?: (path: string, init?: RequestInit) => Response | Promise<Response> | undefined) {
  const original = window.fetch;
  window.fetch = async (input, init) => {
    const path = String(input);
    const custom = respond?.(path, init);
    if (custom) return custom;
    if (path.includes("summary=true")) return Response.json(p);
    if (path.endsWith("/decision")) return Response.json({ rows: [], warnings: [], complete: false });
    if (path.endsWith("/copilot/status")) return Response.json({ configured: true, connected: true,
      models: ["a", "b", "c"].map(id => ({ id, name: id, vision: true })), start_defaults: { ...runDefaults(), model: "a" } });
    if (path.endsWith("/start-preview")) return Response.json(preview);
    if (path.endsWith("/start-defaults")) return Response.json({ saved: true });
    if (path.endsWith("/api/projects")) return Response.json([]);
    if (path.endsWith("/desktop/status")) return Response.json({ desktop: false });
    if (path.endsWith("/chat")) return Response.json({ conversations: [], conversation: null });
    throw Error("Unerwartete Anfrage " + path);
  };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  flushSync(() => root.render(<App />));
  return { container,
    click(label: string, scope: ParentNode = container) {
      const button = [...scope.querySelectorAll("button")].find(b => b.textContent?.trim() === label);
      if (!button || button.disabled) throw Error("Aktion fehlt: " + label);
      flushSync(() => button.click());
    },
    close() { flushSync(() => root.unmount()); container.remove(); window.fetch = original; },
  };
}

function choose(select: HTMLSelectElement, value: string) {
  flushSync(() => { select.value = value; select.dispatchEvent(new Event("change", { bubbles: true })); });
}
function selectFiles(input: HTMLInputElement, ...files: File[]) {
  const transfer = new DataTransfer();
  files.forEach(file => transfer.items.add(file));
  flushSync(() => { input.files = transfer.files; input.dispatchEvent(new Event("change", { bubbles: true })); });
}

test("stale scores open the start overview from comparison and ranking, with consent covering supplier notes", async () => {
  const p = project("Notizen");
  p.analysis = { scores_outdated: ["Interne Lieferanteninformationen zu A geändert"] };
  p.suppliers[0].internal_notes = "Erfahrung";
  const app = mountComparison(p);
  try {
    await until(() => !!app.container.querySelector(".matrix-toolbar"));
    app.click("Punkte neu berechnen");
    assert.ok(app.container.querySelector("dialog")?.textContent?.includes("interne Lieferanteninformationen werden an GitHub Copilot übertragen"));
    app.click("Zurück");
    app.click("Entscheidungsmatrix");
    const ranking = app.container.querySelector(".decision-stack")!;
    assert.ok(ranking.textContent?.includes("Punkte veraltet"));
    app.click("Punkte neu berechnen", ranking);
    assert.ok(app.container.querySelector("dialog[open]"));
  } finally { app.close(); }
});

test("original evidence opens its historical PDF page or text section and returns to the expanded assessment", async () => {
  const p = project("Quellen");
  const source = p.documents[1];
  source.sections = [{ id: "abs1", label: "Einleitung", text: "A" }, { id: "abs2", label: "Nachweis", text: "B" }];
  p.documents.push({ ...source, id: "old", name: "Alt.pdf", active: false, page_count: 4,
    sections: [{ id: "p3", label: "Seite 3", text: "Altstand" }] });
  p.requirements = [{ id: "r", priority: "Soll", title: "Service", text: "Vor Ort", source: "", category: "" }];
  p.results = [{ supplier_id: "a", requirement_id: "r", status: "fulfilled", clarification: "", evidence: [
    { document_id: "old", section_id: "p3", quote: "Altstand" }, { document_id: source.id, section_id: "abs2", quote: "B" },
  ] }] as Project["results"];
  const app = mountComparison(p);
  try {
    await until(() => !!app.container.querySelector(".assessment-cell"));
    flushSync(() => app.container.querySelector<HTMLButtonElement>(".assessment-cell")!.click());
    const assessment = app.container.querySelector("dialog")!;
    app.click("Original öffnen", assessment);
    const original = () => app.container.querySelector<HTMLDialogElement>('dialog[aria-label="Dokument und Quelle"]')!;
    assert.ok(original().querySelector("img")?.getAttribute("src")?.endsWith("/documents/old/pages/3"));
    flushSync(() => original().querySelector<HTMLButtonElement>('button[aria-label="Nächste PDF-Seite"]')!.click());
    const closeSource = () => flushSync(() => original().querySelector<HTMLButtonElement>('button[aria-label="Schließen"]')!.click());
    closeSource();
    app.click("Original öffnen", assessment);
    assert.ok(original().textContent?.includes("Seite 3 von 4"));
    closeSource();
    const more = assessment.querySelector<HTMLDetailsElement>("details.decision-details")!;
    more.querySelector("summary")!.click();
    app.click("Original öffnen", more);
    assert.equal(original().querySelector('[aria-current="location"] h4')?.textContent, "Nachweis");
    closeSource();
    assert.ok(assessment.open && more.open && assessment.textContent?.includes("Service"));
  } finally { app.close(); }
});

test("start preview debounces model changes and a failed preview still permits the identical start settings", async () => {
  const p = project("Vorschau");
  const requests: Record<string, unknown>[] = [];
  let started: Record<string, unknown> | undefined;
  const app = mountComparison(p, (path, init) => {
    if (path.endsWith("/start-preview")) {
      assert.equal(init?.method, "POST");
      requests.push(JSON.parse(String(init?.body)));
      return requests.length === 1 ? Response.json({ ...preview, settings_changed: true }) : new Response(null, { status: 503 });
    }
    if (path.endsWith("/start")) { started = JSON.parse(String(init?.body)); return Response.json(p); }
  });
  try {
    await until(() => !!app.container.querySelector(".matrix-toolbar"));
    app.click("Mit Copilot analysieren");
    const dialog = app.container.querySelector("dialog")!;
    await until(() => !!dialog.textContent?.includes("Bleibt erhalten: 2 Einzelurteile · Neu zu prüfen: 3 · PDF-Seiten zu lesen: 4"));
    assert.ok(dialog.textContent?.includes("Geänderte Einstellungen: bisherige Einzelurteile werden neu erstellt."));
    assert.ok(!dialog.textContent?.includes("interne Lieferanteninformationen"));
    app.click("Ändern", dialog);
    choose(dialog.querySelector("#model")!, "b");
    choose(dialog.querySelector("#model")!, "c");
    await until(() => !!dialog.textContent?.includes("Vorschau nicht verfügbar"));
    assert.equal(requests.length, 2);
    assert.equal(requests[1].model, "c");
    flushSync(() => dialog.querySelector<HTMLInputElement>('input[value="once"]')!.click());
    app.click("Analyse starten", dialog);
    await until(() => !!started);
    assert.equal(JSON.stringify({ ...requests[1], consent: true }), JSON.stringify(started));
  } finally { app.close(); }
});

test("document upload explains the affected suppliers, proposes an editable name and offers both next steps", async () => {
  const p = project("Nachtrag");
  const names: FormDataEntryValue[] = [];
  const app = mountComparison(p, (path, init) => {
    if (path.endsWith("/documents") && init?.method === "POST") {
      const data = init.body as FormData;
      names.push(data.get("name") ?? "");
      if (!data.has("supplier_id") && data.get("kind") === "offer") {
        p.suppliers.push({ id: "b", name: String(data.get("name")), document_id: "b-doc" });
      }
      return Response.json(p);
    }
  });
  try {
    await until(() => !!app.container.querySelector(".matrix-toolbar"));
    app.click("Dokumente öffnen");
    app.click("Dokument hinzufügen");
    const dialog = () => app.container.querySelector("dialog")!;
    assert.ok(dialog().textContent?.includes("Einzelurteile von Lieferant A"));
    choose(dialog().querySelectorAll("select")[2], "offer");
    assert.ok(dialog().textContent?.includes("Einzelurteile von Lieferant A"));
    choose(dialog().querySelector("select")!, "reference");
    assert.ok(dialog().textContent?.includes("alle Einzelurteile"));
    choose(dialog().querySelector("select")!, "offer");
    choose(dialog().querySelectorAll("select")[1], "");
    const file = () => dialog().querySelector<HTMLInputElement>('input[type="file"]')!;
    await until(() => !file().disabled);
    selectFiles(file(), new File(["A"], "Firma Nord.docx"));
    const name = dialog().querySelector<HTMLInputElement>("input[maxlength]")!;
    assert.equal(name.value, "Firma Nord");
    flushSync(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(name, "Nord GmbH");
      name.dispatchEvent(new Event("input", { bubbles: true }));
    });
    app.click("Dokument übernehmen", dialog());
    await until(() => !!dialog().textContent?.includes("Analyse vorbereiten"));
    assert.equal(names[0], "Nord GmbH");
    app.click("Fertig", dialog());
    assert.equal(dialog(), null);
    app.click("Dokument hinzufügen");
    await until(() => !file().disabled);
    selectFiles(file(), new File(["Zusatz"], "Anlage.txt"));
    app.click("Dokument übernehmen", dialog());
    await until(() => !!dialog().textContent?.includes("Analyse vorbereiten"));
    app.click("Analyse vorbereiten", dialog());
    assert.equal(dialog().getAttribute("aria-label"), "Analyse mit GitHub Copilot starten");
  } finally { app.close(); }
});

test("offer selection appends distinct files, retains valid offers on errors and removes individual entries", async () => {
  const app = mountComparison(project("Angebote"), path => path.endsWith("/matrix/standard") ? Response.json({ revision: 1, profiles: [profile] }) : undefined);
  try {
    await until(() => !!app.container.querySelector(".matrix-toolbar"));
    app.click("Neuer Vergleich");
    const input = app.container.querySelector<HTMLInputElement>('input[type="file"][multiple]')!;
    await until(() => !input.disabled);
    const offer = (name: string, text = "A", stamp = 1) => new File([text], name, { lastModified: stamp });
    const entries = () => app.container.querySelectorAll(".selected-files li");
    selectFiles(input, offer("Nord.txt"));
    selectFiles(input, offer("Nord.txt"), offer("Nord.txt", "B", 2), offer("Nord.txt", "BB"));
    assert.equal(entries().length, 3);
    selectFiles(input, offer("Leer.txt", ""));
    assert.equal(entries().length, 3);
    assert.ok(app.container.querySelector("dialog [role=alert]")?.textContent?.includes("Inhalt"));
    selectFiles(input, ...Array.from({ length: 5 }, (_, i) => offer(i + ".pdf")));
    assert.equal(entries().length, 8);
    selectFiles(input, offer("neuntes.pdf"));
    assert.equal(entries().length, 8);
    assert.ok(app.container.querySelector("dialog [role=alert]")?.textContent?.includes("acht"));
    flushSync(() => entries()[0].querySelector("button")!.click());
    assert.equal(entries().length, 7);
    selectFiles(input, offer("neuntes.pdf"));
    assert.equal(entries().length, 8);
    assert.ok(entries()[7].textContent?.includes("neuntes.pdf"));
    while (entries().length) flushSync(() => entries()[0].querySelector("button")!.click());
    flushSync(() => app.container.querySelector<HTMLButtonElement>('dialog button[aria-label="Schließen"]')!.click());
  } finally { app.close(); }
});

test("a missing catalogue choice or document image capability requires correcting the start configuration", () => {
  const p = project("Bildvergleich");
  const connection = { configured: true, connected: true, message: "", models: [
    { id: "text", name: "Textmodell", vision: false }, { id: "vision", name: "Lesemodell", vision: true },
  ] };
  const options = { ...runDefaults(), model: "text" };
  assert.equal(startModelProblem(connection, options, p), "");
  p.documents = [{ reader: "copilot_vision", active: true }] as Project["documents"];
  assert.ok(startModelProblem(connection, options, p).includes("Bildverständnis"));
  assert.equal(startModelProblem(connection, { ...options, readerModel: "vision" }, p), "");
  assert.ok(startModelProblem(connection, { ...options, model: "entfernt" }, p).includes("nicht mehr verfügbar"));
  assert.ok(startModelProblem(connection, { ...options, model: "vision", mappingModel: "entfernt" }, p).includes("Zuordnungsmodell"));
  assert.ok(startModelProblem(connection, { ...options, model: "vision", scoringModel: "entfernt" }, p).includes("Punktemodell"));
  p.documents[0].read_complete = true;
  p.documents[0].reader_model = "alter-leser";
  assert.equal(startModelProblem(connection, { ...options, readerModel: "alter-leser" }, p), "");
});
