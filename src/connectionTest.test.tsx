import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import test, { assert } from "./browserTestHarness.test";
import type { ConnectionTestState, TransportResult } from "./connectionTest";
import { ConnectionTestSection } from "./views/ConnectionView";

test("connection test sends the selected options once and polls through the transport verdict", async () => {
  const original = window.fetch;
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  let posts = 0, polls = 0;
  const idle: ConnectionTestState = { phase: "idle", current_transport: null, elapsed_seconds: 0, results: {}, verdict: "" };
  const http: TransportResult = {
    transport: "http", success: false, first_sdk_event_seconds: 1, first_content_seconds: null,
    total_seconds: 36, longest_silence_seconds: 35, delivered_silence_seconds: 0, drops: 1, drop_silences_seconds: [35],
    provider_failure_reason: "transport_interrupted", cleanup_failed: false, transport_report: {}, verdict: "HTTP wurde nach etwa 35 s Funkstille getrennt.",
  };
  const ws: TransportResult = {
    ...http, transport: "websocket", success: true, first_content_seconds: 51, total_seconds: 52,
    longest_silence_seconds: 50, delivered_silence_seconds: 50, drops: 0, drop_silences_seconds: [],
    provider_failure_reason: null, verdict: "WebSocket mit Ping hielt 50 s Funkstille aus.",
  };
  const running: ConnectionTestState = { ...idle, phase: "running", current_transport: "http" };
  window.fetch = async (input, init) => {
    assert.equal(String(input), "/api/copilot/connection-test");
    if (init?.method === "POST") {
      posts++;
      const body = JSON.parse(String(init.body));
      assert.equal(body.project_id, "p");
      assert.equal(body.model, "selected");
      assert.equal(body.options.reasoning_effort, "high");
      return Response.json(running, { status: 202 });
    }
    if (!posts) return Response.json(idle);
    polls++;
    if (polls === 1) return Response.json({ ...running, elapsed_seconds: 37, current_transport: "websocket", results: { http } });
    return Response.json({ ...idle, phase: "completed", results: { http, websocket: ws }, verdict: http.verdict + " " + ws.verdict });
  };
  const button = () => container.querySelector("button")!;
  const render = (configured: boolean, analysisRunning: boolean) => flushSync(() => root.render(
    <ConnectionTestSection projectId="p" configured={configured} analysisRunning={analysisRunning}
      model="selected" options={{ reasoning_effort: "high", context_tier: "default" }} />
  ));
  async function until(check: () => boolean) {
    const end = Date.now() + 5000;
    while (!check() && Date.now() < end) await new Promise(resolve => setTimeout(resolve, 20));
    assert.ok(check());
  }
  try {
    render(false, false);
    assert.ok(button().disabled);
    render(true, true);
    assert.ok(button().disabled);
    render(true, false);
    await until(() => !button().disabled);
    assert.ok(container.textContent?.includes("synthetische Zahlen"));
    flushSync(() => button().click());
    await until(() => !!container.textContent?.includes("WebSocket läuft seit") && !!container.textContent?.includes("Gesamtzeit 37 s"));
    assert.ok(button().disabled);
    assert.ok(container.textContent?.includes("Abbrüche bisher: 1"));
    await until(() => !!container.textContent?.includes(ws.verdict));
    assert.equal(container.querySelectorAll("details").length, 2);
    assert.equal(posts, 1);
    assert.ok(!button().disabled);
  } finally {
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = original;
  }
});
