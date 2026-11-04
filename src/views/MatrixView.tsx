import { useMemo } from "react";
import { useSessionState } from "../sessionState";
import {
  ChevronLeft,
  ChevronRight,
  CircleHelp,
  Download,
  LoaderCircle,
  Pause,
  Play,
  Search,
  Square,
} from "lucide-react";
import type { ComparisonController } from "../hooks/useComparison";
import { labels, type Detail, type Project } from "../types";
import { MatrixTable } from "../components/MatrixTable";
import { ProjectSummary } from "../components/ProjectSummary";
import { RunProgress } from "../components/RunProgress";

const PAGE_SIZE = 6;
export function MatrixView({
  state,
  project,
  onDetail,
}: {
  state: ComparisonController;
  project: Project;
  onDetail: (detail: Detail) => void;
}) {
  const [search, updateSearch] = useSessionState(`matrix:${project.id}:search`, "");
  const [filter, updateFilter] = useSessionState(`matrix:${project.id}:filter`, "all");
  const [page, setPage] = useSessionState(`matrix:${project.id}:page`, 0);
  const setSearch = (value: string) => { updateSearch(value); setPage(0); };
  const setFilter = (value: string) => { updateFilter(value); setPage(0); };
  const { busy, mode, connection, run, control, setView } = state;
  const running = project.run.status === "running";
  const filtered = useMemo(
    () =>
      project.requirements.filter((r) => {
        if (
          !(r.id + " " + r.title + " " + r.text + " " + r.category)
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
        onDocuments={() => setView("documents")}
      />
      <div className="section-heading">
        <div>
          <h2>Vergleichsmatrix</h2>
          <p>Eine Zeile pro Anforderung. Eine Bewertung pro Angebot.</p>
        </div>
        <div className="action-group">
          {project.results.length > 0 && (
            <a
              className="button secondary"
              href={`/api/projects/${project.id}/export`}
            >
              <Download size={16} />
              {project.matrix ? "Evaluationsmatrix herunterladen" : "Excel exportieren"}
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
                title="Analyse beenden; Ergebnisse behalten"
                aria-label="Analyse stoppen"
                onClick={() => void control("cancel")}
                disabled={!!busy}
              >
                <Square size={16} />
              </button>
            </>
          ) : (
            (project.run.status !== "completed" || mode === "copilot") && (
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
                  ? "Offene Punkte erneut versuchen"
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
      <RunProgress project={project} />
      <div className="matrix-panel">
        <div className="matrix-toolbar">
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
            <option value="pending">Noch ausstehend</option>
            {Object.entries(labels).map(([key, value]) => (
              <option key={key} value={key}>
                {value}
              </option>
            ))}
          </select>
        </div>
        <MatrixTable
          project={project}
          requirements={filtered.slice(
            currentPage * PAGE_SIZE,
            (currentPage + 1) * PAGE_SIZE,
          )}
          onDetail={onDetail}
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
        <div className="matrix-footer">
          <CircleHelp size={15} />
          Ein Klick auf eine Bewertung öffnet Begründung und Quellenstellen.
        </div>
      </div>
      <div className="status-legend">
        {Object.entries(labels).map(([key, label]) => (
          <button
            className={filter === key ? "selected" : ""}
            key={key}
            onClick={() => setFilter(filter === key ? "all" : key)}
          >
            <span className={"legend-square " + key} />
            {label}
          </button>
        ))}
      </div>
    </>
  );
}
