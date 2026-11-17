import { ArrowRight, ArrowUpRight, LoaderCircle, PlugZap } from "lucide-react";
import type { ComparisonController } from "../hooks/useComparison";
import type { Project } from "../types";
import { AnalysisOptionsFields } from "../components/ModelOptionsFields";
import { DesktopControls, useDesktop } from "../components/DesktopControls";
import { DiagnosticDownload } from "../components/DiagnosticDownload";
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
        {connection.connected && !state.confirmLive && <AnalysisOptionsFields state={state} project={project} />}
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
