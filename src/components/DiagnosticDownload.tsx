import { Download } from "lucide-react";

export function DiagnosticDownload({ projectId }: { projectId: string }) {
  return (
    <a
      className="text-button"
      href={`/api/projects/${encodeURIComponent(projectId)}/diagnostics`}
      download="MAE-Diagnose.json"
    >
      <Download size={15} />
      Diagnosebericht herunterladen
    </a>
  );
}
