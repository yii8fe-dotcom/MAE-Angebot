import { useEffect, useState } from "react";
import { persistenceFailed } from "../sessionState";

export function PersistenceNotice() {
  const [failed, setFailed] = useState(persistenceFailed);
  useEffect(() => {
    const update = () => setFailed(persistenceFailed());
    window.addEventListener("mae-persistence-status", update);
    return () => window.removeEventListener("mae-persistence-status", update);
  }, []);
  return failed ? <div className="error-banner" role="alert">
    Der Browser kann Eingaben gerade nicht für das Neuladen sichern. Bitte Änderungen
    übernehmen und ausgewählte Dateien hochladen, bevor du die Seite neu lädst.
  </div> : null;
}
