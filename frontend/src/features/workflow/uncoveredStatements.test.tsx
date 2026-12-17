import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../../browserTestHarness.test";
import type { Project, UncoveredStatement, UncoveredStatements } from "../../api/types";
import { UncoveredStatementsPanel } from "./UncoveredStatements";

const place = (number: number): UncoveredStatement => ({
  document_id: "lh", document_name: "Lastenheft.pdf", section_id: `p${number}`, label: `Seite ${number}`,
  text: `Die Anlage ${number} muss leise sein.`, reason: number % 2 ? "binding" : "measure",
});
const project = (status = "completed") => ({
  id: "a", revision: 1, requirements: [], suppliers: [], results: [], run: { status },
  documents: [{
    id: "lh", name: "Lastenheft.pdf", kind: "reference", reader: "copilot_vision", page_count: 30, read_complete: true, warnings: [],
    sections: [{ id: "p2", label: "Seite 2", text: "Inhalt der zweiten Seite" }],
  }],
}) as unknown as Project;

async function mounted(answer: UncoveredStatements, value: Project, body: (container: HTMLElement) => Promise<void>) {
  const original = window.fetch;
  window.fetch = async input => {
    assert.equal(String(input), "/api/projects/a/uncovered-statements");
    return Response.json(answer);
  };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  try { flushSync(() => root.render(<UncoveredStatementsPanel project={value} />)); await body(container); }
  finally { flushSync(() => root.unmount()); container.remove(); window.fetch = original; }
}
async function until(condition: () => boolean) {
  for (let i = 0; i < 500 && !condition(); i++) await new Promise(r => setTimeout(r, 10));
  assert.ok(condition());
}
const button = (container: ParentNode, label: string) =>
  [...container.querySelectorAll("button")].find(item => item.textContent === label);

test("places without a requirement are listed and open their page", async () => {
  const places = Array.from({ length: 25 }, (_, index) => place(index + 1));
  await mounted({ available: true, checked: 90, places }, project(), async container => {
    await until(() => !!container.querySelector("summary"));
    assert.ok(container.querySelector("summary")!.textContent!.includes("25 von 90"));
    assert.equal(container.querySelectorAll("li").length, 20);
    assert.ok(container.querySelector("li")!.textContent!.includes("Vorgabe"));
    container.querySelector("details")!.open = true;
    flushSync(() => button(container, "Alle 25 Stellen anzeigen")!.click());
    assert.equal(container.querySelectorAll("li").length, 25);
    flushSync(() => button(container, "Seite 2")!.click());
    await until(() => document.body.textContent!.includes("Inhalt der zweiten Seite"));
  });
});

test("a complete coverage is confirmed, missing data and a running analysis show nothing", async () => {
  await mounted({ available: true, checked: 12, places: [] }, project(), async container => {
    await until(() => container.textContent!.includes("Alle 12 Vorgaben"));
  });
  for (const [answer, value] of [
    [{ available: false, checked: 0, places: [] }, project()],
    [{ available: true, checked: 3, places: [place(1)] }, project("running")],
  ] as const) {
    await mounted(answer as UncoveredStatements, value, async container => {
      await new Promise(r => setTimeout(r, 50));
      assert.equal(container.textContent, "");
    });
  }
});
