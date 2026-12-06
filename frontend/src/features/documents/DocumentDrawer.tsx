import { useEffect, useRef, useState } from "react";
import { useSessionState } from "../../shared/sessionState";
import {
  ChevronLeft,
  ChevronRight,
  Download,
  FileText,
  TriangleAlert,
} from "lucide-react";
import { readerLabels, type Doc } from "../../api/types";
import { Modal } from "../../shared/components/Modal";
import { PdfPageImage } from "./PdfPageImage";

export function DocumentDrawer({
  doc,
  projectId,
  onClose,
  initialPage = 1,
  sectionId,
}: {
  doc: Doc;
  projectId: string;
  onClose: () => void;
  initialPage?: number;
  sectionId?: string;
}) {
  const [savedPage, setSavedPage] = useSessionState(`document:${projectId}:${doc.id}:${initialPage}:page`, initialPage);
  const [sourcePage, setSourcePage] = useState(() => {
    const match = /^p(\d+)$/.exec(sectionId ?? "");
    return match ? Math.min(doc.page_count, Math.max(1, Number(match[1]))) : initialPage;
  });
  const [page, setPage] = sectionId ? [sourcePage, setSourcePage] : [savedPage, setSavedPage];
  const pdf = doc.page_count > 0;
  const target = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!pdf) target.current?.scrollIntoView({ block: "start" });
  }, [pdf, sectionId]);
  const base = `/api/projects/${projectId}/documents/${doc.id}`;
  const sections = pdf
    ? doc.sections.filter((s) => s.id === `p${page}`)
    : doc.sections;
  return (
    <Modal title="Dokument und Quelle" drawer onClose={onClose}>
      <div className="detail-content">
        <div className="doc-view-title">
          <FileText size={24} />
          <h3>{doc.name}</h3>
        </div>
        <p className="field-hint">
          {readerLabels[doc.reader]}
          {doc.reader_model ? ` · ${doc.reader_model}` : ""} ·{" "}
          {pdf
            ? `${doc.sections.length}/${doc.page_count} Seiten erfasst`
            : `${doc.sections.length} Abschnitte`}
        </p>
        {!doc.read_complete && (
          <div className="information-note">
            <FileText size={18} />
            <p>
              Erfassung unvollständig. Ausstehende Bilder werden beim Analysestart gelesen.
            </p>
          </div>
        )}
        {!pdf && doc.original_path && (
          <a className="button secondary" href={`${base}/original`}>
            <Download size={14} />
            Originaldatei herunterladen
          </a>
        )}
        {pdf && (
          <>
            <div className="page-controls">
              <button
                className="icon-button"
                aria-label="Vorherige PDF-Seite"
                disabled={page === 1}
                onClick={() => setPage(page - 1)}
              >
                <ChevronLeft size={18} />
              </button>
              <span>
                Seite {page} von {doc.page_count}
              </span>
              <button
                className="icon-button"
                aria-label="Nächste PDF-Seite"
                disabled={page === doc.page_count}
                onClick={() => setPage(page + 1)}
              >
                <ChevronRight size={18} />
              </button>
              <a className="text-button" href={`${base}/original`}>
                <Download size={14} />
                Original-PDF
              </a>
            </div>
            <PdfPageImage
              key={`${doc.id}-${page}`}
              src={`${base}/pages/${page}`}
              label={`Originalseite ${page} aus ${doc.name}`}
            />
          </>
        )}
        {sections.map((section) => (
          <section className="source-section" key={section.id}
            aria-current={section.id === sectionId ? "location" : undefined}
            ref={section.id === sectionId ? target : undefined}>
            <h4>
              {pdf ? "Erfasster Inhalt · " : ""}
              {section.label}
            </h4>
            <pre>{section.text}</pre>
            {section.source_path && (
              <details><summary>Herkunft anzeigen</summary>
                <p>{section.source_part} · {section.source_path}</p><p>{section.id}</p>
              </details>
            )}
            {doc.images?.filter((image) => image.section_id === section.id).map((image) => (
              <div key={image.id}>
                {image.status !== "unsupported" && <img style={{ maxWidth: "100%" }} loading="lazy"
                  src={`${base}/images/${image.id}`} alt={`Eingebettetes Originalbild · ${section.label}`} />}
                <p>{image.status === "completed" ? image.uncertainties.length ? "Mit Copilot geprüft · Leselücken beachten" : "Mit Copilot erfasst" : image.status === "pending" ? "Bilderfassung ausstehend" : image.reason}</p>
                {image.description && <p><strong>KI-Beschreibung: </strong>{image.description}</p>}
                {image.uncertainties.map((warning, i) => <p className="import-warning" key={i}>{warning}</p>)}
              </div>
            ))}
          </section>
        ))}
        {pdf && !sections.length && (
          <p className="muted">
            Noch kein erfasster Inhalt.
          </p>
        )}
        {doc.warnings.map((w, i) => (
          <p className="import-warning" key={i}>
            <TriangleAlert size={16} />
            {w}
          </p>
        ))}
        {doc.unprocessed_objects?.map((item, i) => (
          <p className="import-warning" key={`unprocessed-${i}`}><TriangleAlert size={16} />{item.reason}</p>
        ))}
        <details className="coverage-details">
          <summary>Technische Details</summary>
          <p>{(doc.size / 1024).toLocaleString("de-DE", { maximumFractionDigits: 1 })} KB</p>
          {doc.reader === "pdf_extractor" && doc.read_complete && (
            <a className="text-button" href={`${base}/canonical`}>
              <Download size={14} />
              Vollständiges Extractor-Ergebnis
            </a>
          )}
          <p className="hash-line">SHA-256: {doc.sha256}</p>
        </details>
      </div>
    </Modal>
  );
}
