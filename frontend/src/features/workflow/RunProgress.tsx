import { Check, LoaderCircle, Pause } from "lucide-react";
import { useState } from "react";
import { runLabels, type Project } from "../../api/types";
import { DiagnosticDownload } from "../../shared/components/DiagnosticDownload";
import { LiveActivity } from "./LiveActivity";

const issueLabels = {
  failed: ["Fehler", "Fehler"],
  blocked: ["Blockierung", "Blockierungen"],
  warning: ["Hinweis", "Hinweise"],
} as const;

function AnalysisWarnings({ warnings }: { warnings: string[] }) {
  const [expanded, setExpanded] = useState(false);
  return (
    <>
      <ul>{(expanded ? warnings : warnings.slice(0, 5)).map(w => <li key={w}>{w}</li>)}</ul>
      {warnings.length > 5 && (
        <button type="button" className="text-button" aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}>
          {expanded ? "Weniger anzeigen" : `${warnings.length - 5} weitere anzeigen`}
        </button>
      )}
    </>
  );
}

function ProcessingIssues({ project, finished }: { project: Project; finished: boolean }) {
  const issues = Object.values(project.analysis?.processing_issues ?? {});
  const supplierNames = new Map(project.suppliers.map(s => [s.id, s.name]));
  const documentNames = new Map(project.documents.map(d => [d.id, d.name]));
  const sections = (["failed", "blocked", "warning"] as const).map(status => {
    const matching = issues.filter(issue => issue.status === status);
    const groups = new Map<string, string[]>();
    for (const issue of matching) {
      const target = [
        issue.requirement_id, issue.criterion_id,
        issue.document_id && (documentNames.get(issue.document_id) ?? issue.document_id),
      ].filter(Boolean).join(" · ") || issue.phase;
      const supplier = issue.supplier_id && (supplierNames.get(issue.supplier_id) ?? issue.supplier_id);
      const attempts = issue.attempts === 1 ? " (1 Modellversuch)"
        : issue.attempts > 1 ? ` (${issue.attempts} Modellversuche)` : "";
      const targets = groups.get(issue.reason) ?? [];
      targets.push((supplier ? `${target} · ${supplier}` : target) + attempts);
      groups.set(issue.reason, targets);
    }
    const label = (n: number) => issueLabels[status][n === 1 ? 0 : 1];
    return { status, count: matching.length, groups, label };
  }).filter(section => section.count > 0);
  if (!sections.length) return null;
  return (
    <details className="coverage-details" open={finished && sections.some(s => s.status !== "warning")}>
      <summary>{sections.map(s => `${s.count} ${s.label(s.count)}`).join(" · ")}</summary>
      <p>Bei Hinweisen läuft die Prüfung weiter. Beim Fortsetzen werden Fehler erneut bearbeitet.</p>
      <ul>{sections.map(({ status, groups, label }) => Array.from(groups, ([reason, targets]) => (
        <li key={status + ":" + reason}>
          <strong>{targets.length} {label(targets.length)} · {reason}</strong>
          {targets.length > 3 ? (
            <details>
              <summary>{targets.length} betroffene Ziele</summary>
              {targets.join(", ")}
            </details>
          ) : <> · {targets.join(", ")}</>}
        </li>
      )))}</ul>
    </details>
  );
}

export function RunProgress({ project }: { project: Project }) {
  const { run, results, requirements, suppliers, documents } = project;
  const running = run.status === "running";
  if (run.status === "idle") return null;
  const finished = ["completed", "completed_with_warnings"].includes(run.status);
  const warnings = [...new Set(project.analysis?.warnings)];
  const openPoints = project.analysis?.review_required?.length ?? 0;
  const reading = run.stage === "reading";
  const structuring = run.stage === "document_structuring";
  const deduplicating = run.stage === "requirement_deduplication";
  const planning = run.stage === "comparison_planning";
  const comparison = project.analysis?.comparison_progress;
  const preparing =
    !finished &&
    (structuring || deduplicating || planning || run.stage === "mapping" || run.stage === "indexing");
  const pdfs = documents.filter((d) => d.active !== false && d.page_count > 0);
  const images = documents.filter((d) => d.active !== false).flatMap((d) => d.images ?? []);
  const savedPlans = documents.filter((d) => d.active !== false && project.analysis?.document_plans?.[d.id]).length;
  const jobs = Object.values(project.analysis?.jobs ?? {});
  const coverage = Object.values(project.analysis?.coverage ?? {});
  const coveredSections =
    project.analysis?.covered_sections ??
    new Set(
      coverage
        .filter((c) => c.complete)
        .map((c) => `${c.document_id}:${c.section_id}`),
    ).size;
  const completedJobs =
    project.analysis?.job_counts?.completed ??
    jobs.filter((j) => j.status === "completed").length;
  const failedJobs =
    project.analysis?.job_counts?.failed ??
    jobs.filter((j) => j.status === "failed").length;
  const jobCount = project.analysis?.job_counts
    ? Object.values(project.analysis.job_counts).reduce((a, b) => a + b, 0)
    : jobs.length;
  const total = reading
    ? pdfs.reduce((n, d) => n + d.page_count, 0) + images.length
    : requirements.length * suppliers.length;
  const count = reading
    ? pdfs.reduce((n, d) => n + d.sections.length, 0) + images.filter((i) => i.status === "completed").length
    : results.length;
  const percent = total ? Math.round((count / total) * 100) : 0;
  const attention = results.filter((r) => r.status !== "fulfilled").length;
  const requirement = requirements.find(
    (r) => r.id === run.current_requirement,
  );
  const supplier = suppliers.find((s) => s.id === run.current_supplier);
  const document = documents.find((d) => d.id === run.current_document);
  const current = reading
    ? `Erfasse Dokumentbilder${run.current_page ? ` · Seite ${run.current_page}` : ""}`
    : structuring ? "Dokumente fachlich gliedern"
    : deduplicating ? "Offensichtliche Dopplungen zusammenführen"
    : planning ? "Fachliche Vergleichspakete planen"
    : run.stage === "mapping"
      ? "Referenzanforderungen und Kriterien zuordnen"
      : run.stage === "indexing"
        ? "Angebotsaussagen erschließen"
        : run.stage === "reviewing"
          ? "Belege und Gegenbelege zusammenführen"
          : `Prüfe ${requirement?.reference ?? requirement?.id ?? "Anforderungen"}${supplier ? " · " + supplier.name : ""}`;
  return (
    <div className={"run-panel " + (run.status === "completed" ? "done" : "")}>
      <div className="run-line">
        <span>
          {running ? (
            <LoaderCircle size={16} className="spin" />
          ) : run.status === "completed" ? (
            <Check size={17} />
          ) : (
            <Pause size={15} />
          )}
          <strong>{running ? current : runLabels[run.status]}</strong>
          <span className="run-detail">
            {preparing
              ? structuring ? `${savedPlans} Dokumentpläne gespeichert` : `${completedJobs} abgeschlossene Teilprüfungen`
              : `${count} von ${total} ${reading ? "Seiten / Bilder" : "Bewertungen"}`}
          </span>
        </span>
        {!preparing && <strong>{percent} %</strong>}
      </div>
      <div
        className="progress-track"
        role="progressbar"
        aria-label={reading ? "Erfassungsfortschritt" : "Analysefortschritt"}
        aria-valuemin={0}
        aria-valuemax={preparing ? undefined : Math.max(1, total)}
        aria-valuenow={preparing ? undefined : count}
      >
        <div style={{ width: (preparing ? 25 : percent) + "%" }} />
      </div>
      <div className="run-caption">
        {run.pause_requested
          ? "Pause nach dem aktuellen Schritt."
          : running
            ? ((reading
                ? document?.name
                : structuring ? document?.name
                : deduplicating ? "Nur der Anforderungskatalog wird geprüft. Der Referenztext wird nicht erneut gelesen."
                : preparing
                  ? "Bearbeitete Abschnitte werden gespeichert. Weitere Anforderungen können hinzukommen."
                  : requirement?.title) ?? "Weitere Belege werden geprüft …")
            : reading
              ? "Gespeicherte Seiten bleiben beim Fortsetzen erhalten."
              : `${results.length - attention} erfüllt · ${attention} mit Klärungsbedarf`}
        {run.mode === "demo" && <span>Simulierter Ablauf · keine KI</span>}
      </div>
      {run.mode === "copilot" && <LiveActivity projectId={project.id} running={running} runId={run.id} />}
      {run.mode === "copilot" && (
        <details className="coverage-details">
          <summary>Kontext und Antwortbudget</summary>
          <p>Eingabe: {run.requested_input_tokens?.toLocaleString("de-DE") ?? "–"} Token angefordert,
            {" "}{run.job_input_tokens?.toLocaleString("de-DE") ?? "–"} wirksam.</p>
          <p>Antwort: {run.requested_output_tokens == null
            ? "Providermaximum angefordert"
            : `${run.requested_output_tokens.toLocaleString("de-DE")} Token angefordert`},
            {" "}{run.output_tokens == null ? "Grenze noch unbekannt" : `${run.output_tokens.toLocaleString("de-DE")} Token Obergrenze`} · Reserve:
            {" "}{run.context_reserve_tokens?.toLocaleString("de-DE") ?? "–"} Token.</p>
          <p>{run.limits_source === "copilot-model-metadata" ? "Grenzen aus den Copilot-Modellinformationen." : "Vorläufige Grenzen; Modellinformationen noch nicht bestätigt."}
            {" "}Promptgrößen sind Schätzwerte. Eingabe und Reserve begrenzen den Antwortumfang.</p>
          {!!project.analysis?.effective_job_output_limits?.length && <p>Wirksame Antwortgrenzen der Aufträge: {project.analysis.effective_job_output_limits.map(n => n.toLocaleString("de-DE")).join(", ")} Token.</p>}
        </details>
      )}
      {project.analysis?.metrics?.merged_duplicates !== undefined && (
        <p>{project.analysis.metrics.extracted_requirements} extrahierte Anforderungen · {project.analysis.metrics.merged_duplicates} Dopplungen zusammengeführt · {project.analysis.metrics.deduplicated_requirements} verbleiben.
          {" "}Dies ist keine Prüfung der Extraktionsqualität.</p>
      )}
      {run.analysis_mode === "catalogue_batched" && comparison && <details className="coverage-details" open>
        <summary>Vergleich in Paketen · bis zu {run.comparison_batch_size ?? 10} Anforderungen je Aufruf · höchstens {run.comparison_session_limit ?? 100} je Session</summary>
        <p>{comparison.requirements_processed} von {comparison.requirements_total} Anforderung-Lieferant-Paaren bearbeitet · {comparison.valid_results} gültige Bewertungen · {comparison.open_pairs} offen.</p>
        <p>{comparison.packets_processed} von {comparison.packets_planned} Paketen bearbeitet.</p>
        <p>Vergleich in dieser Ausführung: {comparison.sessions_this_run} Sessions · {comparison.calls_this_run} Modellaufrufe, davon {comparison.corrections_this_run} Korrekturen.</p>
        <p>Provider-Cache: {comparison.cache_read_tokens == null ? "Verbrauch unbekannt" : `${comparison.cache_read_tokens.toLocaleString("de-DE")} gelesene Token`} · {comparison.cache_unknown_calls} Aufrufe ohne Cache-Angabe.</p>
        <p>Beim Fortsetzen werden gespeicherte Bewertungen übernommen.</p>
      </details>}
      {(jobCount > 0 || coverage.length > 0 || coveredSections > 0 || warnings.length > 0 || openPoints > 0) && (
        <details className="coverage-details">
          <summary>
            {coveredSections} Quellenabschnitte bearbeitet · {completedJobs}{" "}
            Teilprüfungen abgeschlossen
          </summary>
          <p>
            Die Abdeckung zählt verarbeitete Quellenabschnitte. Fachliche Aussagen können fehlen.
          </p>
          <div className="status-counts">
            <span>
              Referenz:{" "}
              {project.analysis?.reference_complete
                ? "Durchgang abgeschlossen"
                : running ? "In Bearbeitung" : "Unvollständig"}
            </span>
            <span>
              Angebote:{" "}
              {project.analysis?.offers_complete
                ? "Durchgang abgeschlossen"
                : running ? "In Bearbeitung" : "Unvollständig"}
            </span>
            <span>{failedJobs} fehlgeschlagene Teilprüfungen</span>
            {openPoints > 0 && <span>{openPoints} {openPoints === 1 ? "offener Punkt" : "offene Punkte"}</span>}
          </div>
          {!!project.analysis?.unassigned_requirement_ids?.length && (
            <p>
              Ohne Kriterienzuordnung:{" "}
              {project.analysis.unassigned_requirement_ids.join(", ")}. Diese
              Anforderungen bleiben in der Anforderungsmatrix erhalten.
            </p>
          )}
          {warnings.length > 0 && <AnalysisWarnings key={run.id ?? project.id} warnings={warnings} />}
        </details>
      )}
      <ProcessingIssues project={project} finished={finished || run.status === "failed"} />
      {run.error && (
        <p className="run-error" role="alert">
          {run.error}
        </p>
      )}
      {run.mode === "copilot" && <DiagnosticDownload projectId={project.id} />}
    </div>
  );
}
