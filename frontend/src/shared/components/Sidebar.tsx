import {
  ArrowUpRight,
  ChevronDown,
  Files,
  GitCompareArrows,
  PlugZap,
  Workflow,
  Scale,
  MessageSquare,
} from "lucide-react";
import type { ComparisonController } from "../hooks/useComparison";
import { AppVersion, DesktopControls } from "./DesktopControls";
import { TokenUsage } from "./TokenUsage";

export function Sidebar({ state }: { state: ComparisonController }) {
  const { project, history, view, setView, connection, loadProject, busy } = state;
  return (
    <aside className="sidebar">
      <div className="sidebar-content">
        <a className="brand" href="/" aria-label="MAE Agent Startseite">
          MAE
        </a>
        <div className="workspace-switch">
          <div>
            <label htmlFor="project-switch">Vergleich auswählen</label>
            <select
              id="project-switch"
              value={project?.id ?? ""}
              disabled={!!busy}
              onChange={(e) => void loadProject(e.target.value)}
            >
              {history.map((h) => (
                <option key={h.id} value={h.id}>
                  {h.name} ·{" "}
                  {new Date(h.created_at).toLocaleTimeString("de", {
                    hour: "2-digit",
                    minute: "2-digit",
                  })}
                </option>
              ))}
            </select>
          </div>
          <ChevronDown size={14} />
        </div>
        <nav>
          {(
            [
              ["matrix", GitCompareArrows, "Angebotsvergleich"],
              ["decision", Scale, "Entscheidungsmatrix"],
              ["documents", Files, "Dokumente"],
              ["workflow", Workflow, "Analyseablauf"],
              ["chat", MessageSquare, "Analyse-Chat"],
            ] as const
          ).map(([id, Icon, label]) => (
            <button
              key={id}
              className={"nav-item " + (view === id ? "active" : "")}
              onClick={() => setView(id)}
              aria-current={view === id ? "page" : undefined}
            >
              <Icon size={19} />
              {label}
              {id === "documents" && (
                <span className="nav-count">
                  {project?.documents.length ?? 0}
                </span>
              )}
            </button>
          ))}
        </nav>
      </div>
      <div className="sidebar-bottom">
        <DesktopControls />
        {project && <TokenUsage key={project.id} projectId={project.id} />}
        <button
          className={"nav-item " + (view === "connection" ? "active" : "")}
          onClick={() => setView("connection")}
          aria-current={view === "connection" ? "page" : undefined}
        >
          <PlugZap size={19} />
          {connection.connected ? "Copilot verbunden" : "Copilot verbinden"}
          <ArrowUpRight size={15} className="nav-trailing" />
        </button>
        <AppVersion />
      </div>
    </aside>
  );
}
