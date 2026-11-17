import type { Result, Status } from "./types";

export class ApiError extends Error {
  constructor(message: string, public status: number) { super(message); }
}

/** Body of PUT /api/projects/{id}/results/review. */
export type ReviewRequest = {
  requirement_id: string;
  supplier_id: string;
  status: Status;
  rationale: string;
  evidence: Result["evidence"];
  clarification: string;
  reviewer: string;
  /** `${created_at}|${reviewed_at ?? ""}` of the shown result, "" without a result. */
  expected_result_stamp: string;
  /** Requirement text the review draft was started against. */
  expected_requirement_text: string;
};

type ValidationIssue = {
  loc?: unknown[];
  msg?: string;
  type?: string;
  ctx?: Record<string, unknown>;
};

const fieldNames: Record<string, string> = {
  scores: "Punktbewertungen",
  points: "Punkte",
  rationale: "Begründung",
  max_malus: "Maximaler Malus",
  manual_requirements: "Eigene Anforderungen",
  mandatory_reviews: "Muss-Prüfungen",
  criteria: "Kriterien",
  scenarios: "Gewichtungsszenarien",
  main: "Hauptgewichte",
  sub: "Untergewichte",
  title: "Bezeichnung",
  text: "Text",
  evidence: "Belege",
  quote: "Zitat",
  reviewer: "Prüfende Person",
  question: "Frage",
};

function fieldLabel(loc: unknown[] = []): string {
  const parts = loc
    .filter((part, index) => !(index === 0 && ["body", "query", "path"].includes(String(part))))
    .map((part) => typeof part === "number" ? `Nr. ${part + 1}` : fieldNames[String(part)] ?? String(part));
  return parts.length ? parts.join(" › ") : "Anfrage";
}

function issueReason(issue: ValidationIssue): string {
  const ctx = issue.ctx ?? {};
  switch (issue.type) {
    case "missing": return "fehlt";
    case "less_than_equal": return `darf höchstens ${ctx.le} sein`;
    case "less_than": return `muss kleiner als ${ctx.lt} sein`;
    case "greater_than_equal": return `muss mindestens ${ctx.ge} sein`;
    case "greater_than": return `muss größer als ${ctx.gt} sein`;
    case "string_too_short": return "darf nicht leer sein";
    case "string_too_long": return `darf höchstens ${ctx.max_length} Zeichen haben`;
    case "too_long": return `darf höchstens ${ctx.max_length} Einträge haben`;
    case "string_pattern_mismatch": return "hat ein ungültiges Format";
    case "float_parsing":
    case "float_type": return "muss eine Zahl sein";
    case "int_parsing":
    case "int_type": return "muss eine ganze Zahl sein";
    case "finite_number": return "muss eine endliche Zahl sein";
    case "extra_forbidden": return "ist hier nicht vorgesehen";
    case "literal_error":
    case "enum": return "hat einen ungültigen Wert";
    default: return issue.msg ?? "ist ungültig";
  }
}

/** FastAPI returns a string for readable errors and a list for request validation (422). */
export function errorMessage(detail: unknown): string | null {
  if (typeof detail === "string") return detail;
  if (!Array.isArray(detail) || !detail.length) return null;
  const issues = detail.slice(0, 3).map((item) => {
    const issue = (item && typeof item === "object" ? item : {}) as ValidationIssue;
    return `${fieldLabel(Array.isArray(issue.loc) ? issue.loc : [])}: ${issueReason(issue)}`;
  });
  const more = detail.length > 3 ? ` (und ${detail.length - 3} weitere Angaben)` : "";
  return `Bitte die Angaben prüfen. ${issues.join("; ")}${more}.`;
}

export async function api<T>(
  url: string,
  options: RequestInit = {},
): Promise<T> {
  const response = await fetch(url, {
    ...options,
    headers:
      options.body instanceof FormData
        ? options.headers
        : { "Content-Type": "application/json", ...options.headers },
  });
  if (!response.ok) {
    let message = "Die Anfrage konnte nicht ausgeführt werden.";
    try {
      const body = await response.json();
      message = errorMessage(body.detail)
        ?? "Bitte alle erforderlichen Angaben und Dateien prüfen.";
    } catch {
      /* readable fallback */
    }
    throw new ApiError(message, response.status);
  }
  return response.json();
}
