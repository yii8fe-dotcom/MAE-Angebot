import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../browserTestHarness.test";
import { chatTopic, discussInChat } from "../features/chat/chatDraft";
import { shortReferences, withReadingOrder } from "./requirementOrder";
import { readSession } from "./sessionState";
import type { Project, Requirement } from "../api/types";
import { WorkflowView } from "../features/workflow/WorkflowView";

const hash = (start: string) => "ref-" + start.padEnd(24, "0");
const same = (actual: unknown, expected: unknown) => assert.equal(JSON.stringify(actual), JSON.stringify(expected));
const requirement = (id: string, title: string, ...quotes: [string, string][]) => ({
  id, title, text: `${title} im Detail`, category: "Allgemein", priority: "Muss", source: "",
  evidence: quotes.map(([section_id, quote]) => ({ document_id: "ref", section_id, quote })),
}) as Requirement;

function project(requirements: Requirement[]) {
  return {
    id: "order-" + crypto.randomUUID(), name: "Ordnung", documents: [{
      id: "ref", name: "Lastenheft.pdf", kind: "reference", sha256: "", size: 0, warnings: [],
      reader: "pdf_extractor", page_count: 2, read_complete: true, reader_model: null,
      sections: [
        { id: "p1", label: "Seite 1", text: "Alpha muss.\nBeta muss.", page_number: 1 },
        { id: "p2", label: "Seite 2", text: "Gamma muss.", page_number: 2 },
      ],
    }],
    suppliers: [{ id: "s", name: "Lieferant B", document_id: "o" }], requirements, results: [],
    run: { status: "completed" },
  } as unknown as Project;
}

test("requirements follow the specification and carry the same short reference as the chat", () => {
  const stored = [
    requirement(hash("abcdef01"), "Gamma", ["p2", "Gamma muss."]),
    requirement("mandatory:m1", "Muss aus Excel"),
    requirement(hash("abcdef02"), "Beta", ["p1", "Beta   muss."]),
    requirement(hash("123456"), "Alpha", ["p2", "Gamma muss."], ["p1", "Alpha muss."]),
  ];
  const ordered = withReadingOrder(project(stored));
  same(ordered.requirements.map(r => r.title), ["Alpha", "Beta", "Gamma", "Muss aus Excel"]);
  same(ordered.requirements.map(r => r.reference), ["ref-12345600", "ref-abcdef02", "ref-abcdef01", "mandatory:m1"]);
  same(ordered.requirements.map(r => r.source_label), ["S. 1", "S. 1", "S. 2", null]);
  assert.equal(stored[0].title, "Gamma");
  assert.equal(shortReferences([stored[3]]).get(stored[3].id), "ref-123456");
  const catalogue = requirement("ref-ventil:01", "Ventil");
  assert.equal(shortReferences([catalogue, stored[0]]).get("ref-ventil:01"), "ref-ventil:01");
});

test("two offers with the same supplier name are told apart in the chat topic", () => {
  const req = { ...requirement(hash("11f3a9"), "Härte"), reference: "ref-11f3a9" };
  const suppliers = [{ id: "a", name: "Vektor", document_id: "x" }, { id: "b", name: "Vektor", document_id: "y" }];
  assert.equal(chatTopic(req, suppliers[1], suppliers), "ref-11f3a9 „Härte“ bei Vektor (supplier_id b): ");
  assert.equal(chatTopic(req, suppliers[1], suppliers.slice(1)), "ref-11f3a9 „Härte“ bei Vektor: ");
  const upper = [suppliers[0], { ...suppliers[1], name: "VEKTOR" }];
  assert.equal(chatTopic(req, upper[1], upper), "ref-11f3a9 „Härte“ bei VEKTOR (supplier_id b): ");
});

test("a workflow row shows the requirement first and its reference small, ready for the chat", () => {
  const ordered = withReadingOrder(project([requirement(hash("11f3a9"), "Oberflächenhärte", ["p1", "Alpha muss."])]));
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const discussed: Requirement[] = [];
  try {
    flushSync(() => root.render(<WorkflowView project={ordered} onDetail={() => {}} onDiscuss={r => discussed.push(r)} />));
    const title = container.querySelector(".workflow-title")!;
    assert.equal(title.firstElementChild?.textContent, "Oberflächenhärte");
    assert.equal(title.querySelector(".requirement-preview")?.textContent, "Oberflächenhärte im Detail");
    assert.equal(title.querySelector(".requirement-ref code")?.textContent, "ref-11f3a9");
    assert.ok(!title.textContent?.includes("Allgemein") && title.textContent?.includes("S. 1"));
    (container.querySelector('[aria-label="ref-11f3a9 im Chat besprechen"]') as HTMLButtonElement).click();
    same(discussed.map(r => r.reference), ["ref-11f3a9"]);
    const topic = chatTopic(discussed[0], ordered.suppliers[0]);
    assert.equal(topic, "ref-11f3a9 „Oberflächenhärte“ bei Lieferant B: ");
    discussInChat(ordered.id, topic);
    discussInChat(ordered.id, "Und noch etwas: ");
    assert.equal(readSession(`chat:${ordered.id}:current:question`, ""), `${topic.trimEnd()}\nUnd noch etwas: `);
  } finally {
    flushSync(() => root.unmount());
    container.remove();
  }
});
