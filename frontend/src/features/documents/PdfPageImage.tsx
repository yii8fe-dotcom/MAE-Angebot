import { useState } from "react";
import { LoaderCircle, TriangleAlert } from "lucide-react";

export function PdfPageImage({ src, label }: { src: string; label: string }) {
  const [state, setState] = useState<"loading" | "ready" | "error">("loading");
  return (
    <div className="pdf-image-container">
      {state === "loading" && (
        <div className="pdf-image-message">
          <LoaderCircle size={20} className="spin" />
          Originalseite wird gerendert …
        </div>
      )}
      {state === "error" && (
        <div className="import-warning" role="alert">
          <TriangleAlert size={17} />
          Die Originalseite konnte nicht gerendert werden. Die PDF ist über
          „Original-PDF“ verfügbar.
        </div>
      )}
      <a
        href={src}
        target="_blank"
        rel="noreferrer"
        title="Originalseite in voller Auflösung öffnen"
        hidden={state !== "ready"}
      >
        <img
          className="pdf-page-image"
          src={src}
          alt={label}
          onLoad={() => setState("ready")}
          onError={() => setState("error")}
        />
      </a>
    </div>
  );
}
