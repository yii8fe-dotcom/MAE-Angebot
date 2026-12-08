import { useEffect, useState, type FormEvent } from "react";
import {
  ArrowRight,
  Check,
  FileText,
  Files,
  LoaderCircle,
  Sparkles,
  TriangleAlert,
  X,
} from "lucide-react";
import { api } from "../../api/api";
import { useSessionState } from "../../shared/sessionState";
import { useSessionFiles } from "./useSessionFiles";
import type { Project } from "../../api/types";
import {
  groupNames,
  type CustomProfileResult,
  type ManualRequirement,
  type StandardCatalogue,
  type WeightScenario,
} from "../../api/matrixTypes";
import { Modal } from "../../shared/components/Modal";
import { ManualRequirementsEditor } from "../matrix/ManualRequirementsEditor";
import { WeightingEditor } from "../matrix/WeightingEditor";
import { weightProblems } from "../matrix/matrixLogic";

const fileKey = (file: File) => JSON.stringify([file.name, file.size, file.lastModified]);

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
  const [removing, setRemoving] = useState(false);
  const [typeFormOpen, setTypeFormOpen] = useState(false);
  const [typeName, setTypeName] = useState("");
  const [typeBase, setTypeBase] = useState("");
  const [typeError, setTypeError] = useState("");
  const [creatingType, setCreatingType] = useState(false);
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
  async function removeProfile() {
    if (!standard || !profile?.custom) return;
    if (
      !window.confirm(
        `Eigenes Profil „${profile.name}“ entfernen? Bestehende Vergleiche mit diesem Profil bleiben erhalten.`,
      )
    )
      return;
    setRemoving(true);
    setStandardError("");
    try {
      await api<{ revision: number }>(
        `/api/matrix/profiles/${encodeURIComponent(profile.id)}?standard_revision=${standard.revision}`,
        { method: "DELETE" },
      );
      selectProfile("");
      setReload((value) => value + 1);
    } catch (e) {
      setStandardError(
        e instanceof Error ? e.message : "Das Profil konnte nicht entfernt werden.",
      );
    } finally {
      setRemoving(false);
    }
  }
  function openTypeForm() {
    setTypeBase(profile?.id ?? standard?.profiles[0]?.id ?? "");
    setTypeName("");
    setTypeError("");
    setTypeFormOpen(true);
  }
  function closeTypeForm() {
    setTypeFormOpen(false);
    setTypeName("");
    setTypeError("");
  }
  async function createType() {
    if (!standard || loading || creatingType || !typeName.trim() || !typeBase) return;
    setCreatingType(true);
    setTypeError("");
    try {
      const result = await api<CustomProfileResult>("/api/matrix/profiles", {
        method: "POST",
        body: JSON.stringify({
          name: typeName,
          base_profile_id: typeBase,
          standard_revision: standard.revision,
        }),
      });
      selectProfile(result.profile_id);
      closeTypeForm();
    } catch (e) {
      setTypeError(
        e instanceof Error ? e.message : "Der Maschinentyp konnte nicht angelegt werden.",
      );
    } finally {
      setCreatingType(false);
      // A stale revision is the usual cause of a rejection; reload so a retry works.
      setReload((value) => value + 1);
    }
  }
  function validate(files: File[]) {
    if (files.some(f => !/\.(pdf|md|txt|docx)$/i.test(f.name))) {
      setError("Wähle Dateien im Format PDF, DOCX, MD oder TXT.");
      return false;
    }
    if (files.some((f) => f.size > 50 * 1024 * 1024 || f.size === 0)) {
      setError(
        "Bitte Dateien mit Inhalt und höchstens 50 MB je Datei auswählen.",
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
        if (!loading && !creatingType && !removing) onClose();
      }}
    >
      <form className="modal-body" onSubmit={submit}>
        <p className="modal-intro">
          Der Maschinentyp bestimmt Bewertungsmatrix und Standardkatalog.
        </p>
        <label className="field-label" htmlFor="project-name">
          Projektname
        </label>
        <input
          className="text-input"
          id="project-name"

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
            disabled={!standard || loading || removing || creatingType}
            onChange={(e) => selectProfile(e.target.value)}
          >
            <option value="">
              {standard
                ? "Maschinentyp auswählen …"
                : "Standardvorlage wird geladen …"}
            </option>
            {standard?.profiles.map((p) => (
              <option value={p.id} key={p.id}>
                {p.custom ? `${p.name} · Eigenes Profil` : p.name}
              </option>
            ))}
          </select>
          {standard && (
            <p className="field-hint">
              Standardversion {standard.revision}
              <button
                type="button"
                className="text-button"
                disabled={loading || creatingType || removing}
                onClick={() => setReload((value) => value + 1)}
              >
                Auswahl aktualisieren
              </button>
              {!typeFormOpen && (
                <button
                  type="button"
                  className="text-button"
                  disabled={loading || removing}
                  onClick={openTypeForm}
                >
                  Neuen Maschinentyp anlegen
                </button>
              )}
            </p>
          )}
          {typeFormOpen && (
            <div className="new-machine-type" role="group" aria-labelledby="new-machine-type-title">
              <h3 id="new-machine-type-title">Neuen Maschinentyp anlegen</h3>
              <p className="field-hint">
                Übernimmt Kriterien, Gewichtung, Muss-Prüfungen und Anforderungen der Basis als eigenes Profil auf diesem Computer.
              </p>
              <label className="field-label" htmlFor="new-machine-type-name">
                Name
              </label>
              <input
                className="text-input"
                id="new-machine-type-name"
                autoFocus
                maxLength={120}
                value={typeName}
                readOnly={creatingType}
                onChange={(e) => setTypeName(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key !== "Enter") return;
                  e.preventDefault();
                  void createType();
                }}
              />
              <label className="field-label" htmlFor="new-machine-type-base">
                Basis
              </label>
              <select
                id="new-machine-type-base"
                value={typeBase}
                disabled={!standard || creatingType}
                onChange={(e) => setTypeBase(e.target.value)}
              >
                {standard?.profiles.map((p) => (
                  <option value={p.id} key={p.id}>
                    {p.custom ? `${p.name} · Eigenes Profil` : p.name}
                  </option>
                ))}
              </select>
              {typeError && (
                <p className="error-banner" role="alert">
                  {typeError}
                </p>
              )}
              <div className="new-machine-type-actions">
                <button
                  type="button"
                  className="button secondary"
                  disabled={!standard || loading || creatingType || !typeName.trim() || !typeBase}
                  onClick={() => void createType()}
                >
                  {creatingType ? "Wird angelegt …" : "Anlegen"}
                </button>
                <button
                  type="button"
                  className="text-button"
                  disabled={creatingType}
                  onClick={closeTypeForm}
                >
                  Abbrechen
                </button>
              </div>
            </div>
          )}
          {profile?.custom && (
            <p className="field-hint">
              Eigenes Profil auf diesem Computer.
              <button
                type="button"
                className="text-button"
                disabled={loading || removing || creatingType}
                onClick={() => void removeProfile()}
              >
                Eigenes Profil entfernen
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
                  Eigene Anforderungen
                  {requirements.length ? ` · ${requirements.length}` : ""}
                </summary>
                <ManualRequirementsEditor
                  value={requirements}
                  criteria={profile.criteria}
                  onChange={setRequirements}
                />
              </details>
              <p className="field-hint">
                Weitere Kriterien ergänzt du später unter „Kriterien &amp; Gewichtung“.
              </p>
              <WeightingEditor criteria={profile.criteria} defaults={profile.weights}
                value={weights} onChange={setWeights} disabled={loading} />
            </>
          )}
        </section>
        <p className="field-hint" id="import-formats">PDF, DOCX, MD oder TXT · max. 50 MB je Datei</p>
        <div className="upload-grid">
          <label className={"upload-box " + (reference ? "has-file" : "")}>
            <span className="upload-icon">
              <FileText size={24} />
            </span>
            <strong>Referenzlastenheft</strong>
            <span>{reference?.name ?? "Dokument auswählen"}</span>

            <input
              aria-label="Referenzlastenheft hochladen"
              aria-describedby="import-formats"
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

            <input
              aria-label="Lieferantenangebote hochladen"
              aria-describedby="import-formats"
              type="file"
              accept=".pdf,.md,.txt,.docx"
              multiple
              required={!offers.length}
              disabled={!offersReady || loading}
              onChange={(e) => {
                const files = Array.from(e.target.files ?? []);
                e.target.value = "";
                if (!validate(files)) return;
                const combined = new Map(offers.map(file => [fileKey(file), file]));
                for (const file of files) {
                  if (!combined.has(fileKey(file))) combined.set(fileKey(file), file);
                }
                if (combined.size > 8) {
                  setError("Bitte höchstens acht Angebote auswählen.");
                  return;
                }
                setOffers([...combined.values()]);
              }}
            />
            {!!offers.length && <Check className="upload-check" size={18} />}
          </label>
        </div>
        {!!offers.length && (
          <ul className="selected-files">
            {offers.map(f => (
              <li key={fileKey(f)}>
                <FileText size={14} />
                {f.name}
                <button className="icon-button" type="button" aria-label={`${f.name} entfernen`}
                  disabled={loading} onClick={() => { setOffers(offers.filter(file => file !== f)); setError(""); }}>
                  <X size={14} />
                </button>
              </li>
            ))}
          </ul>
        )}
        <label className="field-label" htmlFor="pdf-reader">
          PDF-Erfassung
        </label>
        <select
          id="pdf-reader"
          value={reader}
          onChange={(e) => setReader(e.target.value)}
        >
          <option value="copilot_vision">
            Copilot – Seitenbilder (Standard)
          </option>
          <option value="pdf_extractor">
            Lokaler PDF-Extractor
          </option>
        </select>
        <p className="field-hint">
          {reader === "copilot_vision"
            ? "Beim Analysestart erhält Copilot jede PDF-Seite als Bild, auch bei Scans."
            : "Starte den PDF-Extractor separat. Zur Bewertung erhält Copilot den erfassten Inhalt."}{" "}
          Deine Dateien werden lokal gespeichert. Danach öffnet sich die Analysevorbereitung.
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
