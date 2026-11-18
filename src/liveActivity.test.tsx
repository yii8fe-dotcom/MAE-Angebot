import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "./browserTestHarness.test";
import { LiveActivity } from "./components/LiveActivity";
import { formatDuration, mergeSnapshot, type LiveSnapshot, type LiveState } from "./liveActivity";

const base = 1_800_000_000_000;

function snapshot(overrides: Partial<LiveSnapshot>): LiveSnapshot {
  return {
    run_id: "run-1", seq: 0, now: base, started_at: base - 60_000, finished_at: null,
    last_activity_at: base - 2_000, missed: 0, events: [], calls: [], counters: {}, ...overrides,
  };
}

async function waitFor(check: () => boolean) {
  for (let i = 0; i < 300; i++) {
    if (check()) return;
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  throw new Error("Erwarteter Live-Zustand fehlt.");
}

test("live snapshots append new events once and restart with a new run", () => {
  const empty: LiveState = { runId: null, events: [], calls: [], counters: {}, lastActivity: null, finished: null, transport: null, offset: 0 };
  const first = mergeSnapshot(empty, snapshot({ seq: 2, events: [
    { seq: 1, at: base, level: "stage", title: "Lauf gestartet" },
    { seq: 2, at: base, level: "request", title: "Anfrage an das Modell gesendet" },
  ] }), base - 500);
  assert.equal(first.offset, 500);
  const again = mergeSnapshot(first, snapshot({ seq: 3, events: [
    { seq: 2, at: base, level: "request", title: "Anfrage an das Modell gesendet" },
    { seq: 3, at: base, level: "success", title: "Antwort erhalten" },
  ] }), base);
  assert.equal(again.events.map(e => e.seq).join(","), "1,2,3");
  const next = mergeSnapshot(again, snapshot({ run_id: "run-2", seq: 1, events: [
    { seq: 1, at: base, level: "stage", title: "Lauf gestartet" },
  ] }), base);
  assert.equal(next.events.length, 1);
  assert.equal(formatDuration(65_000), "1 min 05 s");
  assert.equal(formatDuration(9_400), "9 s");
});

test("the live view shows waiting calls, drops and the received answer", async () => {
  const original = window.fetch;
  const requests: string[] = [];
  const now = Date.now();
  const answer = JSON.stringify({ complete: true, groups: [{ topic: "Leistung" }] }, null, 1);
  window.fetch = async input => {
    const path = String(input);
    requests.push(path);
    if (!path.includes("/activity")) throw new Error("Unerwartete Anfrage " + path);
    if (path.endsWith("after=0")) return Response.json(snapshot({
      now, seq: 3, last_activity_at: now - 1_000, counters: { calls: 1, drops: 2 },
      transport: { in_use: "websocket", open_websockets: 1, last_pong_age_seconds: 3, fallback_reason: null },
      events: [
        { seq: 1, at: now - 90_000, level: "stage", title: "Phase: Dokumente gliedern" },
        { seq: 2, at: now - 80_000, level: "request", title: "Anfrage an das Modell gesendet", label: "Dokument gliedern", target: "Lastenheft.pdf", detail: "Umfang 2,2 MB" },
        { seq: 3, at: now - 40_000, level: "warning", title: "Verbindung zum Modell nach 35 s unterbrochen", label: "Dokument gliedern", detail: "Copilot wiederholt die Anfrage automatisch." },
      ],
      calls: [{
        id: "c1", label: "Dokument gliedern", target: "Lastenheft.pdf", input: "2,2 MB",
        started_at: now - 80_000, attempt_started_at: now - 12_000, last_event_at: now - 1_000,
        phase: "waiting", attempt: 3, drops: 2, reasoning_chars: 0, answer_chars: 0, reasoning_tail: "", answer_tail: "",
      }],
    }));
    return Response.json(snapshot({
      now, seq: 4, last_activity_at: now, counters: { calls: 1, drops: 2, answers: 1 },
      events: [{ seq: 4, at: now, level: "success", title: "Antwort erhalten", label: "Dokument gliedern", detail: "nach 81 s · 52 Zeichen", text: answer, text_length: answer.length }],
    }));
  };
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container);
  try {
    flushSync(() => root.render(<LiveActivity projectId="p1" running={true} runId="run-1" />));
    await waitFor(() => container.textContent?.includes("Wartet seit") ?? false);
    const text = container.textContent ?? "";
    assert.ok(text.includes("Dokument gliedern"));
    assert.ok(text.includes("Lastenheft.pdf"));
    assert.ok(/Wartet seit 1[23] s auf das Modell/.test(text));
    assert.ok(text.includes("Versuch 3 · 2 Verbindungsabbrüche · Anfrage 2,2 MB"));
    assert.ok(text.includes("insgesamt 1 min 2"));
    assert.ok(text.includes("1 Modellaufruf · 2 Verbindungsabbrüche"));
    assert.ok(text.includes("Verbindung: WebSocket mit Keepalive-Ping · Gegenstelle zuletzt erreichbar vor 3 s"));
    await waitFor(() => container.textContent?.includes("Antwort erhalten") ?? false);
    assert.ok(requests.some(path => path.endsWith("/api/projects/p1/activity?after=3")));
    const entries = [...container.querySelectorAll(".live-log > li")];
    assert.equal(entries.length, 4);
    // Chronological, newest last, so an opened answer does not move away.
    const newest = entries[3];
    assert.equal(entries[0].querySelector("strong")?.textContent, "Phase: Dokumente gliedern");
    assert.equal(newest.querySelector("strong")?.textContent, "Antwort erhalten");
    assert.ok(newest.querySelector("summary")?.textContent?.startsWith("Antwort anzeigen ("));
    assert.ok(newest.querySelector("pre")?.textContent?.includes("\"topic\": \"Leistung\""));
  } finally {
    flushSync(() => root.unmount()); container.remove(); window.fetch = original;
  }
});
