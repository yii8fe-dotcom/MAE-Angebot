import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../../browserTestHarness.test";
import { ChatView } from "./ChatView";
import type { ComparisonController } from "../../shared/hooks/useComparison";
import type { Project } from "../../api/types";

test("completed chat answers can be downloaded and PDF errors are displayed", async () => {
  const project = {
    id: crypto.randomUUID(), name: "Test", revision: 1, documents: [], is_demo: false,
    run: { status: "completed", mode: "copilot", model: "fixture" },
  } as unknown as Project;
  const message = {
    id: "answer-1", conversation_id: "chat-1", question: "Frage", answer: "Antwort",
    status: "completed", model: "fixture", reasoning_effort: null, citations: [],
  };
  const chat = { source_key: "key", revision: 1, conversations: [], conversation: {
    id: "chat-1", revision: 1, source_key: "key", messages: [message],
  } };
  const state = {
    view: "chat", model: "fixture", modelOptions: { reasoning_effort: null, context_tier: "default" },
    connection: { models: [] },
  } as unknown as ComparisonController;
  const originalFetch = window.fetch;
  const originalCreate = URL.createObjectURL;
  const originalRevoke = URL.revokeObjectURL;
  const originalClick = HTMLAnchorElement.prototype.click;
  let download = "";
  let pdfRequests = 0;
  window.fetch = async (input) => {
    if (String(input).endsWith("/pdf")) {
      pdfRequests++;
      return pdfRequests === 1
        ? new Response(new Blob(["%PDF-1.4"], { type: "application/pdf" }))
        : Response.json({ detail: "PDF-Schrift fehlt." }, { status: 400 });
    }
    return Response.json(chat);
  };
  URL.createObjectURL = () => "blob:test-pdf";
  URL.revokeObjectURL = () => {};
  HTMLAnchorElement.prototype.click = function () { download = this.download; };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  try {
    flushSync(() => root.render(<ChatView state={state} project={project} />));
    for (let i = 0; i < 100 && !container.querySelector(".chat-pdf"); i++)
      await new Promise(resolve => setTimeout(resolve, 10));
    const button = container.querySelector<HTMLButtonElement>(".chat-pdf")!;
    assert.ok(button);
    flushSync(() => button.click());
    for (let i = 0; i < 100 && !download; i++) await new Promise(resolve => setTimeout(resolve, 10));
    assert.equal(download, "MAE-Chatantwort.pdf");
    for (let i = 0; i < 100 && button.disabled; i++) await new Promise(resolve => setTimeout(resolve, 10));
    flushSync(() => button.click());
    for (let i = 0; i < 100 && !container.querySelector('[role="alert"]'); i++)
      await new Promise(resolve => setTimeout(resolve, 10));
    assert.ok(container.querySelector('[role="alert"]')?.textContent?.includes("PDF-Schrift fehlt."));
    assert.equal(pdfRequests, 2);
  } finally {
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = originalFetch;
    URL.createObjectURL = originalCreate;
    URL.revokeObjectURL = originalRevoke;
    HTMLAnchorElement.prototype.click = originalClick;
  }
});
