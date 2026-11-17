import {
  ArrowUpRight,
  ChevronDown,
  Files,
  GitCompareArrows,
  PlugZap,
  ShieldCheck,
  Workflow,
  Scale,
  MessageSquare,
} from "lucide-react";
import type { ComparisonController } from "../hooks/useComparison";
import { DesktopControls } from "./DesktopControls";

export function Sidebar({ state }: { state: ComparisonController }) {
  const { project, history, view, setView, connection, loadProject, busy } = state;
  const complete = project?.results.length ?? 0;
  const total =
    (project?.requirements.length ?? 0) * (project?.suppliers.length ?? 0);
  const filled = total && complete ? (complete / total) * 20 : 13;
  return (
    <aside className="sidebar">
      <div className="sidebar-content">
        <a className="brand" href="/" aria-label="MAE Agent Startseite">
          <span className="brand-mark">M</span>
          <span>
            MAE<span className="brand-suffix"> / agent</span>
          </span>
        </a>
        <div className="workspace-switch">
          <span className="workspace-avatar">M</span>
          <div>
            <span>Mein Arbeitsbereich</span>
            <select
              aria-label="Vergleich auswählen"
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
        <div className="nav-label">ARBEITSBEREICH</div>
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
        <div className="sidebar-note">
          <span className="small-eyebrow">SYSTEMATISCH ENTSCHEIDEN</span>
          <p>
            Jede Anforderung.
            <br />
            Jedes Angebot.
            <br />
            <strong>Ein klarer Vergleich.</strong>
          </p>
          <div className="mini-grid" aria-hidden="true">
            {Array.from({ length: 20 }, (_, i) => (
              <span key={i} className={i < filled ? "filled" : ""} />
            ))}
          </div>
        </div>
      </div>
      <div className="sidebar-bottom">
        <DesktopControls />
        <button
          className={"nav-item " + (view === "connection" ? "active" : "")}
          onClick={() => setView("connection")}
          aria-current={view === "connection" ? "page" : undefined}
        >
          <PlugZap size={19} />
          {connection.connected ? "Copilot verbunden" : "Copilot verbinden"}
          <ArrowUpRight size={15} />
        </button>
        <div className="local-note">
          <ShieldCheck size={15} />
          Läuft auf diesem Computer
        </div>
      </div>
    </aside>
  );
}
