import { useEffect, useRef } from "react";
import type { Project } from "../../api/types";

export function useWebMcp(project: Project | null) {
  const current = useRef(project);
  current.current = project;
  useEffect(() => {
    const context = (
      document as Document & {
        modelContext?: {
          registerTool: (
            tool: unknown,
            options: { signal: AbortSignal },
          ) => void | Promise<void>;
        };
      }
    ).modelContext;
    if (!context?.registerTool) return;
    const lifecycle = new AbortController();
    Promise.resolve(
      context.registerTool(
        {
          name: "mae_read_comparison",
          title: "Vergleichsstand lesen",
          description:
            "Liest den angezeigten Vergleich und seine Bewertungszahlen. Startet keine Analyse und überträgt keine Dokumente.",
          inputSchema: {
            type: "object",
            properties: {},
            additionalProperties: false,
          },
          annotations: { readOnlyHint: true, untrustedContentHint: true },
          execute(input: unknown) {
            if (
              !input ||
              typeof input !== "object" ||
              Object.keys(input).length
            )
              throw new Error("Ein leeres Objekt wird erwartet.");
            const p = current.current;
            return p
              ? {
                  name: p.name,
                  demo: p.is_demo,
                  status: p.run.status,
                  completed: p.results.length,
                  total: p.requirements.length * p.suppliers.length,
                }
              : { status: "loading" };
          },
        },
        { signal: lifecycle.signal },
      ),
    ).catch(() => {});
    return () => lifecycle.abort();
  }, []);
}
