import { ArrowRight, ArrowUpRight, LoaderCircle, PlugZap } from "lucide-react";
import type { ComparisonController } from "../hooks/useComparison";
import type { Project } from "../types";
import { ModelOptionsFields } from "../components/ModelOptionsFields";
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
    model,
    setModel,
    readerModel,
    setReaderModel,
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
          <p>Offizielles Python SDK · Freigegebener GitHub-Zugang</p>
        </div>
        <span
          className={
            "ready-pill " + (!connection.connected ? "disconnected" : "")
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
            Demo · vorbereitete Beispielbewertungen
          </option>
          <option value="copilot">
            GitHub Copilot · echte Dokumentanalyse
          </option>
        </select>
        {locked && (
          <p className="field-hint">
            Für diesen Vergleich ist der Modus festgelegt, damit echte und
            simulierte Bewertungen getrennt bleiben.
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
        {connection.connected && (
          <>
            <label className="field-label model-label" htmlFor="model">
              Modell für Anforderungs-, Angebotsprüfung und Chat
            </label>
            <select
              id="model"
              value={model}
              disabled={project.run.status === "running"}
              onChange={(e) => setModel(e.target.value)}
            >
              <option value="">Modell wählen</option>
              {model && !connection.models.some(m => m.id === model) && <option value={model}>{model} · derzeit nicht verfügbar</option>}
              {connection.models.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.name}
                  {m.id === "auto" ? " · Automatische Modellwahl" : m.vision ? " · Bildverständnis" : m.vision === false ? " · Text" : ""}
                </option>
              ))}
            </select>
            <ModelOptionsFields prefix="evaluation" model={connection.models.find(m => m.id === model)}
              options={state.modelOptions} onChange={state.setModelOptions} disabled={project.run.status === "running"} />
            <p className="field-hint">Diese Einstellungen gelten auch für neue Fragen im Analyse-Chat. Bereits abgeschlossene Bewertungen bleiben dabei erhalten.</p>
            {project.documents.some(
              (d) => d.active !== false && d.reader === "copilot_vision",
            ) && (
              <>
                <label
                  className="field-label model-label"
                  htmlFor="reader-model"
                >
                  Modell zum Lesen der PDF-Seiten
                </label>
                <select
                  id="reader-model"
                  value={readerModel}
                  disabled={project.run.status === "running"}
                  onChange={(e) => setReaderModel(e.target.value)}
                >
                  <option value="">
                    Bewertungsmodell verwenden (Bildverständnis erforderlich)
                  </option>
                  {readerModel && !connection.models.some(m => m.id === readerModel && m.vision) && <option value={readerModel}>{readerModel} · derzeit nicht verfügbar</option>}
                  {connection.models
                    .filter((m) => m.vision)
                    .map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.name}
                      </option>
                    ))}
                </select>
                {readerModel ? <ModelOptionsFields prefix="reader" model={connection.models.find(m => m.id === readerModel)}
                  options={state.readerOptions} onChange={state.setReaderOptions} disabled={project.run.status === "running"} />
                  : <p className="field-hint">Modell, Effort und Kontextfenster werden von der Angebotsprüfung übernommen.</p>}
              </>
            )}
            <p className="field-hint">
              Lese- und Bewertungsmodell können getrennt gewählt werden. Ein
              Wechsel von Modell, Effort oder Kontext startet beim nächsten Analysestart eine neue Prüfversion; betroffene Seiten
              oder Bewertungen werden erneut bearbeitet.
            </p>
            <p className="field-hint">Das Kontextfenster begrenzt eine einzelne Copilot-Anfrage. Die Dokumente werden weiterhin vollständig in Arbeitspaketen erschlossen; es ist kein Seitenlimit.</p>
          </>
        )}
        <div className="setup-steps">
          <h3>Den Firmenzugang einrichten</h3>
          {desktop ? <>
            <p>Öffne die Einrichtung, erstelle deinen freigegebenen GitHub-Zugang und speichere ihn dort.
              Danach hier die Verbindung prüfen und ein Modell auswählen. Ein Neustart ist nicht nötig.</p>
            <DesktopControls setupOnly />
            <p>Der Zugang wird in deinem Windows-Konto verschlüsselt gespeichert.
              Die Anmeldung in VS Code wird nicht automatisch übernommen.</p>
          </> : <>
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
            Zugangsdaten werden nicht im Browser abgefragt oder angezeigt.
          </p>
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
          <h3>Optional: vorhandener PDF-Extractor</h3>
          {desktop ? <p>Die lokale Adresse und das Modell lassen sich unter „Zugang und Einstellungen“ eintragen.
            Der PDF-Extractor läuft separat. Für das Lesen über Copilot ist er nicht erforderlich.</p> :
          <p>
            Beim Anlegen eines Vergleichs auswählbar. Setze serverseitig{" "}
            <code>PDF_EXTRACTOR_URL</code> auf seine lokale Adresse, z. B.{" "}
            <code>http://127.0.0.1:8001</code>. Der bestehende Extractor läuft
            separat. <code>PDF_EXTRACTOR_MODEL</code> wählt <code>navidc</code>{" "}
            oder <code>paddleocr-vl-1.6</code>.
          </p>
          }
        </div>
        <button className="button primary" onClick={() => setView("matrix")}>
          <ArrowRight size={16} />
          Zum Vergleich
        </button>
        <div className="setup-steps">
          <h3>Technische Diagnose</h3>
          <p>
            Die letzten Analyseläufe werden automatisch lokal protokolliert.
            Der Bericht hilft bei der Fehlersuche und enthält keine Dokumenttexte,
            Modellantworten oder Zugangsdaten. Er wird nur beim Herunterladen exportiert.
          </p>
          <DiagnosticDownload projectId={project.id} />
        </div>
      </div>
    </section>
  );
}
