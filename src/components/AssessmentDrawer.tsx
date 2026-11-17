import { useState } from "react";
import { removeSession, useSessionState } from "../sessionState";
import {
  ArrowUpRight,
  CircleHelp,
  Clock3,
  FileText,
  ShieldCheck,
} from "lucide-react";
import { api, type ReviewRequest } from "../api";
import type { Detail, Doc, Project, Result, Status } from "../types";
import { labels } from "../types";
import { Modal } from "./Modal";
import { StatusBadge } from "./StatusBadge";

/** Unsaved review; `version` and `requirementText` describe what the draft was started from. */
type ReviewDraft = {
  version: string;
  requirementText: string;
  reviewer: string;
  status: Status;
  rationale: string;
  clarification: string;
  evidence: Result["evidence"];
};

export function AssessmentDrawer({
  project,
  detail,
  onClose,
  onDocument,
  onUpdate,
}: {
  project: Project;
  detail: Detail;
  onClose: () => void;
  onDocument: (doc: Doc) => void;
  onUpdate: (project: Project) => void;
}) {
  const result = project.results.find(
    (r) =>
      r.requirement_id === detail.requirement.id &&
      r.supplier_id === detail.supplier.id,
  );
  const isMandatory =
    ["muss", "must", "mandatory"].includes(
      detail.requirement.priority.toLowerCase(),
    ) ||
    project.matrix?.criteria.some(
      (c) =>
        c.active && c.must && c.requirement_ids.includes(detail.requirement.id),
    );
  const [prompt, setPrompt] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  // The draft belongs to the pair, not to one result version: a result written
  // meanwhile is announced instead of silently replacing typed text.
  const version = result ? `${result.created_at}|${result.reviewed_at ?? ""}` : "";
  const draftKey = `assessment:${project.id}:${detail.requirement.id}:${detail.supplier.id}`;
  const [reviewOpen, setReviewOpen] = useSessionState(draftKey + ":open", false);
  const [storedReview, setStoredReview] = useSessionState<ReviewDraft | null>(draftKey + ":draft", null);
  const review: ReviewDraft = storedReview && typeof storedReview === "object"
    && Array.isArray(storedReview.evidence)
    ? storedReview
    : {
        version,
        requirementText: detail.requirement.text,
        reviewer: result?.reviewer ?? "",
        status: result?.status ?? "not_evidenced",
        rationale: result?.rationale ?? "",
        clarification: result?.clarification ?? "",
        evidence: result?.evidence ?? [],
      };
  const { reviewer, rationale, clarification, evidence } = review;
  const reviewStatus = review.status;
  const resultChanged = !!storedReview
    && (review.version !== version || review.requirementText !== detail.requirement.text);
  const changeReview = (patch: Partial<Omit<ReviewDraft, "version" | "requirementText">>) =>
    setStoredReview({ ...review, ...patch });
  const setReviewer = (value: string) => changeReview({ reviewer: value });
  const setReviewStatus = (value: Status) => changeReview({ status: value });
  const setRationale = (value: string) => changeReview({ rationale: value });
  const setClarification = (value: string) => changeReview({ clarification: value });
  const setEvidence = (value: Result["evidence"]) => changeReview({ evidence: value });
  // An unsaved matrix draft would become stale (matrix version changes) with this save.
  const [decisionDraft] = useSessionState(`decision:${project.id}:dirty`, false);
  const decisionDirty = !!project.matrix && decisionDraft;
  const running = project.run.status === "running";
  const supplierDocuments = new Set([
    detail.supplier.document_id,
    ...(detail.supplier.document_ids ?? []),
  ]);
  const allowedDocuments = project.documents.filter(
    (d) =>
      d.active !== false &&
      (d.kind === "reference" ||
        supplierDocuments.has(d.id) ||
        d.supplier_id === detail.supplier.id),
  );
  async function saveReview() {
    setBusy(true);
    setError("");
    try {
      const body: ReviewRequest = {
        requirement_id: detail.requirement.id,
        supplier_id: detail.supplier.id,
        status: reviewStatus,
        rationale,
        evidence,
        clarification,
        reviewer,
        // The server rejects the review (409) if the pair changed since the draft was
        // started or the requirement text differs from the one the draft was written
        // against. A stale draft therefore sends its own base version, never the current.
        expected_result_stamp: review.version ?? version,
        expected_requirement_text: review.requirementText ?? detail.requirement.text,
      };
      const next = await api<Project>(
        `/api/projects/${project.id}/results/review`,
        { method: "PUT", body: JSON.stringify(body) },
      );
      onUpdate(next);
      setReviewOpen(false);
      removeSession(draftKey + ":draft");
    } catch (e) {
      // The draft stays untouched, e.g. after a 409 for a meanwhile changed result.
      setError(
        e instanceof Error
          ? e.message
          : "Die Prüfung konnte nicht gespeichert werden.",
      );
    } finally {
      setBusy(false);
    }
  }
  async function showPrompt() {
    if (prompt) {
      setPrompt("");
      return;
    }
    setBusy(true);
    setError("");
    try {
      const data = await api<{ system: string; prompt: string }>(
        `/api/projects/${project.id}/prompt?requirement_id=${encodeURIComponent(detail.requirement.id)}&supplier_id=${encodeURIComponent(detail.supplier.id)}`,
      );
      setPrompt(data.system + "\n\n" + data.prompt);
    } catch (e) {
      setError(
        e instanceof Error ? e.message : "Prompt konnte nicht geladen werden.",
      );
    } finally {
      setBusy(false);
    }
  }
  return (
    <Modal title="Bewertung im Detail" drawer onClose={onClose}>
      <div className="detail-content">
        <div className="detail-eyebrow">
          {detail.requirement.id} <span>{detail.supplier.name}</span>
        </div>
        <h3>{detail.requirement.title}</h3>
        <p className="requirement-full">{detail.requirement.text}</p>
        <div className="detail-meta">
          <span>{detail.requirement.priority}-Anforderung</span>
          <span>{detail.requirement.source}</span>
        </div>
        {detail.requirement.conditions && (
          <p className="field-hint">
            <strong>Geltende Bedingungen:</strong>{" "}
            {detail.requirement.conditions}
          </p>
        )}
        {!!detail.requirement.evidence?.length && (
          <details className="decision-details">
            <summary>Sollanforderung im Referenzlastenheft</summary>
            {detail.requirement.evidence.map((e, i) => {
              const doc = project.documents.find((d) => d.id === e.document_id);
              return (
                <div className="evidence-card" key={i}>
                  <strong>
                    {doc?.name ?? "Referenzquelle"} ·{" "}
                    {doc?.sections.find((s) => s.id === e.section_id)?.label ??
                      e.section_id}
                  </strong>
                  <blockquote>{e.quote}</blockquote>
                  {doc && (
                    <button
                      className="text-button"
                      onClick={() => onDocument(doc)}
                    >
                      Original öffnen <ArrowUpRight size={13} />
                    </button>
                  )}
                </div>
              );
            })}
          </details>
        )}
        <hr />
        <StatusBadge status={result?.status} />
        {isMandatory && (
          <p className="field-hint">
            Dieses Einzelurteil beeinflusst die Muss-Freigabe. Erst eine
            fachliche Prüfung von Status und Belegen gibt es dafür frei; eine
            ungeprüfte KI-Bewertung führt auch nicht zum Ausschluss.
            {!result?.reviewed_at && " Fachliche Prüfung noch ausstehend."}
          </p>
        )}
        {result ? (
          <>
            <h4>Begründung</h4>
            <p>{result.rationale}</p>
            <div className="evidence-heading">
              <h4>Quellenbelege</h4>
              <span>
                <ShieldCheck size={13} />
                Wortlaut in Erfassung geprüft
              </span>
            </div>
            {result.evidence.map((e, i) => {
              const doc = project.documents.find((d) => d.id === e.document_id);
              const section = doc?.sections.find((s) => s.id === e.section_id);
              if (!doc || !section)
                return (
                  <p key={i} className="run-error">
                    Die Quelle dieses historischen Belegs ist in dieser Ansicht
                    nicht verfügbar.
                  </p>
                );
              return (
                <div className="evidence-card" key={i}>
                  <div>
                    <FileText size={15} />
                    <strong>{doc.name}</strong>
                    <span>{section.label}</span>
                  </div>
                  <blockquote>{e.quote}</blockquote>
                  <button
                    className="text-button"
                    onClick={() => onDocument(doc)}
                  >
                    Quelle und Original öffnen <ArrowUpRight size={13} />
                  </button>
                </div>
              );
            })}
            {!result.evidence.length && (
              <p className="muted">
                Kein unterstützender Beleg in den bereitgestellten Texten
                gefunden.
              </p>
            )}
            {result.clarification && (
              <div className="clarification">
                <h4>
                  <CircleHelp size={16} />
                  Mit dem Lieferanten klären
                </h4>
                <p>{result.clarification}</p>
              </div>
            )}
            <div className="detail-footnote">
              {result.model === "human-review"
                ? "Manuelle Erstbewertung"
                : result.mode === "demo"
                  ? "Fiktive, vorbereitete Demobewertung"
                  : "Erstellt mit GitHub Copilot"}{" "}
              · {result.model}
              <br />
              {new Date(result.created_at).toLocaleString("de")} ·{" "}
              {result.prompt_version}
              {result.reviewer && (
                <>
                  <br />
                  Fachlich geprüft von {result.reviewer}
                  {result.reviewed_at
                    ? ` · ${new Date(result.reviewed_at).toLocaleString("de")}`
                    : ""}
                </>
              )}
              <br />
              Die Belegprüfung kontrolliert den Wortlaut in der Erfassung.
              PDF-Erfassung und fachliche Schlussfolgerung bitte am Original
              prüfen.
            </div>
          </>
        ) : (
          <div className="detail-empty">
            <Clock3 size={24} />
            <p>Diese Kombination wurde noch nicht ausgewertet.</p>
            <span>Starte die Analyse in der Vergleichsmatrix.</span>
          </div>
        )}
        <button
          className="button secondary prompt-button"
          disabled={busy}
          onClick={() => void showPrompt()}
        >
          {prompt ? "Prompt ausblenden" : "Prüfprompt ansehen"}
        </button>
        {error && (
          <p className="run-error" role="alert">
            {error}
          </p>
        )}
        {prompt && <pre className="prompt-preview">{prompt}</pre>}
        <hr />
        <button
          className="button secondary"
          disabled={busy || (!reviewOpen && (running || decisionDirty))}
          onClick={() => setReviewOpen(!reviewOpen)}
        >
          {reviewOpen ? "Prüfung schließen" : "Fachlich prüfen / korrigieren"}
        </button>
        {decisionDirty && (
          <p className="field-hint" role="status">
            Die Entscheidungsmatrix enthält ungespeicherte Änderungen. Bitte diese
            zuerst unter „Entscheidungsmatrix“ speichern oder den Entwurf verwerfen;
            eine fachliche Prüfung erzeugt eine neue Projektversion.
          </p>
        )}
        {resultChanged && (
          <div className="information-note" role="status">
            <Clock3 size={18} />
            <p>
              Die Bewertung wurde zwischenzeitlich aktualisiert. Dein Entwurf bleibt
              erhalten; bitte den aktuellen Stand oben prüfen.{" "}
              <button
                type="button"
                className="text-button"
                disabled={busy}
                onClick={() => removeSession(draftKey + ":draft")}
              >
                Entwurf verwerfen und aktuellen Stand übernehmen
              </button>
            </p>
          </div>
        )}
        {reviewOpen && (
          <form
            className="assessment-review"
            onSubmit={(e) => {
              e.preventDefault();
              void saveReview();
            }}
          >
            <p className="field-hint">
              Die Korrektur wird mit Quellen und prüfender Person gespeichert.
              Frühere Bewertungen bleiben als Historie erhalten.
            </p>
            <label className="compact-field">
              <span>Prüfende Person</span>
              <input
                required
                maxLength={120}
                value={reviewer}
                onChange={(e) => setReviewer(e.target.value)}
              />
            </label>
            <label className="compact-field">
              <span>Erfüllungsstatus</span>
              <select
                value={reviewStatus}
                onChange={(e) => setReviewStatus(e.target.value as Status)}
              >
                {Object.entries(labels).map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <label className="compact-field">
              <span>Fachliche Begründung</span>
              <textarea
                required
                minLength={10}
                rows={4}
                value={rationale}
                onChange={(e) => setRationale(e.target.value)}
              />
            </label>
            {evidence.map((item, index) => (
              <div key={index} className="evidence-editor">
                <label className="compact-field">
                  <span>Quelldokument</span>
                  <select
                    required
                    value={item.document_id}
                    onChange={(e) =>
                      setEvidence(
                        evidence.map((v, i) =>
                          i === index
                            ? {
                                ...v,
                                document_id: e.target.value,
                                section_id: "",
                                quote: "",
                              }
                            : v,
                        ),
                      )
                    }
                  >
                    <option value="">Quelle wählen</option>
                    {allowedDocuments.map((d) => (
                      <option key={d.id} value={d.id}>
                        {d.name}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="compact-field">
                  <span>Seite / Abschnitt</span>
                  <select
                    required
                    value={item.section_id}
                    onChange={(e) =>
                      setEvidence(
                        evidence.map((v, i) =>
                          i === index
                            ? { ...v, section_id: e.target.value }
                            : v,
                        ),
                      )
                    }
                  >
                    <option value="">Abschnitt wählen</option>
                    {allowedDocuments
                      .find((d) => d.id === item.document_id)
                      ?.sections.map((s) => (
                        <option key={s.id} value={s.id}>
                          {s.label}
                        </option>
                      ))}
                  </select>
                </label>
                <label className="compact-field">
                  <span>Wörtlicher Beleg aus der Erfassung</span>
                  <textarea
                    required
                    minLength={8}
                    maxLength={4000}
                    rows={3}
                    value={item.quote}
                    onChange={(e) =>
                      setEvidence(
                        evidence.map((v, i) =>
                          i === index ? { ...v, quote: e.target.value } : v,
                        ),
                      )
                    }
                  />
                </label>
                <button
                  className="text-button"
                  type="button"
                  onClick={() =>
                    setEvidence(evidence.filter((_, i) => i !== index))
                  }
                >
                  Beleg entfernen
                </button>
              </div>
            ))}
            <button
              className="button secondary"
              type="button"
              onClick={() =>
                setEvidence([
                  ...evidence,
                  { document_id: "", section_id: "", quote: "" },
                ])
              }
            >
              Beleg ergänzen
            </button>
            <label className="compact-field">
              <span>Klärungsbedarf</span>
              <textarea
                rows={2}
                value={clarification}
                onChange={(e) => setClarification(e.target.value)}
              />
            </label>
            <button
              className="button primary"
              disabled={
                busy || running || decisionDirty || !reviewer.trim() || rationale.trim().length < 10
              }
              type="submit"
            >
              Fachliche Prüfung speichern
            </button>
          </form>
        )}
      </div>
    </Modal>
  );
}
