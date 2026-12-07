import { useSessionState } from "../../shared/sessionState";
import { RequirementLinks } from "./RequirementLinks";
import type { Detail, Project } from "../../api/types";
import { labels } from "../../api/types";
import type {
  MatrixConfiguration,
  ScoreReview,
  MandatoryReview,
} from "../../api/matrixTypes";
import { NumericField } from "../matrix/MatrixConfigEditor";
import { SupplierNotes } from "./SupplierNotes";
import { missingBestHint, scoreLabel } from "../matrix/matrixLogic";

export function DecisionReviews({
  project,
  config,
  onChange,
  onProjectUpdate,
  onStart,
  onDetail,
}: {
  project: Project;
  config: MatrixConfiguration;
  onChange: (next: MatrixConfiguration) => void;
  onProjectUpdate: (project: Project) => void;
  onStart: () => void;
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
              s.supplier_id === score.supplier_id &&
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
        <h2>Punkte je Kriterium</h2>
        <p className="field-hint">Die beste Lösung erhält 10 Punkte, bei Gleichstand auch mehrere Lieferanten.</p>
        <div className="decision-table-scroll">
          <table className="decision-table criteria-table">
            <thead><tr>
              <th scope="col">Kriterium</th>
              {project.suppliers.map(s => <th scope="col" key={s.id}>{s.name}</th>)}
            </tr></thead>
            <tbody>{config.criteria.filter(c => c.active).map(c => {
              const scores = config.scores.filter(s => s.criterion_id === c.id);
              const requirements = project.requirements.filter(r => c.requirement_ids.includes(r.id));
              return <tr key={c.id}>
                <th scope="row">
                  {c.position} · {c.title}
                  {!scores.some(s => s.points === 10) && <small className="criterion-warning">{missingBestHint}</small>}
                  <details className="decision-details">
                    <summary>Bewertungsregel</summary>
                    {c.explanation && <p>{c.explanation}</p>}
                    <p>{c.rubric || "Regel fehlt."}</p>
                  </details>
                </th>
                {project.suppliers.map(s => {
                  const score: ScoreReview = scores.find(v => v.supplier_id === s.id) ?? {
                    supplier_id: s.id, criterion_id: c.id, points: null, rationale: "", confirmed: false,
                  };
                  const results = project.results.filter(r => r.supplier_id === s.id && c.requirement_ids.includes(r.requirement_id));
                  return <td key={s.id}>
                    <NumericField label="Punkte (0–10)" value={score.points} max={10} step={1}
                      onChange={points => setScore({ ...score, points, manual: points != null, confirmed: false })} />
                    <small>{score.points == null ? "Punkte offen" : scoreLabel(score.confirmed, score.manual)}</small>
                    <details className="decision-details">
                      <summary>Begründung</summary>
                      <label className="compact-field">
                        <span>Begründung, Bewertungsanker und Quellen</span>
                        <textarea rows={3} value={score.rationale} onChange={e =>
                          setScore({ ...score, rationale: e.target.value, manual: score.points != null, confirmed: false })} />
                      </label>
                      <label className="check-field">
                        <input type="checkbox" checked={score.confirmed}
                          disabled={score.points == null || !score.rationale.trim()}
                          onChange={e => setScore({ ...score, confirmed: e.target.checked })} />
                        Manuell geprüft (optional)
                      </label>
                      <div className="status-counts">
                        {Object.entries(labels).map(([status, label]) => {
                          const count = results.filter(r => r.status === status).length;
                          return count ? <span key={status}>{count} {label}</span> : null;
                        })}
                        <span>{Math.max(0, requirements.length - results.length)} ausstehend</span>
                      </div>
                      {!requirements.length && <p className="field-hint">Keine Referenz zugeordnet. Nenne interne Quellen in der Begründung.</p>}
                      {c.must && !!requirements.length && <p className="field-hint">Grundlage der Muss-Prüfung sind die zugeordneten Einzelurteile.</p>}
                    </details>
                    {!!score.warnings?.length && <ul className="decision-warnings" aria-label="Hinweise zur Punktebewertung">
                      {score.warnings.map((warning, index) => <li key={index}>{warning}</li>)}
                    </ul>}
                    {!!requirements.length && <RequirementLinks requirements={requirements} supplier={s}
                      results={results} showTitles onDetail={onDetail} />}
                  </td>;
                })}
              </tr>;
            })}</tbody>
          </table>
        </div>
      </section>
      <section className="decision-panel">
        <h2>Lieferanteninformationen &amp; Muss-Prüfung</h2>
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
        <SupplierNotes key={supplier.id} project={project} supplier={supplier} onProjectUpdate={onProjectUpdate} onStart={onStart} />
        <h3>Muss-Prüfung für {supplier.name}</h3>
        <p className="field-hint">
          Die KI markiert Muss-Verstöße in der Rangfolge. Ein manuell bestätigter Verstoß schließt den Lieferanten aus.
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
                  <option value="not_evidenced">Nicht belegt</option>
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
                Muss-Prüfung manuell bestätigt
              </label>
            </div>
          );
        })}
        {!must.length && <p>Keine übergreifenden Muss-Kriterien ausgewählt.</p>}
      </section>
      <section className="decision-panel">
        <h2>Technischer Malus</h2>
        <p className="field-hint">
          Der Malus zeigt den technischen Abstand auf gemeinsam bewerteten Kriterien.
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
