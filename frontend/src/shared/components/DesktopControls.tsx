import { useEffect, useState } from "react";
import { FolderOpen, Power, Settings } from "lucide-react";
import { api } from "../../api/api";

export function useDesktop() {
  const [desktop, setDesktop] = useState(false);
  useEffect(() => {
    let active = true;
    void api<{ desktop: boolean }>("/api/desktop/status")
      .then(value => { if (active) setDesktop(value.desktop); })
      .catch(() => {});
    return () => { active = false; };
  }, []);
  return desktop;
}

/** The release this program was built from, e.g. "v0.1.9"; null in a source checkout. */
export function AppVersion() {
  const [release, setRelease] = useState<string | null | undefined>(undefined);
  useEffect(() => {
    let active = true;
    void api<{ release?: string | null }>("/api/desktop/status")
      .then(value => { if (active) setRelease(value.release ?? null); })
      .catch(() => {});
    return () => { active = false; };
  }, []);
  if (release === undefined) return null;
  return <p className="app-version">{release ? `MAE ${release}` : "MAE · Entwicklungsstand"}</p>;
}

export function DesktopControls({ setupOnly = false }: { setupOnly?: boolean }) {
  const desktop = useDesktop();
  const [notice, setNotice] = useState("");
  const [stopping, setStopping] = useState(false);
  if (!desktop) return null;
  async function action(command: "settings" | "open-data" | "stop") {
    try {
      if (command === "stop") {
        setStopping(true);
        setNotice("Bei laufenden Aufgaben das Beenden im MAE-Fenster bestätigen.");
        let result;
        do {
          result = await api<{ close_window: boolean; pending: boolean }>("/api/desktop/action/stop", { method: "POST" });
        } while (result.pending);
        if (result.close_window) {
          setNotice("MAE beendet. Du kannst das Fenster schließen.");
          window.close();
        } else setNotice("Beenden abgebrochen.");
        return;
      }
      await api(`/api/desktop/action/${command}`, { method: "POST" });
      setNotice(command === "settings" ? "Einrichtung im MAE-Fenster geöffnet."
        : "");
    } catch (error) {
      setNotice(error instanceof Error ? error.message : "Bitte das MAE-Agent-Fenster öffnen.");
    } finally {
      setStopping(false);
    }
  }
  return <div className="desktop-controls">
    <button className={setupOnly ? "button secondary" : "nav-item"} onClick={() => void action("settings")}>
      <Settings size={17} />{setupOnly ? "Zugang und Einstellungen öffnen" : "Einstellungen"}
    </button>
    {!setupOnly && <div className="desktop-actions">
      <button className="text-button" onClick={() => void action("open-data")}><FolderOpen size={14} />Datenordner</button>
      <button className="text-button" disabled={stopping} onClick={() => void action("stop")}><Power size={14} />Beenden</button>
    </div>}
    {notice && <p className="desktop-notice" role="status">{notice}</p>}
  </div>;
}
