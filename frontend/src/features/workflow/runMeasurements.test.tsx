import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../../browserTestHarness.test";
import type { MeasuredRun, MeasuredStep, RunMeasurements } from "../../api/types";
import { RunMeasurementsPanel } from "./RunMeasurements";

const step = (name: string, values: Partial<MeasuredStep> = {}): MeasuredStep =>
  ({ step: name, calls: 1, total_tokens: 1000, credits: 1, credit_calls: 1, seconds: 10, models: ["strong"], ...values });
const choice = (model: string, reasoning_effort: string | null = null) =>
  ({ model, reasoning_effort, context_tier: "default" as const });
const run = (id: string, values: Partial<MeasuredRun> = {}): MeasuredRun => ({
  run_id: id, started_at: "2026-12-17T09:00:00+00:00", status: "completed", seconds: 725, calls: 2, total_tokens: 2000,
  credits: 123.456, credit_calls: 2, steps: [step("comparison")],
  settings: { evaluation: choice("strong"), reading: choice("strong"), mapping: choice("strong"), scoring: choice("strong"), text_concurrency: 1 },
  ...values,
});

async function mounted(answer: () => Response, running: boolean, body: (container: HTMLElement, show: (running: boolean) => void) => Promise<void>) {
  const original = window.fetch;
  window.fetch = async input => {
    assert.ok(String(input).startsWith("/api/usage/runs?project_id=a"));
    return answer();
  };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const show = (active: boolean) => flushSync(() => root.render(<RunMeasurementsPanel projectId="a" running={active} />));
  try { show(running); await body(container, show); }
  finally { flushSync(() => root.unmount()); container.remove(); window.fetch = original; }
}
async function until(condition: () => boolean) {
  for (let i = 0; i < 500 && !condition(); i++) await new Promise(r => setTimeout(r, 10));
  assert.ok(condition());
}
const same = (actual: unknown[], expected: unknown[]) => assert.equal(JSON.stringify(actual), JSON.stringify(expected));
const report = (runs: MeasuredRun[], outside: MeasuredStep[] = []) =>
  Response.json({ available: true, runs, outside } satisfies RunMeasurements);
const row = (container: HTMLElement, label: string) =>
  [...[...container.querySelectorAll("tr")].find(item => item.querySelector("th")?.textContent === label)!.querySelectorAll("td")]
    .map(cell => cell.textContent);

test("runs with different models stand side by side with cost and time of every step", async () => {
  const cheap = run("new", {
    seconds: 59, credits: 2, steps: [step("scoring", { credits: 0.5, seconds: 61, calls: 3, credit_calls: 2, models: ["gpt-luna"] })],
    settings: { ...run("x").settings, scoring: choice("luna", "low") },
  });
  await mounted(() => report([cheap, run("old")], [step("chat", { credits: 4 })]), false, async container => {
    await until(() => !!container.querySelector("table"));
    same(row(container, "Dauer gesamt"), ["59 s", "12 min 05 s"]);
    same(row(container, "Kosten gesamt"), ["2 AI Credits0,02 $", "123,46 AI Credits1,23 $"]);
    same(row(container, "Modelle"), ["Bewertung: strong · ModellstandardPunkte: luna · Niedrig (low)", "Bewertung: strong · Modellstandard"]);
    same(row(container, "Punkte vergeben"), ["mind. 0,5 AI Credits1 min 01 s · 3 Aufrufegpt-luna", "–"]);
    same(row(container, "Angebote vergleichen"), ["–", "1 AI Credits10 s · 1 Aufrufstrong"]);
    assert.ok(container.textContent!.includes("Außerhalb der Durchläufe: Chat 4 AI Credits"));
  });
});

test("a running analysis shows its elapsed time and then the measured duration", async () => {
  let finished = false;
  const started_at = new Date(Date.now() - 65_000).toISOString();
  await mounted(() => report([finished ? run("a", { started_at, seconds: 70 }) : run("a", { started_at, status: "running", seconds: null })]),
    true, async (container, show) => {
      await until(() => !!container.querySelector("table"));
      assert.ok(row(container, "Dauer gesamt")[0]!.startsWith("läuft seit 1 min 0"));
      // The page can learn of the end before the run has recorded its duration.
      show(false);
      finished = true;
      await until(() => row(container, "Dauer gesamt")[0] === "1 min 10 s");
    });
});

test("without runs nothing is shown and an unreadable ledger is named", async () => {
  await mounted(() => report([]), false, async container => {
    await new Promise(r => setTimeout(r, 50));
    assert.equal(container.textContent, "");
  });
  await mounted(() => Response.json({ available: false, runs: [], outside: [] }), false, async container => {
    await until(() => container.textContent!.includes("nicht verfügbar"));
  });
});
