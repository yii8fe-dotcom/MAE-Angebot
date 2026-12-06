import { ArrowRight, ArrowUpRight, LoaderCircle, PlugZap } from "lucide-react";
import { useEffect, useState } from "react";
import type { ComparisonController } from "../../shared/hooks/useComparison";
import type { ModelOptions, Project } from "../../api/types";
import { getConnectionTest, startConnectionTest } from "./connectionTest";
import type { ConnectionTestState, Transport, TransportResult } from "./connectionTest";
import { AnalysisOptionsFields } from "../../shared/components/ModelOptionsFields";
import { DesktopControls, useDesktop } from "../../shared/components/DesktopControls";
import { DiagnosticDownload } from "../../shared/components/DiagnosticDownload";
import { ConnectionTracePanel } from "./ConnectionTracePanel";

const transportName = { http: "HTTP", websocket: "WebSocket" };
const seconds = (value: number | null) => value === null ? "unbekannt"
  : value.toLocaleString("de-DE", { maximumFractionDigits: 1 }) + " s";

function TransportMeasurement({ result }: { result: TransportResult }) {
  const { websocket, http, fallback_to_http } = result.transport_report;
  return <details>
    <summary>{transportName[result.transport]} · {result.success ? "Antwort erhalten" : "Anfrage fehlgeschlagen"}</summary>
    <p>{result.verdict}</p>
    <dl className="connection-measurements">
      <dt>Gesamtdauer</dt><dd>{seconds(result.total_seconds)}</dd>
      <dt>Erstes SDK-Ereignis ab Sitzungsstart</dt><dd>{seconds(result.first_sdk_event_seconds)}</dd>
      <dt>Erster Antworttext ab Sitzungsstart</dt><dd>{seconds(result.first_content_seconds)}</dd>
      <dt>Längste Pause zwischen Modellereignissen</dt><dd>{seconds(result.longest_silence_seconds)}</dd>
      {result.transport === "http" && http?.completed_model_request_max_gap_seconds != null && <>
        <dt>Längste HTTP-Pause der erfolgreichen Modellanfrage</dt><dd>{seconds(http.completed_model_request_max_gap_seconds)}</dd>
      </>}
      <dt>Gemeldete Abbrüche</dt><dd>{result.drops}</dd>
      {result.drop_silences_seconds.length > 0 && <>
        <dt>Funkstille vor jedem Abbruch</dt><dd>{result.drop_silences_seconds.map(seconds).join(" / ")}</dd>
      </>}
      {http && <><dt>HTTP-Anfragen / Fehler</dt><dd>{http.requests} / {http.failures}</dd></>}
      {result.transport === "websocket" && websocket && <>
        <dt>WebSocket-Versuche / geöffnet</dt><dd>{websocket.attempts} / {websocket.opened}</dd>
        <dt>Pings / Pongs</dt><dd>{websocket.pings_sent} / {websocket.pongs_received}</dd>
        <dt>Längste Pause zwischen WebSocket-Frames</dt><dd>{seconds(websocket.max_seconds_without_frames)}</dd>
        <dt>Wechsel auf HTTP</dt><dd>{fallback_to_http ? "Ja" : "Nein"}</dd>
      </>}
      {result.provider_failure_reason && <><dt>Fehlerkategorie</dt><dd><code>{result.provider_failure_reason}</code></dd></>}
    </dl>
    {result.cleanup_failed && <p>Der Copilot-Client konnte nicht vollständig beendet werden.</p>}
  </details>;
}

export function ConnectionTestSection({ projectId, configured, analysisRunning, model, options }: {
  projectId: string; configured: boolean; analysisRunning: boolean; model: string; options: ModelOptions;
}) {
  const [status, setStatus] = useState<ConnectionTestState | null>(null);
  const [starting, setStarting] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [startError, setStartError] = useState("");
  const [pollError, setPollError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    let timer: number;
    async function poll() {
      try {
        const next = await getConnectionTest(controller.signal);
        if (controller.signal.aborted) return;
        setStatus(next);
        setPollError("");
        if (next.phase !== "running") return;
      } catch {
        if (controller.signal.aborted) return;
        setPollError("Teststatus momentan nicht erreichbar. Erneute Abfrage läuft.");
      }
      timer = window.setTimeout(poll, 1000);
    }
    void poll();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [refresh]);
  async function start() {
    setStarting(true);
    setStartError("");
    try {
      setStatus(await startConnectionTest(projectId, model, options));
    } catch (error) {
      setStartError(error instanceof Error ? error.message : "Der Start ist fehlgeschlagen.");
    } finally {
      setStarting(false);
      setRefresh(n => n + 1);
    }
  }
  const running = status?.phase === "running";
  const current = status?.current_transport;
  const drops = Object.values(status?.results ?? {}).reduce((sum, r) => sum + r.drops, 0);
  return <section className="setup-steps" aria-label="Verbindungstest für lange Anfragen">
    <h3>Verbindungstest für lange Anfragen</h3>
    <p>Der Test läuft nur auf Knopfdruck und sendet ausschließlich synthetische Zahlen an Copilot.
      Je eine Anfrage über HTTP und über WebSocket lässt das Modell mit hohem Denkaufwand eine lange
      Rechenkette lösen, damit es lange still nachdenkt. Das dauert pro Weg etwa 1–3 Minuten und kostet
      geschätzt 6.000–8.000 Eingabetoken und 10.000–40.000 Denktoken pro Anfrage; automatische
      Wiederholungen können den Verbrauch erhöhen.</p>
    <p>Für ein positives Ergebnis muss die Verbindung mindestens 40 Sekunden ohne Modellereignis halten.</p>
    <button className="button secondary" onClick={() => void start()}
      disabled={starting || !status || running || !configured || analysisRunning}>
      Verbindungstest starten
    </button>
    {!configured && <p>Bitte zuerst den Copilot-Zugang einrichten.</p>}
    {analysisRunning && <p>Der Test ist nach Abschluss der laufenden Analyse verfügbar.</p>}
    {startError && <p role="alert">{startError}</p>}
    {pollError && <p role="status">{pollError}</p>}
    {running && current && <p>{transportName[current]} läuft seit {Math.floor(status.results[current]?.total_seconds ?? 0)} s
      {" · "}Gesamtzeit {status.elapsed_seconds} s · Abbrüche bisher: {drops}</p>}
    {(["http", "websocket"] as Transport[]).map(key => {
      const result = status?.results[key];
      return result?.verdict ? <TransportMeasurement key={key} result={result} /> : null;
    })}
    {status?.verdict && <p role="status"><strong>{status.verdict}</strong></p>}
  </section>;
}

export function ConnectionView({
  state,
  project,
}: {
  state: ComparisonController;
  project: Project;
}) {
  const desktop = useDesktop();
  const {
    connection,
    mode,
    setMode,
    busy,
    checkConnection,
    setView,
  } = state;
  const locked =
    project.results.length > 0 ||
    project.documents.some((d) => d.reader_model) ||
    project.run.status === "running";
  return (
    <section className="connection-panel">
      <div className="connection-heading">
        <div className="connection-icon">
          <PlugZap size={27} />
        </div>
        <div>
          <h2>GitHub Copilot</h2>
        </div>
        <span
          className={
            "ready-pill " + (connection.connected ? "connected" : "disconnected")
          }
        >
          {connection.connected ? (connection.catalogue_available === false ? "Verbunden · Auto" : "Verbunden") : "Nicht verbunden"}
        </span>
      </div>
      <div className="connection-body">
        <label className="field-label" htmlFor="mode">
          Betriebsmodus
        </label>
        <select
          id="mode"
          value={mode}
          disabled={locked}
          onChange={(e) => setMode(e.target.value as "demo" | "copilot")}
        >
          <option value="demo" disabled={!project.is_demo}>
            Demo · vorbereitete Bewertungen
          </option>
          <option value="copilot">
            GitHub Copilot · Dokumentanalyse
          </option>
        </select>
        {locked && (
          <p className="field-hint">
            Der Analysemodus für diesen Vergleich ist festgelegt.
          </p>
        )}
        <div className="connection-status">
          <span
            className={
              connection.connected ? "connection-dot online" : "connection-dot"
            }
          />
          {connection.message}
        </div>
        <button
          className="button secondary"
          onClick={() => void checkConnection()}
          disabled={!!busy}
        >
          {busy === "connection" ? (
            <LoaderCircle size={16} className="spin" />
          ) : (
            <PlugZap size={16} />
          )}
          Verbindung prüfen
        </button>
        {connection.configured && <ConnectionTracePanel trace={connection.trace} />}
        {connection.connected && !state.confirmLive && <AnalysisOptionsFields state={state} project={project} />}
        <ConnectionTestSection projectId={project.id} configured={connection.configured}
          analysisRunning={project.run.status === "running"} model={state.model} options={state.modelOptions} />
        {state.profileConsent && <div className="setup-steps">
          <h3>Dokumentübertragung an GitHub Copilot</h3>
          <p>Für dieses lokale Profil und diesen Zugang ist die Übertragung bei einem Analysestart freigegeben.</p>
          <button className="button secondary" disabled={!!busy} onClick={() => void state.revokeConsent()}>
            Freigabe widerrufen
          </button>
        </div>}
        <div className="setup-steps">
          <h3>Firmenzugang einrichten</h3>
          {desktop ? <>
            <p>Speichere deinen freigegebenen GitHub-Zugang in den Einstellungen. Prüfe anschließend die Verbindung und wähle ein Modell.</p>
            <DesktopControls setupOnly />
            <p>Der Zugang wird in deinem Windows-Konto verschlüsselt gespeichert.
              Die Anmeldung in VS Code wird nicht automatisch übernommen.</p>
          </> : <>
          <details><summary>Serverbetrieb einrichten</summary>
          <ol>
            <li>
              Für den Zugang müssen GitHub Copilot CLI/SDK und die verwendeten
              Modelle freigegeben sein.
            </li>
            <li>
              Ein berechtigter GitHub-Zugang wird auf dem Server als{" "}
              <code>COPILOT_GITHUB_TOKEN</code> bereitgestellt. Die genaue
              Einrichtung steht in der README im Projektordner.
            </li>
            <li>
              Den Uvicorn-Server neu starten und hier die Verbindung prüfen.
              Danach ein verfügbares Modell auswählen.
            </li>
          </ol>
          <p>
            Die Anmeldung im VS-Code-Chat wird nicht automatisch übernommen.
            Zugangsdaten werden serverseitig eingerichtet.
          </p>
          </details>
          </>}
          <a
            className="text-button"
            href="https://docs.github.com/en/copilot/how-tos/copilot-sdk/auth/authenticate"
            target="_blank"
            rel="noreferrer"
          >
            Offizielle Einrichtungshinweise <ArrowUpRight size={14} />
          </a>
        </div>
        <div className="setup-steps">
          <h3>Lokaler PDF-Extractor (optional)</h3>
          {desktop ? <p>Trage Adresse und Modell unter „Zugang und Einstellungen“ ein. Starte den PDF-Extractor separat.</p> :
          <p>
            Beim Anlegen eines Vergleichs auswählbar. Setze serverseitig{" "}
            <code>PDF_EXTRACTOR_URL</code> auf seine lokale Adresse, z. B.{" "}
            <code>http://127.0.0.1:8001</code>. Der bestehende Extractor läuft
            separat. <code>PDF_EXTRACTOR_MODEL</code> wählt <code>navidc</code>{" "}
            oder <code>paddleocr-vl-1.6</code>.
          </p>
          }
        </div>
        <button className="button primary" disabled={!!busy} onClick={() => {
          setView("matrix");
          if (mode === "copilot" && project.run.status !== "running") state.openStart();
        }}>
          <ArrowRight size={16} />
          {mode === "copilot" && project.run.status !== "running" ? "Analyse vorbereiten" : "Zum Vergleich"}
        </button>
        <div className="setup-steps">
          <h3>Technische Diagnose</h3>
          <p>
            Lokales Laufprotokoll ohne Dokumenttexte, Modellantworten oder Zugangsdaten. Export per Download.
          </p>
          <DiagnosticDownload projectId={project.id} />
        </div>
      </div>
    </section>
  );
}
