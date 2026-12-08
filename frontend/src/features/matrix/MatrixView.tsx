import { useMemo, useState } from "react";
import { useSessionState } from "../../shared/sessionState";
import {
  ChevronLeft,
  ChevronRight,
  Download,
  LoaderCircle,
  Pause,
  Play,
  Search,
  Square,
} from "lucide-react";
import type { ComparisonController } from "../../shared/hooks/useComparison";
import { labels, type Detail, type Project, type Requirement } from "../../api/types";
import { MatrixTable } from "./MatrixTable";
import { ProjectSummary } from "./ProjectSummary";
import { RunProgress } from "../workflow/RunProgress";
import { OutdatedScores } from "./OutdatedScores";

const PAGE_SIZE = 6;
export function MatrixView({
  state,
  project,
  onDetail,
  onDiscuss,
}: {
  state: ComparisonController;
  project: Project;
  onDetail: (detail: Detail) => void;
  onDiscuss?: (requirement: Requirement) => void;
}) {
  const [search, updateSearch] = useSessionState(`matrix:${project.id}:search`, "");
  const [filter, updateFilter] = useSessionState(`matrix:${project.id}:filter`, "all");
  const [page, setPage] = useSessionState(`matrix:${project.id}:page`, 0);
  const [deviationSelection, setDeviationSelection] = useState({
    projectId: project.id,
    enabled: false,
  });
  const includeDeviations =
    deviationSelection.projectId === project.id && deviationSelection.enabled;
  const reportsAvailable = ["completed", "completed_with_warnings"].includes(
    project.run.status,
  );
  const setSearch = (value: string) => { updateSearch(value); setPage(0); };
  const setFilter = (value: string) => { updateFilter(value); setPage(0); };
  const { busy, mode, connection, run, control, setView } = state;
  const running = project.run.status === "running";
  const retryable = Object.values(project.analysis?.processing_issues ?? {})
    .some(issue => issue.status === "failed" || issue.status === "blocked");
  const filtered = useMemo(
    () =>
      project.requirements.filter((r) => {
        if (
          !(r.id + " " + r.title + " " + r.text + " " + r.category + " " + (r.source_label ?? ""))
            .toLocaleLowerCase("de")
            .includes(search.toLocaleLowerCase("de"))
        )
          return false;
        if (filter === "all") return true;
        const results = project.results.filter(
          (a) => a.requirement_id === r.id,
        );
        if (filter === "pending")
          return results.length < project.suppliers.length;
        return results.some((a) =>
          filter === "open" ? a.status !== "fulfilled" : a.status === filter,
        );
      }),
    [project, search, filter],
  );
  const pageCount = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const currentPage = Math.min(page, pageCount - 1);
  return (
    <>
      <ProjectSummary
        project={project}
        onDemo={() => void state.loadDemo()}
        demoDisabled={!!busy || running}
        demoMode={mode === "demo"}
        onDocuments={() => setView("documents")}
      />
      <RunProgress project={project} />
      <OutdatedScores reasons={project.analysis?.scores_outdated} disabled={running || !!busy} onStart={state.openStart} />
      <div className="matrix-panel">
        <div className="matrix-toolbar">
          <h2>Vergleichsmatrix</h2>
          <label className="search-field">
            <Search size={16} />
            <input
              aria-label="Anforderungen suchen"
              placeholder="Anforderung suchen …"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
          </label>
          <select
            aria-label="Bewertungen filtern"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          >
            <option value="all">Alle Anforderungen</option>
            <option value="open">Mit Klärungsbedarf</option>
            <option value="pending">Ausstehend</option>
            {Object.entries(labels).map(([key, value]) => (
              <option key={key} value={key}>
                {value}
              </option>
            ))}
          </select>
          <div className="action-group">
            {reportsAvailable && (
              <label className="check-field">
                <input
                  type="checkbox"
                  aria-label="Bekannte Abweichungen einschließen"
                  checked={includeDeviations}
                  onChange={(event) =>
                    setDeviationSelection({
                      projectId: project.id,
                      enabled: event.currentTarget.checked,
                    })
                  }
                />
                <span>Bekannte Abweichungen einschließen</span>
              </label>
            )}
            {project.results.length > 0 && (
              <a
                className="button secondary"
                href={`/api/projects/${project.id}/export`}
              >
                <Download size={16} />
                Excel exportieren
              </a>
            )}
            {running ? (
              <>
                <button
                  className="button secondary"
                  disabled={!!busy || project.run.pause_requested}
                  onClick={() => void control("pause")}
                >
                  <Pause size={15} />
                  {project.run.pause_requested
                    ? "Pause angefordert"
                    : "Pausieren"}
                </button>
                <button
                  className="icon-button stop-button"
                  title="Analyse stoppen und Ergebnisse behalten"
                  aria-label="Analyse stoppen"
                  onClick={() => void control("cancel")}
                  disabled={!!busy}
                >
                  <Square size={16} />
                </button>
              </>
            ) : (
              (project.run.status === "completed_with_warnings" ? retryable : project.run.status !== "completed" || mode === "copilot") && (
                <button
                  className="button primary"
                  onClick={() => void run()}
                  disabled={!!busy}
                >
                  {busy === "start" ? (
                    <LoaderCircle size={16} className="spin" />
                  ) : (
                    <Play size={16} fill="currentColor" />
                  )}
                  {project.run.status === "completed_with_warnings"
                    ? "Offene Punkte erneut prüfen"
                    : project.run.status === "completed"
                    ? "Erneut prüfen"
                    : project.run.started_at
                      ? "Analyse fortsetzen"
                      : mode === "demo"
                        ? "Demo-Analyse starten"
                        : connection.connected
                          ? "Mit Copilot analysieren"
                          : "Copilot verbinden"}
                </button>
              )
            )}
          </div>
        </div>
        <MatrixTable
          project={project}
          requirements={filtered.slice(
            currentPage * PAGE_SIZE,
            (currentPage + 1) * PAGE_SIZE,
          )}
          onDetail={onDetail}
          onDiscuss={onDiscuss}
          canDownloadReports={reportsAvailable}
          includeDeviations={includeDeviations}
          onReset={() => {
            setSearch("");
            setFilter("all");
          }}
        />
        <div className="matrix-pagination">
          <span>
            {filtered.length
              ? `${currentPage * PAGE_SIZE + 1}–${Math.min((currentPage + 1) * PAGE_SIZE, filtered.length)} von ${filtered.length}`
              : "0"}{" "}
            Anforderungen
          </span>
          <div>
            <button
              className="icon-button"
              aria-label="Vorherige Seite"
              disabled={!currentPage}
              onClick={() => setPage(currentPage - 1)}
            >
              <ChevronLeft size={17} />
            </button>
            <span>
              Seite {currentPage + 1} / {pageCount}
            </span>
            <button
              className="icon-button"
              aria-label="Nächste Seite"
              disabled={currentPage + 1 >= pageCount}
              onClick={() => setPage(currentPage + 1)}
            >
              <ChevronRight size={17} />
            </button>
          </div>
        </div>
      </div>
    </>
  );
}
