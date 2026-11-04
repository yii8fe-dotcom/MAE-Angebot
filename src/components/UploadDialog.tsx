import { useEffect, useState, type FormEvent } from "react";
import {
  ArrowRight,
  Check,
  FileText,
  Files,
  LoaderCircle,
  Sparkles,
  TriangleAlert,
} from "lucide-react";
import { api } from "../api";
import { useSessionState } from "../sessionState";
import { useSessionFiles } from "../hooks/useSessionFiles";
import type { Project } from "../types";
import {
  groupNames,
  type ManualRequirement,
  type StandardCatalogue,
  type WeightScenario,
} from "../matrixTypes";
import { Modal } from "./Modal";
import { ManualRequirementsEditor } from "./ManualRequirementsEditor";
import { WeightingEditor } from "./WeightingEditor";
import { weightProblems } from "../matrixLogic";

export function UploadDialog({
  onClose,
  onImport,
  onDemo,
}: {
  onClose: () => void;
  onImport: (p: Project) => void;
  onDemo: () => void;
}) {
  const [name, setName] = useSessionState("upload:name", "");
  const [references, setReferences, referenceReady] = useSessionFiles("upload:reference");
  const reference = references[0] ?? null;
  const setReference = (file: File | null) => setReferences(file ? [file] : []);
  const [offers, setOffers, offersReady] = useSessionFiles("upload:offers");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [reader, setReader] = useSessionState("upload:reader", "copilot_vision");
  const [standard, setStandard] = useState<StandardCatalogue | null>(null);
  const [standardError, setStandardError] = useState("");
  const [reload, setReload] = useState(0);
  const [profileId, setProfileId] = useSessionState("upload:profile", "");
  const [requirements, setRequirements] = useSessionState<ManualRequirement[]>("upload:requirements", []);
  const profile = standard?.profiles.find((p) => p.id === profileId);
  const [weights, setWeights] = useSessionState<WeightScenario | null>(
    `upload:weights:${standard?.revision ?? 0}:${profileId}`, null,
  );
  useEffect(() => {
    const controller = new AbortController();
    setStandardError("");
    setStandard(null);
    api<StandardCatalogue>("/api/matrix/standard", {
      signal: controller.signal,
    })
      .then((value) => {
        if (!controller.signal.aborted) setStandard(value);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setStandardError(e.message);
      });
    return () => controller.abort();
  }, [reload]);
  function selectProfile(id: string) {
    const ids = new Set(
      standard?.profiles.find((p) => p.id === id)?.criteria.map((c) => c.id),
    );
    setRequirements((current) =>
      current.map((r) => ({
        ...r,
        criterion_ids: r.criterion_ids.filter((key) => ids.has(key)),
      })),
    );
    setProfileId(id);
  }
  function validate(files: File[]) {
    if (files.some((f) => f.size > 10 * 1024 * 1024 || f.size === 0)) {
      setError(
        "Bitte Dateien mit Inhalt und höchstens 10 MB je Datei auswählen.",
      );
      return false;
    }
    setError("");
    return true;
  }
  const ready = !!(
    standard &&
    referenceReady && offersReady &&
    profile &&
    name.trim() &&
    reference &&
    offers.length &&
    (!weights || !weightProblems(weights, profile.criteria).length) &&
    requirements.every((r) => r.title.trim() && r.text.trim())
  );
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!ready || !standard || !reference) return;
    setLoading(true);
    setError("");
    try {
      const data = new FormData();
      data.set("name", name.trim());
      data.set("reference", reference);
      data.set("pdf_reader", reader);
      data.set("profile_id", profileId);
      data.set("standard_revision", String(standard.revision));
      data.set("manual_requirements", JSON.stringify(requirements));
      if (weights) data.set("weights", JSON.stringify(weights));
      offers.forEach((file) => data.append("offers", file));
      onImport(
        await api<Project>("/api/projects/import", {
          method: "POST",
          body: data,
        }),
      );
      setName("");
      setReference(null);
      setOffers([]);
      setRequirements([]);
      setWeights(null);
    } catch (e) {
      setError(
        e instanceof Error
          ? e.message
          : "Der Vergleich konnte nicht angelegt werden.",
      );
    } finally {
      setLoading(false);
    }
  }
  return (
    <Modal
      title="Neuen Vergleich anlegen"
      wide
      onClose={() => {
        if (!loading) onClose();
      }}
    >
      <form className="modal-body" onSubmit={submit}>
        <p className="modal-intro">
          Wähle den Maschinentyp. Die hinterlegte Bewertungsmatrix und der
          Standardkatalog werden automatisch übernommen.
        </p>
        <label className="field-label" htmlFor="project-name">
          Projektname
        </label>
        <input
          className="text-input"
          id="project-name"
          placeholder="z. B. Montageanlage Linie 4"
          required
          maxLength={120}
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
        <section className="standard-picker">
          <label className="field-label" htmlFor="machine-type">
            Maschinentyp
          </label>
          <select
            id="machine-type"
            required
            value={profileId}
            disabled={!standard || loading}
            onChange={(e) => selectProfile(e.target.value)}
          >
            <option value="">
              {standard
                ? "Maschinentyp auswählen …"
                : "Standardvorlage wird geladen …"}
            </option>
            {standard?.profiles.map((p) => (
              <option value={p.id} key={p.id}>
                {p.name}
              </option>
            ))}
          </select>
          {standard && (
            <p className="field-hint">
              Standardversion {standard.revision} · {standard.profiles.length}{" "}
              Maschinenprofile
              <button
                type="button"
                className="text-button"
                disabled={loading}
                onClick={() => setReload((value) => value + 1)}
              >
                Auswahl aktualisieren
              </button>
            </p>
          )}
          {standardError && (
            <div className="error-banner" role="alert">
              {standardError}
              <button
                type="button"
                className="text-button"
                onClick={() => setReload((value) => value + 1)}
              >
                Erneut laden
              </button>
            </div>
          )}
          {profile && (
            <>
              <p className="standard-profile-name">{profile.name}</p>
              <div className="standard-counts">
                <span>{profile.criteria.length} Bewertungskriterien</span>
                <span>
                  {profile.mandatory.length} übergreifende Muss-Prüfungen
                </span>
                {!!profile.requirements.length && (
                  <span>
                    {profile.requirements.length} ergänzte Standardanforderungen
                  </span>
                )}
              </div>
              <details className="standard-preview">
                <summary>Standardkatalog ansehen</summary>
                {Object.entries(groupNames).map(([group, label]) => (
                  <div key={group}>
                    <h3>{label}</h3>
                    {profile.criteria
                      .filter((c) => c.group_id === group)
                      .map((c) => (
                        <details key={c.id}>
                          <summary>
                            {c.position} · {c.title}
                          </summary>
                          {c.explanation && <p>{c.explanation}</p>}
                          {c.example && (
                            <p className="field-hint">Beispiel: {c.example}</p>
                          )}
                        </details>
                      ))}
                  </div>
                ))}
                <h3>Übergreifende Muss-Prüfungen</h3>
                <ul>
                  {profile.mandatory.map((m) => (
                    <li key={m.id}>{m.title}</li>
                  ))}
                </ul>
                {profile.requirements.map((r) => (
                  <div key={r.id}>
                    <strong>
                      {r.priority}: {r.title}
                    </strong>
                    <p>{r.text}</p>
                  </div>
                ))}
              </details>
              <details className="standard-preview">
                <summary>
                  Eigene Anforderungen ergänzen (optional)
                  {requirements.length ? ` · ${requirements.length}` : ""}
                </summary>
                <ManualRequirementsEditor
                  value={requirements}
                  criteria={profile.criteria}
                  onChange={setRequirements}
                />
              </details>
              <p className="field-hint">
                Weitere Bewertungskriterien kannst du nach dem
                Anlegen unter „Kriterien &amp; Gewichtung“ ergänzen.
              </p>
              <WeightingEditor criteria={profile.criteria} defaults={profile.weights}
                value={weights} onChange={setWeights} disabled={loading} />
            </>
          )}
        </section>
        <div className="upload-grid">
          <label className={"upload-box " + (reference ? "has-file" : "")}>
            <span className="upload-icon">
              <FileText size={24} />
            </span>
            <strong>Referenzlastenheft</strong>
            <span>{reference?.name ?? "Dokument auswählen"}</span>
            <small>PDF, MD, TXT, Word (.docx) · max. 10 MB</small>
            <input
              aria-label="Referenzlastenheft hochladen"
              type="file"
              accept=".pdf,.md,.txt,.docx"
              required={!reference}
              disabled={!referenceReady}
              onChange={(e) => {
                const f = e.target.files?.[0];
                setReference(f && validate([f]) ? f : null);
              }}
            />
            {reference && <Check className="upload-check" size={18} />}
          </label>
          <label className={"upload-box " + (offers.length ? "has-file" : "")}>
            <span className="upload-icon">
              <Files size={24} />
            </span>
            <strong>Lieferantenangebote</strong>
            <span>
              {offers.length
                ? `${offers.length} Angebote ausgewählt`
                : "Bis zu acht Angebote auswählen"}
            </span>
            <small>PDF, MD, TXT, Word (.docx) · jeweils max. 10 MB</small>
            <input
              aria-label="Lieferantenangebote hochladen"
              type="file"
              accept=".pdf,.md,.txt,.docx"
              multiple
              required={!offers.length}
              disabled={!offersReady}
              onChange={(e) => {
                const files = Array.from(e.target.files ?? []);
                if (files.length > 8) {
                  setError("Bitte höchstens acht Angebote auswählen.");
                  e.target.value = "";
                  setOffers([]);
                  return;
                }
                setOffers(validate(files) ? files : []);
              }}
            />
            {!!offers.length && <Check className="upload-check" size={18} />}
          </label>
        </div>
        {!!offers.length && (
          <ul className="selected-files">
            {offers.map((f, i) => (
              <li key={f.name + i}>
                <FileText size={14} />
                {f.name}
              </li>
            ))}
          </ul>
        )}
        <label className="field-label" htmlFor="pdf-reader">
          Wie sollen PDFs gelesen werden?
        </label>
        <select
          id="pdf-reader"
          value={reader}
          onChange={(e) => setReader(e.target.value)}
        >
          <option value="copilot_vision">
            GitHub Copilot liest die Seitenbilder (Standard)
          </option>
          <option value="pdf_extractor">
            Vorhandenen lokalen PDF-Extractor verwenden
          </option>
        </select>
        <p className="field-hint">
          Markdown-, Text- und Word-Dateien werden direkt als Text eingelesen.{" "}
          {reader === "copilot_vision"
            ? "Auch Scans werden unterstützt. Jede PDF-Seite wird bei Analysestart als Bild an das ausgewählte Copilot-Modell mit Bildverständnis gesendet."
            : "Der vorhandene PDF-Extractor muss separat laufen. Copilot bewertet danach seine erfassten Inhalte."}{" "}
          Beim Anlegen werden Dateien lokal gespeichert. Für die Analyse wird
          ein verbundener Copilot-Zugang benötigt.
        </p>
        {error && (
          <div className="error-banner" role="alert">
            <TriangleAlert size={17} />
            {error}
          </div>
        )}
        <div className="modal-actions">
          <button
            type="button"
            className="text-button"
            onClick={onDemo}
            disabled={loading}
          >
            <Sparkles size={16} />
            Mit Beispiel starten
          </button>
          <button
            className="button primary"
            type="submit"
            disabled={loading || !ready}
          >
            {loading ? (
              <LoaderCircle className="spin" size={16} />
            ) : (
              <ArrowRight size={16} />
            )}
            {loading ? "Vergleich wird angelegt …" : "Vergleich anlegen"}
          </button>
        </div>
      </form>
    </Modal>
  );
}
