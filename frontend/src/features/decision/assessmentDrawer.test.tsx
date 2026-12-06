import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import test, { assert } from "../../browserTestHarness.test";
import { AssessmentDrawer } from "./AssessmentDrawer";
import type { Doc, Project } from "../../api/types";

function mountDrawer() {
  const supplier = { id: "s1", name: "Firma A", document_id: "d1" };
  const requirement = { id: "r1", priority: "Muss", title: "Service", text: "Service vor Ort", category: "", source: "" };
  const result = {
    supplier_id: "s1", requirement_id: "r1", status: "partial",
    rationale: "Service ist nur teilweise belegt.", clarification: "",
    evidence: [
      { document_id: "d1", section_id: "a", quote: "A".repeat(400) },
      { document_id: "d1", section_id: "b", quote: "B".repeat(400) + " Ende" },
      { document_id: "d1", section_id: "c", quote: "Abschluss" },
    ],
  };
  const project = {
    id: crypto.randomUUID(), suppliers: [supplier], requirements: [requirement], results: [result],
    documents: [{ id: "d1", name: "Angebot.pdf", sections: ["a", "b", "c"].map(id => ({ id, label: id })) }],
    run: { status: "completed" },
  } as unknown as Project;
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const render = (onDocument: (doc: Doc) => void = () => {}) => flushSync(() => root.render(
    <AssessmentDrawer project={project} detail={{ requirement, supplier }} onClose={() => {}}
      onUpdate={() => {}} onDocument={onDocument} />,
  ));
  return { container, result, render, cleanup() { flushSync(() => root.unmount()); container.remove(); } };
}

test("assessment separates reference context from supplier questions and preserves the review text", () => {
  const { container, render, result, cleanup } = mountDrawer();
  const prefix = "Ungeklärter Referenzkontext:";
  try {
    result.clarification = `Welche Frist gilt?\r\n${prefix} Standort fehlt.\n\nWer ist erreichbar?\n${prefix} Schicht unklar.`;
    render();
    const blocks = container.querySelectorAll(".clarification");
    assert.equal(blocks.length, 2);
    assert.equal(blocks[0].querySelector("h4")?.textContent, "Anforderung unklar");
    assert.equal([...blocks[0].querySelectorAll("p")].map(p => p.textContent).join("|"), "Standort fehlt.|Schicht unklar.");
    assert.equal(blocks[1].querySelector("h4")?.textContent?.trim(), "Mit dem Lieferanten klären");
    assert.equal([...blocks[1].querySelectorAll("p")].map(p => p.textContent).join("|"), "Welche Frist gilt?|Wer ist erreichbar?");
    assert.ok(container.textContent?.includes("Erst die manuelle Bestätigung schließt den Lieferanten aus"));
    const edit = [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === "Fachlich prüfen / korrigieren")!;
    flushSync(() => edit.click());
    const label = [...container.querySelectorAll("label")].find(l => l.textContent?.includes("Klärungsbedarf"));
    assert.equal(label?.querySelector("textarea")?.value, result.clarification.replaceAll("\r\n", "\n"));
    result.clarification = prefix + " Standort fehlt.";
    render();
    assert.equal(container.querySelectorAll(".clarification").length, 1);
    assert.equal(container.querySelector(".clarification h4")?.textContent, "Anforderung unklar");
    result.clarification = prefix + "  \n  ";
    render();
    assert.equal(container.querySelectorAll(".clarification").length, 0);
  } finally { cleanup(); }
});

test("assessment discloses additional evidence, full quotes and the original source", () => {
  const { container, render, result, cleanup } = mountDrawer();
  let opened = "";
  try {
    render(doc => { opened = doc.id; });
    const first = container.querySelector(".evidence-card")!;
    assert.equal(first.closest("details"), null);
    assert.equal(first.querySelector("blockquote")?.textContent, result.evidence[0].quote);
    const more = container.querySelector("details")!;
    const summary = more.querySelector("summary")!;
    assert.equal(summary.textContent, "2 weitere Belege anzeigen");
    assert.ok(!more.open);
    summary.click();
    assert.ok(more.open && more.innerText.includes("Abschluss"));
    const quote = more.querySelector("blockquote")!;
    const toggle = quote.querySelector("button")!;
    assert.ok(quote.textContent?.startsWith("B".repeat(400) + "…"));
    assert.ok(!quote.textContent?.includes("Ende"));
    assert.equal(toggle.textContent, "Mehr anzeigen");
    flushSync(() => toggle.click());
    assert.ok(quote.textContent?.startsWith(result.evidence[1].quote));
    assert.equal(toggle.textContent, "Weniger anzeigen");
    flushSync(() => toggle.click());
    assert.ok(!quote.textContent?.includes("Ende"));
    more.querySelector<HTMLButtonElement>(".evidence-card > button")!.click();
    assert.equal(opened, "d1");
    summary.click();
    assert.ok(!more.open);
  } finally { cleanup(); }
});
