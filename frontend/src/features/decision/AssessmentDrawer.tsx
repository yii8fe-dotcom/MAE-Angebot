import { useState } from "react";
import { removeSession, useSessionState } from "../../shared/sessionState";
import {
  ArrowUpRight,
  CircleHelp,
  Clock3,
  FileText,
  MessageSquare,
  ShieldCheck,
} from "lucide-react";
import { api, type ReviewRequest } from "../../api/api";
import type { Detail, Doc, Project, Result, Status } from "../../api/types";
import { labels } from "../../api/types";
import { Modal } from "../../shared/components/Modal";
import { StatusBadge } from "../../shared/components/StatusBadge";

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

function EvidenceQuote({ quote }: { quote: string }) {
  const [expanded, setExpanded] = useState(false);
  const characters = Array.from(quote);
  if (characters.length <= 400) return <blockquote>{quote}</blockquote>;
  return (
    <blockquote>
      {expanded ? quote : characters.slice(0, 400).join("") + "…"}{" "}
      <button type="button" className="text-button" aria-expanded={expanded}
        onClick={() => setExpanded(!expanded)}>
        {expanded ? "Weniger anzeigen" : "Mehr anzeigen"}
      </button>
    </blockquote>
  );
}

function EvidenceCard({ evidence, documents, onDocument }: {
  evidence: Result["evidence"][number]; documents: Doc[]; onDocument: (doc: Doc, sectionId: string) => void;
}) {
  const doc = documents.find(d => d.id === evidence.document_id);
  const section = doc?.sections.find(s => s.id === evidence.section_id);
  return (
    <div className="evidence-card">
      <div>
        <FileText size={15} />
        <strong>{doc?.name ?? evidence.document_id}</strong>
        <span>{section?.label ?? evidence.section_id}</span>
      </div>
      <EvidenceQuote quote={evidence.quote} />
      {doc && section ? (
        <button className="text-button" onClick={() => onDocument(doc, section.id)}>
          Original öffnen <ArrowUpRight size={13} />
        </button>
      ) : <p className="run-error">Die Quelle dieses historischen Belegs ist in dieser Ansicht nicht verfügbar.</p>}
    </div>
  );
}

function Clarification({ text }: { text: string }) {
  const prefix = "Ungeklärter Referenzkontext:";
  const reference = [];
  const supplier = [];
  for (const line of text.split(/\r?\n/).map(line => line.trim())) {
    if (line.startsWith(prefix)) {
      const context = line.slice(prefix.length).trim();
      if (context) reference.push(context);
    } else if (line) supplier.push(line);
  }
  return (
    <>
      {reference.length > 0 && (
        <div className="clarification">
          <h4>Anforderung unklar</h4>
          {reference.map((line, i) => <p key={i}>{line}</p>)}
        </div>
      )}
      {supplier.length > 0 && (
        <div className="clarification">
          <h4><CircleHelp size={16} /> Mit dem Lieferanten klären</h4>
          {supplier.map((line, i) => <p key={i}>{line}</p>)}
        </div>
      )}
    </>
  );
}

export function AssessmentDrawer({
  project,
  detail,
  onClose,
  onDocument,
  onUpdate,
  onDiscuss,
}: {
  project: Project;
  detail: Detail;
  onClose: () => void;
  onDocument: (doc: Doc, sectionId: string) => void;
  onUpdate: (project: Project) => void;
  onDiscuss?: () => void;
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
          <span title={detail.requirement.id}>{detail.requirement.reference ?? detail.requirement.id}</span>
          <span>{detail.supplier.name}</span>
        </div>
        <h3>{detail.requirement.title}</h3>
        <p className="requirement-full">{detail.requirement.text}</p>
        <div className="detail-meta">
          <span>{detail.requirement.priority}-Anforderung</span>
          {detail.requirement.source_label && <span>Lastenheft {detail.requirement.source_label}</span>}
          <span>{detail.requirement.source}</span>
        </div>
        {onDiscuss && (
          <button type="button" className="button secondary discuss-button" onClick={onDiscuss}>
            <MessageSquare size={15} aria-hidden="true" /> Im Chat besprechen
          </button>
        )}
        {detail.requirement.conditions && (
          <p className="field-hint">
            <strong>Geltende Bedingungen:</strong>{" "}
            {detail.requirement.conditions}
          </p>
        )}
        {!!detail.requirement.evidence?.length && (
          <details className="decision-details">
            <summary>Sollanforderung im Referenzlastenheft</summary>
            {detail.requirement.evidence.map((e, i) => (
              <EvidenceCard key={i} evidence={e} documents={project.documents} onDocument={onDocument} />
            ))}
          </details>
        )}
        <hr />
        <StatusBadge status={result?.status} />
        {isMandatory && (
          <p className="field-hint">
            Ein Muss-Verstoß wird markiert. Erst die manuelle Bestätigung schließt den Lieferanten aus.
          </p>
        )}
        {result ? (
          <>
            <h4>Begründung</h4>
            <p>{result.rationale}</p>
            <div className="evidence-heading">
              <h4>Quellenbelege</h4>
              {result.evidence.length > 0 && <span>
                <ShieldCheck size={13} />
                Wortlaut mit der Erfassung abgeglichen
              </span>}
            </div>
            {result.evidence.length > 0 ? (
              <EvidenceCard evidence={result.evidence[0]} documents={project.documents} onDocument={onDocument} />
            ) : (
              <p className="muted">
                Kein Beleg im erfassten Text.
              </p>
            )}
            {result.evidence.length > 1 && (
              <details className="decision-details">
                <summary>{result.evidence.length - 1} {result.evidence.length === 2 ? "weiteren Beleg" : "weitere Belege"} anzeigen</summary>
                {result.evidence.slice(1).map((e, i) => (
                  <EvidenceCard key={i} evidence={e} documents={project.documents} onDocument={onDocument} />
                ))}
              </details>
            )}
            {result.clarification && <Clarification text={result.clarification} />}
            <div className="detail-footnote">
              {result.model === "human-review"
                ? "Manuelle Erstbewertung"
                : result.mode === "demo"
                  ? "Demobewertung"
                  : "Erstellt mit GitHub Copilot"}{" "}
              · {new Date(result.created_at).toLocaleString("de")}
              {result.reviewer && (
                <>
                  <br />
                  Fachlich geprüft von {result.reviewer}
                  {result.reviewed_at
                    ? ` · ${new Date(result.reviewed_at).toLocaleString("de")}`
                    : ""}
                </>
              )}
            </div>
          </>
        ) : (
          <div className="detail-empty">
            <Clock3 size={24} />
            <p>Bewertung ausstehend.</p>
            <span>Starte die Analyse im Angebotsvergleich.</span>
          </div>
        )}
        {error && (
          <p className="run-error" role="alert">
            {error}
          </p>
        )}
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
            Speichere oder verwirf zuerst den Matrixentwurf. Die fachliche Prüfung erstellt eine neue Projektversion.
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
              Korrekturen werden mit Quellen und prüfender Person versioniert.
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
        <details className="decision-details">
          <summary>Prüfdetails</summary>
          {result && <p className="field-hint">Modell: {result.model} · Promptversion: {result.prompt_version}</p>}
          <button
            className="button secondary prompt-button"
            disabled={busy}
            onClick={() => void showPrompt()}
          >
            {prompt ? "Prompt ausblenden" : "Prüfprompt ansehen"}
          </button>
          {prompt && <pre className="prompt-preview">{prompt}</pre>}
        </details>
      </div>
    </Modal>
  );
}
