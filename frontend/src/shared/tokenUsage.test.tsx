import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../browserTestHarness.test";
import { TokenUsage } from "./components/TokenUsage";
import type { TokenTotals, TokenUsageSummary } from "../api/types";

const totals = (values: Partial<TokenTotals> = {}): TokenTotals => ({
  calls: 0, incomplete_calls: 0, input_tokens: 0, output_tokens: 0, cache_read_tokens: 0,
  reasoning_tokens: 0, total_tokens: 0, credits: null, credit_calls: 0, areas: [], ...values,
});
const summary = (comparison: TokenTotals, today = comparison, month = today): TokenUsageSummary =>
  ({ available: true, since: "2026-12-15T09:00:00+00:00", comparison, today, month });

async function waitFor(condition: () => boolean, ms = 4000) {
  for (let i = 0; i < ms / 10 && !condition(); i++) await new Promise(r => setTimeout(r, 10));
  assert.ok(condition());
}

async function mounted(
  answer: (projectId: string) => Response,
  body: (container: HTMLElement, show: (projectId: string) => void) => Promise<void>,
) {
  const original = window.fetch;
  window.fetch = async input => answer(new URL(String(input), location.href).searchParams.get("project_id") ?? "");
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const show = (id: string) => flushSync(() => root.render(<TokenUsage key={id} projectId={id} />));
  try { await body(container, show); }
  finally {
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = original;
  }
}
const label = (container: HTMLElement) => container.querySelector("summary")?.textContent ?? "";

test("the token indicator rises while the app runs and keeps its value when the server is away", async () => {
  let requests = 0;
  await mounted(() => {
    requests++;
    if (requests === 1) return Response.json(summary(totals()));
    if (requests === 2) return Response.json(summary(totals({ calls: 3, total_tokens: 667680 })));
    return new Response("", { status: 503 });
  }, async (container, show) => {
    show("a");
    await waitFor(() => label(container) === "Noch kein Verbrauch");
    await waitFor(() => label(container) === "667.680 Token");
    await waitFor(() => requests >= 3);
    await new Promise(r => setTimeout(r, 50));
    assert.equal(label(container), "667.680 Token");
  });
});

test("token details show parts, areas, credits and calls without numbers", async () => {
  const comparison = totals({
    calls: 4, incomplete_calls: 1, input_tokens: 1_100_000, cache_read_tokens: 300_000,
    output_tokens: 134_567, reasoning_tokens: 20_000, total_tokens: 1_234_567, credits: 12.345, credit_calls: 3,
    areas: [{ area: "reading", calls: 1, total_tokens: 34_567, credits: null }, { area: "chat", calls: 3, total_tokens: 1_200_000, credits: 12.345 }],
  });
  await mounted(() => Response.json(summary(comparison, totals({ calls: 1, total_tokens: 99 }), totals({ calls: 9, credit_calls: 9, credits: 250, total_tokens: 7 }))), async (container, show) => {
    show("a");
    await waitFor(() => !!label(container));
    assert.equal(label(container), "mind. 12,35 AI Credits");
    const text = container.querySelector(".token-usage-details")!.textContent!;
    for (const expected of ["1.100.000", "300.000", "134.567", "20.000", "1.234.567", "Gegenwert0,12 $", "AI Credits für 3 von 4 Aufrufen",
      "Seiten lesen–", "Chat12,35", "AI Credits250Gegenwert2,50 $", "1 Aufruf ohne vollständige Token-Angabe", "Token99", "Gezählt seit 15.12.2026"])
      if (!text.includes(expected)) throw new Error(`${expected} fehlt in: ${text}`);
  });
});

test("the indicator counts in AI Credits as soon as every call reports them", async () => {
  await mounted(id => Response.json(summary(totals({ calls: 2, credit_calls: 2, credits: id === "a" ? 40.5 : 0.004, total_tokens: 900 }))), async (container, show) => {
    show("a");
    await waitFor(() => label(container) === "40,5 AI Credits");
    show("b");
    await waitFor(() => label(container) === "< 0,01 AI Credits");
  });
});

test("tokens are shown when Copilot reports no credits and each comparison shows its own usage", async () => {
  await mounted(id => Response.json(summary(totals({ calls: 1, total_tokens: id === "a" ? 100 : 200 }))), async (container, show) => {
    show("a");
    await waitFor(() => label(container) === "100 Token");
    assert.ok(container.textContent!.includes("Copilot hat keine AI Credits gemeldet."));
    assert.ok(!container.textContent!.includes("Gegenwert"));
    show("b");
    assert.ok(!label(container).includes("100"));
    await waitFor(() => label(container) === "200 Token");
  });
});

test("an unreadable ledger is named instead of showing zero", async () => {
  await mounted(() => Response.json({ available: false, since: null, comparison: null, today: null, month: null }), async (container, show) => {
    show("a");
    await waitFor(() => container.textContent === "Copilot-Verbrauch nicht verfügbar");
  });
});
