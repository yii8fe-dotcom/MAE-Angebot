import { useSessionState } from "../sessionState";
import { ArrowUpRight } from "lucide-react";
import type { Detail, Project } from "../types";
import { labels } from "../types";
import type {
  MatrixConfiguration,
  ScoreReview,
  MandatoryReview,
} from "../matrixTypes";
import { NumericField } from "./MatrixConfigEditor";

export function DecisionReviews({
  project,
  config,
  onChange,
  onDetail,
}: {
  project: Project;
  config: MatrixConfiguration;
  onChange: (next: MatrixConfiguration) => void;
  onDetail: (detail: Detail) => void;
}) {
  const [supplierId, setSupplierId] = useSessionState(`reviews:${project.id}:supplier`, project.suppliers[0]?.id ?? "");
  const supplier =
    project.suppliers.find((s) => s.id === supplierId) ?? project.suppliers[0];
  if (!supplier)
    return (
      <p>Für Bewertungen wird mindestens ein Lieferantenangebot benötigt.</p>
    );
  const setScore = (score: ScoreReview) =>
    onChange({
      ...config,
      scores: [
        ...config.scores.filter(
          (s) =>
            !(
              s.supplier_id === supplier.id &&
              s.criterion_id === score.criterion_id
            ),
        ),
        score,
      ],
    });
  const setMandatory = (review: MandatoryReview) =>
    onChange({
      ...config,
      mandatory_reviews: [
        ...config.mandatory_reviews.filter(
          (m) =>
            !(
              m.supplier_id === supplier.id &&
              m.mandatory_id === review.mandatory_id
            ),
        ),
        review,
      ],
    });
  const must = [
    ...config.mandatory.filter((m) => m.active),
    ...config.criteria.filter(
      (c) =>
        c.active &&
        c.must &&
        !c.requirement_ids.length &&
        !config.mandatory.some((m) => m.id === c.id),
    ),
  ];
  return (
    <div className="decision-stack">
      <section className="decision-panel">
        <div className="section-heading">
          <div>
            <h2>Fachliche Bewertung</h2>
            <p>
              Mit festgelegter Bewertungsregel kann die Analyse begründete
              Punktevorschläge liefern. Sie fließen bereits vor der fachlichen
              Bestätigung in den vorläufigen Vergleich ein. Klärpunkte werden
              gekennzeichnet; Erfüllungsstatus werden nicht in Punkte umgerechnet.
            </p>
          </div>
        </div>
        <label className="compact-field">
          <span>Lieferant</span>
          <select
            value={supplier.id}
            onChange={(e) => setSupplierId(e.target.value)}
          >
            {project.suppliers.map((s) => (
              <option key={s.id} value={s.id}>
                {s.name}
              </option>
            ))}
          </select>
        </label>
        {config.criteria
          .filter((c) => c.active)
          .map((c) => {
            const score = config.scores.find(
              (s) => s.supplier_id === supplier.id && s.criterion_id === c.id,
            ) ?? {
              supplier_id: supplier.id,
              criterion_id: c.id,
              points: null,
              rationale: "",
              confirmed: false,
            };
            const requirements = project.requirements.filter((r) =>
              c.requirement_ids.includes(r.id),
            );
            const results = project.results.filter(
              (r) =>
                r.supplier_id === supplier.id &&
                c.requirement_ids.includes(r.requirement_id),
            );
            return (
              <details key={c.id} className="criterion-editor">
                <summary>
                  <span>
                    {c.position} · {c.title}
                  </span>
                  <span>
                    {score.points == null
                      ? "Punkte offen"
                      : `${score.points} / 10`}{" "}
                    · {score.confirmed ? "Bestätigt" : "Zu prüfen"}
                  </span>
                </summary>
                <p>{c.explanation || "Erklärung noch nicht festgelegt."}</p>
                <p className="field-hint">
                  <strong>Bewertungsregel:</strong>{" "}
                  {c.rubric ||
                    "Noch offen. Vor einer Punktefreigabe festlegen."}
                </p>
                {!!score.warnings?.length && (
                  <ul className="decision-warnings" aria-label="Hinweise zur Punktebewertung">
                    {score.warnings.map((warning, index) => <li key={index}>{warning}</li>)}
                  </ul>
                )}
                <div className="status-counts">
                  {Object.entries(labels).map(([status, label]) => {
                    const n = results.filter((r) => r.status === status).length;
                    return n ? (
                      <span key={status}>
                        {n} {label}
                      </span>
                    ) : null;
                  })}
                  <span>
                    {Math.max(0, requirements.length - results.length)}{" "}
                    ausstehend
                  </span>
                </div>
                {requirements.length ? (
                  <div className="source-links">
                    {requirements.map((r) => (
                      <button
                        className="text-button"
                        key={r.id}
                        onClick={() => onDetail({ requirement: r, supplier })}
                      >
                        {r.id} · {r.title} ·{" "}
                        {results.some(
                          (result) =>
                            result.requirement_id === r.id &&
                            result.reviewed_at,
                        )
                          ? "fachlich geprüft"
                          : "fachliche Prüfung offen"}
                        <ArrowUpRight size={13} />
                      </button>
                    ))}
                  </div>
                ) : (
                  <p className="field-hint">
                    Noch keine belegte Referenzanforderung zugeordnet.
                    Zusätzliche interne Quellen müssen in der Begründung benannt
                    werden.
                  </p>
                )}
                {c.must && requirements.length > 0 && (
                  <p className="field-hint">
                    Die Muss-Freigabe folgt aus fachlich bestätigten
                    Einzelurteilen. Öffne die zugeordneten Anforderungen und
                    prüfe Status und Belege.
                  </p>
                )}
                <NumericField
                  label="Punkte (0–10)"
                  value={score.points}
                  max={10}
                  onChange={(points) =>
                    setScore({ ...score, points, confirmed: false })
                  }
                />
                <label className="compact-field">
                  <span>
                    Begründung, Bewertungsanker und zusätzliche Quellen
                  </span>
                  <textarea
                    rows={3}
                    value={score.rationale}
                    onChange={(e) =>
                      setScore({
                        ...score,
                        rationale: e.target.value,
                        confirmed: false,
                      })
                    }
                  />
                </label>
                <label className="check-field">
                  <input
                    type="checkbox"
                    checked={score.confirmed}
                    disabled={score.points == null || !score.rationale.trim()}
                    onChange={(e) =>
                      setScore({ ...score, confirmed: e.target.checked })
                    }
                  />
                  Punkte und Herleitung fachlich geprüft
                </label>
              </details>
            );
          })}
      </section>
      <section className="decision-panel">
        <h2>Muss-Prüfung für {supplier.name}</h2>
        <p className="field-hint">
          Ein ungeklärtes Muss-Kriterium bleibt offen. Ein bestätigter Verstoß
          verhindert die Zulassung. Vorläufige Punkte bleiben sichtbar;
          ungeklärte Muss-Kriterien stoppen den Vergleich nicht.
        </p>
        {must.map((m) => {
          const review = config.mandatory_reviews.find(
            (r) => r.supplier_id === supplier.id && r.mandatory_id === m.id,
          ) ?? {
            supplier_id: supplier.id,
            mandatory_id: m.id,
            status: "unclear" as const,
            rationale: "",
            confirmed: false,
          };
          return (
            <div className="mandatory-review" key={m.id}>
              <h3>{m.title}</h3>
              <label className="compact-field">
                <span>Prüfergebnis</span>
                <select
                  value={review.status}
                  onChange={(e) =>
                    setMandatory({
                      ...review,
                      status: e.target.value as MandatoryReview["status"],
                      confirmed: false,
                    })
                  }
                >
                  <option value="unclear">Ungeklärt</option>
                  <option value="fulfilled">Erfüllt</option>
                  <option value="not_fulfilled">Nicht erfüllt</option>
                </select>
              </label>
              <label className="compact-field">
                <span>Begründung und Quelle</span>
                <textarea
                  rows={2}
                  value={review.rationale}
                  onChange={(e) =>
                    setMandatory({
                      ...review,
                      rationale: e.target.value,
                      confirmed: false,
                    })
                  }
                />
              </label>
              <label className="check-field">
                <input
                  type="checkbox"
                  checked={review.confirmed}
                  disabled={!review.rationale.trim()}
                  onChange={(e) =>
                    setMandatory({ ...review, confirmed: e.target.checked })
                  }
                />
                Muss-Prüfung fachlich bestätigt
              </label>
            </div>
          );
        })}
        {!must.length && <p>Keine übergreifenden Muss-Kriterien ausgewählt.</p>}
      </section>
      <section className="decision-panel">
        <h2>Technischer Malus</h2>
        <p className="field-hint">
          Der Malus aus der Bewertungsmatrix beschreibt den technischen Abstand
          zwischen den berücksichtigten Lieferanten. Er wird auf einer gemeinsamen
          bewerteten Kriterienbasis berechnet und bleibt bei offenen Prüfungen
          vorläufig.
        </p>
        <NumericField
          label="Maximaler Malus für den Vergleich (%)"
          value={config.max_malus}
          percent
          max={100}
          onChange={(v) => {
            if (v !== null) onChange({ ...config, max_malus: v });
          }}
        />
      </section>
    </div>
  );
}
