import { useEffect, useMemo, useRef, useState } from "react";
import { removeSession, useSessionState } from "../../shared/sessionState";
import {
  Check,
  Download,
  LoaderCircle,
  Save,
  Sparkles,
  TriangleAlert,
} from "lucide-react";
import { api } from "../../api/api";
import type { Detail, Project, Status } from "../../api/types";
import { labels } from "../../api/types";
import type {
  DecisionSummary,
  MatrixConfiguration,
  ProfilePreview,
  WeightScenario,
} from "../../api/matrixTypes";
import { WeightAdvicePanel } from "../matrix/WeightAdvicePanel";
import { MatrixConfigEditor } from "../matrix/MatrixConfigEditor";
import { DecisionReviews } from "./DecisionReviews";
import { OutdatedScores } from "../matrix/OutdatedScores";
import { StatusBadge } from "../../shared/components/StatusBadge";
import { RequirementLinks } from "./RequirementLinks";
import { DecisionHistory } from "./DecisionHistory";
import {
  configurationProblems,
  matrixStamp,
  missingBestHint,
  scoreExplanation,
  scoreLabel,
  normalizeDirectScenario,
  withValidMandatoryReviews,
} from "../matrix/matrixLogic";
import { ManualRequirementsEditor } from "../matrix/ManualRequirementsEditor";
import { StandardPromotion } from "../matrix/StandardPromotion";
import { standardEntries } from "../matrix/standardMatrix";

const number = (n: number | null | undefined, digits = 2) =>
  n == null
    ? "Offen"
    : n.toLocaleString("de", { maximumFractionDigits: digits });
const eligibilityBadges: Record<string, { label: string; style: Status }> = {
  eligible: { label: "Zugelassen", style: "fulfilled" },
  flagged: { label: "Zugelassen · Muss-Hinweis", style: "partial" },
  excluded: { label: "Ausgeschlossen", style: "not_fulfilled" },
  unclear: { label: "Ungeklärt", style: "not_evidenced" },
};
function cleanScenario(s: WeightScenario): WeightScenario {
  return {
    ...s,
    main: Object.fromEntries(
      Object.entries(s.main).filter(([, v]) => v != null),
    ),
    sub: Object.fromEntries(Object.entries(s.sub).filter(([, v]) => v != null)),
  };
}
function previewLabel(value: unknown): string {
  if (typeof value === "string") return value;
  if (value && typeof value === "object") {
    const v = value as Record<string, unknown>;
    if (v.before && v.after)
      return `${previewLabel(v.before)} → ${previewLabel(v.after)}`;
    return String(v.title ?? v.id ?? v.criterion_id ?? "Geändertes Kriterium");
  }
  return String(value);
}
type StoredDraft = Omit<MatrixConfiguration, "template">;
export function DecisionView({
  project,
  onUpdate,
  onDetail,
  onStart,
}: {
  project: Project;
  onUpdate: (project: Project) => void;
  onDetail: (detail: Detail) => void;
  onStart: () => void;
}) {
  // Only an edited draft is kept for F5, without the large immutable template.
  // The baseline is a small stamp of the saved matrix the draft started from.
  const draftKey = `decision:${project.id}:draft`;
  const dirtyKey = `decision:${project.id}:dirty`;
  const baselineKey = `decision:${project.id}:baseline`;
  const [storedDraft, setStoredDraft] = useSessionState<StoredDraft | null>(draftKey, null);
  const [dirtyFlag, setDirty] = useSessionState(dirtyKey, false);
  const [baseline, setBaseline] = useSessionState(baselineKey, "");
  const [summary, setSummary] = useState<DecisionSummary | null>(null);
  const [tab, setTab] = useSessionState<
    "decision" | "configuration" | "review" | "history"
  >(`decision:${project.id}:tab`,
    project.matrix?.standard_snapshot && project.run.status === "idle"
      ? "configuration"
      : "decision",
  );
  const [profileId, setProfileId] = useSessionState(`decision:${project.id}:profile`, project.matrix?.profile_id ?? "");
  const [preview, setPreview] = useState<ProfilePreview | null>(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [adviceWanted, setAdviceWanted] = useState(false);
  const matrix = project.matrix;
  const requirementsById = useMemo(
    () => new Map(project.requirements.map(r => [r.id, r])), [project.requirements],
  );
  const usableDraft = storedDraft && typeof storedDraft === "object"
    && Array.isArray(storedDraft.criteria) && Array.isArray(storedDraft.scenarios)
    ? storedDraft : null;
  const dirty = dirtyFlag && usableDraft !== null;
  const draft: MatrixConfiguration | null = matrix
    ? dirty && usableDraft
      ? { ...usableDraft, template: matrix.template }
      : matrix
    : null;
  const stamp = useMemo(() => matrixStamp(matrix), [matrix]);
  const staleDraft = dirty && baseline !== stamp;
  const rubricContext = useRef("");
  rubricContext.current = `${project.id}|${stamp}|${project.run.status}`;
  // Latest values for handlers that finish after an await.
  const live = useRef({ dirty, draft, stamp, baseline });
  live.current = { dirty, draft, stamp, baseline };
  const base = `/api/projects/${project.id}`;
  const outdatedStamp = JSON.stringify(project.analysis?.scores_outdated ?? []);
  const outdated = project.analysis?.scores_outdated ?? summary?.scores_outdated;
  const warnings = summary?.warnings.filter(w => !outdated?.length || !w.startsWith("Punkte veraltet:"));
  const resultsVersion = project.results
    .map(
      (r) =>
        `${r.requirement_id}:${r.supplier_id}:${r.status}:${r.created_at}:${r.reviewed_at ?? ""}`,
    )
    .join("|");
  useEffect(() => {
    if (matrix && !dirty) setProfileId(matrix.profile_id);
  }, [matrix?.profile_id]);
  useEffect(() => {
    // Saved, discarded or older full-size drafts no longer occupy session storage.
    if (!dirtyFlag && (storedDraft !== null || baseline !== "")) {
      removeSession(draftKey);
      removeSession(baselineKey);
    } else if (dirtyFlag && usableDraft === null) {
      removeSession(dirtyKey);
    }
  }, [dirtyFlag, storedDraft, baseline, draftKey, baselineKey]);
  useEffect(() => {
    if (!matrix) return;
    const controller = new AbortController();
    api<DecisionSummary>(`${base}/decision`, { signal: controller.signal })
      .then(setSummary)
      .catch((e) => {
        if (!controller.signal.aborted) setError(e.message);
      });
    return () => controller.abort();
  }, [base, matrix?.revision, resultsVersion, project.run.status, outdatedStamp]);
  function edit(next: MatrixConfiguration) {
    const { template: _template, ...rest } = next;
    const started = !live.current.dirty;
    setDirty(true);
    if (started) setBaseline(live.current.stamp);
    setStoredDraft(rest);
    setNotice("");
    setPreview(null);
  }
  function discardDraft() {
    removeSession(draftKey);
    removeSession(baselineKey);
    removeSession(dirtyKey);
  }
  async function action(name: string, work: () => Promise<void>) {
    setBusy(name);
    setError("");
    setNotice("");
    try {
      await work();
    } catch (e) {
      setError(
        e instanceof Error
          ? e.message
          : "Die Änderung konnte nicht übernommen werden.",
      );
    } finally {
      setBusy("");
    }
  }
  async function save(next: MatrixConfiguration) {
    const problems = configurationProblems(next, matrix);
    if (problems.length) throw new Error(problems.join(" "));
    const saved = await api<Project>(`${base}/matrix`, {
      method: "PUT",
      body: JSON.stringify({
        ...withValidMandatoryReviews(next),
        scenarios: next.scenarios.map(cleanScenario),
      }),
    });
    onUpdate(saved);
    discardDraft();
    setPreview(null);
    setSummary(await api<DecisionSummary>(`${base}/decision`));
    setNotice("Gespeichert und neu berechnet.");
  }
  function applySupplierNotes(updated: Project) {
    const next = updated.matrix;
    // A notes-only save may advance the matrix history. Keep an existing points draft editable.
    if (matrix && next && live.current.dirty && live.current.baseline === stamp && live.current.stamp === stamp
      && matrixStamp({ ...next, revision: matrix.revision, history: matrix.history }) === stamp) {
      setStoredDraft(current => current && { ...current, revision: next.revision, history: next.history });
      setBaseline(matrixStamp(next));
    }
    onUpdate(updated);
  }
  if (!matrix || !draft)
    return (
      <div className="empty-state">
        <h3>Kein Maschinenprofil hinterlegt</h3>
        <p>
          Lege für die Punktebewertung einen neuen Vergleich mit Standardprofil an. Der Angebotsvergleich ist weiterhin verfügbar.
        </p>
      </div>
    );
  const scenario = draft.scenarios.find(
    (s) => s.id === draft.active_scenario_id,
  );
  return (
    <div className="decision-stack">
      <section className="decision-panel decision-overview">
        <div>
          <h2>
            {matrix.template.profiles.find((p) => p.id === matrix.profile_id)
              ?.name ?? matrix.profile_id}
          </h2>
          <p>
            {matrix.criteria.filter((c) => c.active).length} aktive Kriterien ·
            Version {matrix.revision} ·{" "}
            {
              matrix.scenarios.find((s) => s.id === matrix.active_scenario_id)
                ?.name
            }
          </p>
        </div>
        <div className="action-group">
          <a className="button secondary" href={`${base}/export`}>
            <Download size={15} />
            Matrix exportieren
          </a>
          <a className="text-button" href={`${base}/report`}>Belege und Prüfbericht</a>
          <a className="text-button" href={`${base}/json`}>
            Projektdaten (JSON)
          </a>
        </div>
      </section>
      <nav className="decision-tabs" aria-label="Entscheidungsbereiche">
        {(
          [
            ["decision", "Entscheidung"],
            ["configuration", "Kriterien & Gewichtung"],
            ["review", "Punkte & Muss-Prüfung"],
            ["history", "Versionen"],
          ] as const
        ).map(([id, title]) => (
          <button
            key={id}
            className={tab === id ? "active" : ""}
            onClick={() => {
              setAdviceWanted(false);
              setTab(id);
            }}
            aria-current={tab === id ? "page" : undefined}
          >
            {title}
          </button>
        ))}
      </nav>
      {error && (
        <div className="error-banner" role="alert">
          <TriangleAlert size={17} />
          {error}
        </div>
      )}
      {notice && (
        <div className="decision-notice" role="status">
          <Check size={17} />
          {notice}
        </div>
      )}
      {staleDraft && (
        <div className="error-banner" role="alert">
          <TriangleAlert size={17} />
          <div>
            Neuer Projektstand verfügbar. Dein Entwurf ist erhalten.
            <div className="action-group">
              <button
                className="text-button"
                onClick={() => {
                  const url = URL.createObjectURL(
                    new Blob([JSON.stringify(draft, null, 2)], {
                      type: "application/json",
                    }),
                  );
                  const link = document.createElement("a");
                  link.href = url;
                  link.download = "MAE-Konfigurationsentwurf.json";
                  link.click();
                  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
                }}
              >
                Entwurf herunterladen
              </button>
              <button
                className="button secondary"
                onClick={() => {
                  discardDraft();
                  setProfileId(matrix.profile_id);
                  setPreview(null);
                }}
              >
                Entwurf verwerfen und neuen Stand laden
              </button>
            </div>
          </div>
        </div>
      )}
      {dirty && (
        <div className="decision-savebar">
          <span>
            Ungespeicherte Änderungen. Die Rangfolge zeigt den gespeicherten Stand.
          </span>
          <button
            className="button primary"
            disabled={!!busy || staleDraft || project.run.status === "running"}
            onClick={() => void action("save", () => save(draft))}
          >
            {busy === "save" ? (
              <LoaderCircle className="spin" size={16} />
            ) : (
              <Save size={16} />
            )}
            Änderungen speichern
          </button>
          <button
            className="text-button"
            disabled={!!busy}
            onClick={() => {
              if (!window.confirm("Ungespeicherte Änderungen an Kriterien, Gewichten und Bewertungen verwerfen?")) return;
              discardDraft();
              setProfileId(matrix.profile_id);
              setPreview(null);
              setNotice("");
            }}
          >
            Entwurf verwerfen
          </button>
        </div>
      )}
      {project.run.status === "running" && (
        <p className="field-hint">
          Pausiere die Analyse, um Änderungen zu speichern.
        </p>
      )}
      {tab === "configuration" && (
        <>
          <section className="decision-panel">
            <h2>Maschinenprofil wechseln</h2>
            <p className="field-hint">
              Beim Profilwechsel werden betroffene Bewertungen erneut geprüft. Quellen und eigene Anforderungen bleiben erhalten. Zuordnungen zu entfernten Kriterien entfallen.
            </p>
            <div className="decision-fields">
              <label className="compact-field">
                <span>Maschinentyp</span>
                <select
                  value={profileId}
                  onChange={(e) => {
                    setProfileId(e.target.value);
                    setPreview(null);
                  }}
                >
                  {matrix.template.profiles.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.name}
                    </option>
                  ))}
                </select>
              </label>
              <button
                className="button secondary"
                disabled={
                  dirty ||
                  !!busy ||
                  profileId === matrix.profile_id ||
                  project.run.status === "running"
                }
                onClick={() =>
                  void action("profile", async () => {
                    setPreview(
                      await api<ProfilePreview>(
                        `${base}/matrix/profile-preview`,
                        {
                          method: "POST",
                          body: JSON.stringify({ profile_id: profileId }),
                        },
                      ),
                    );
                  })
                }
              >
                Auswirkungen ansehen
              </button>
            </div>
            {dirty && (
              <p className="field-hint">
                Speichere den Entwurf vor dem Profilwechsel.
              </p>
            )}
            {preview && (
              <div className="profile-preview">
                <div className="decision-fields">
                  {(
                    [
                      ["added", "Neu"],
                      ["removed", "Entfernt"],
                      ["changed", "Inhaltlich geändert"],
                    ] as const
                  ).map(([key, label]) => (
                    <div key={key}>
                      <strong>
                        {label}: {preview[key].length}
                      </strong>
                      <ul>
                        {preview[key].map((v, i) => (
                          <li key={i}>{previewLabel(v)}</li>
                        ))}
                      </ul>
                    </div>
                  ))}
                </div>
                <button
                  className="button primary"
                  disabled={!!busy}
                  onClick={() =>
                    void action("apply-profile", () =>
                      save(preview.configuration),
                    )
                  }
                >
                  Dieses Profil übernehmen
                </button>
              </div>
            )}
          </section>
          <StandardPromotion
            projectId={project.id}
            matrix={matrix}
            disabled={dirty || !!busy || project.run.status === "running"}
          />
          <section className="decision-panel">
            <h2>Bewertungsregeln</h2>
            <p className="field-hint">
              Ergänzt leere Regeln im Entwurf. Eigene Regeln bleiben erhalten. Speichern übernimmt die Ergänzung ohne Analysestart.
            </p>
            <button
              className="button secondary"
              disabled={
                !!busy ||
                staleDraft ||
                project.run.status === "running" ||
                !draft.criteria.some((c) => !c.rubric.trim())
              }
              onClick={() =>
                void action("rubrics", async () => {
                  const context = rubricContext.current;
                  const defaults = await api<{ rubric: string; version: string }>(
                    "/api/matrix/default-rubric",
                  );
                  if (rubricContext.current !== context) {
                    throw new Error(
                      "Der Projektstand hat sich geändert. Bitte den aktuellen Stand prüfen und die Standardregeln erneut ergänzen.",
                    );
                  }
                  // Apply to the draft as edited meanwhile, not to the one at click time.
                  const current = live.current.draft;
                  if (!current) return;
                  edit({
                    ...current,
                    criteria: current.criteria.map((c) =>
                      c.rubric.trim()
                        ? c
                        : {
                            ...c,
                            rubric: defaults.rubric,
                            rubric_default_version: defaults.version,
                          },
                    ),
                  });
                  setNotice(
                    "Standardregeln im Entwurf ergänzt.",
                  );
                })
              }
            >
              {busy === "rubrics" && <LoaderCircle className="spin" size={16} />}
              Standardregeln ergänzen
            </button>
          </section>
          <section className="decision-panel">
            <ManualRequirementsEditor
              value={draft.manual_requirements ?? []}
              criteria={draft.criteria}
              inheritedIds={standardEntries(draft).requirements.map(
                (r) => r.id,
              )}
              onChange={(value) =>
                edit({ ...draft, manual_requirements: value })
              }
            />
          </section>
          <MatrixConfigEditor
            config={draft}
            onChange={edit}
            busy={!!busy}
            advice={
              <WeightAdvicePanel
                key={project.id}
                project={project}
                config={draft}
                disabled={!!busy || staleDraft || project.run.status === "running"}
                onChange={edit}
                requestNow={adviceWanted}
                onRequested={() => setAdviceWanted(false)}
              />
            }
            onNormalize={() =>
              void action("weights", async () => {
                if (!scenario) return;
                const normalized =
                  scenario.mode === "direct"
                    ? normalizeDirectScenario(scenario, draft.criteria)
                    : await api<WeightScenario>(
                        `${base}/matrix/weights/preview`,
                        {
                          method: "POST",
                          body: JSON.stringify({
                            ...cleanScenario(scenario),
                            criteria: draft.criteria,
                          }),
                        },
                      );
                const current = live.current.draft ?? draft;
                edit({
                  ...current,
                  scenarios: current.scenarios.map((s) =>
                    s.id === normalized.id ? normalized : s,
                  ),
                });
                setNotice(
                  "Gewichte im Entwurf berechnet.",
                );
              })
            }
          />
        </>
      )}
      {tab === "review" && (
        <DecisionReviews
          project={project}
          config={draft}
          onChange={edit}
          onProjectUpdate={applySupplierNotes}
          onStart={onStart}
          onDetail={onDetail}
        />
      )}
      {tab === "history" && <DecisionHistory project={project} />}
      {tab === "decision" && (
        <>
          <section className="decision-panel">
            <h2>
              {summary?.complete && !outdated?.length
                ? "Rangfolge · Vollständig"
                : "Rangfolge · Vorläufig"}
            </h2>
            <OutdatedScores reasons={outdated} onStart={onStart} disabled={!!busy || project.run.status === "running"} />
            <details className="decision-details">
              <summary>Punkteberechnung</summary>
              <p>Je Kriterium 0–10 ganze Punkte, die beste Lösung erhält 10. Beitrag = Punkte × Kriteriumsgewicht × Gruppengewicht × 100. Insgesamt sind 1.000 Punkte möglich.</p>
            </details>
            {summary?.comparison_coverage != null && (
              <p className="field-hint">
                Gemeinsame Vergleichsbasis: {number(summary.comparison_coverage * 100)} %
                des Gesamtgewichts. Für Rang und Malus zählen Kriterien mit Punkten für alle zugelassenen Lieferanten.
              </p>
            )}
            {warnings?.length ? (
              <ul className="decision-warnings">
                {warnings.map((w, i) => (
                  <li key={i}>{w}</li>
                ))}
              </ul>
            ) : null}
            {!summary ? (
              <p>
                <LoaderCircle size={15} className="spin" /> Entscheidung wird
                geladen …
              </p>
            ) : (
              <div className="decision-table-scroll">
                <table className="decision-table ranking-table">
                  <thead>
                    <tr>
                      <th>Lieferant</th>
                      <th>Zulässigkeit</th>
                      <th>Punkte / 1.000</th>
                      <th>Punkte auf gemeinsamer Basis</th>
                      <th>Malus</th>
                      <th>Technischer Rang</th>
                    </tr>
                  </thead>
                  <tbody>
                    {summary.rows.map((row) => (
                      <tr key={row.supplier_id}>
                        <th>
                          {row.name ??
                            project.suppliers.find(
                              (s) => s.id === row.supplier_id,
                            )?.name}
                        </th>
                        <td>
                          <StatusBadge
                            status={eligibilityBadges[row.eligibility]?.style ?? "not_evidenced"}
                            label={eligibilityBadges[row.eligibility]?.label ?? row.eligibility}
                          />
                        </td>
                        <td>
                          {number(row.score)}
                          {row.scoring_coverage != null && (
                            <small>
                              {number(row.scoring_coverage * 100)} % des Gewichts bewertet
                              {row.scoring_coverage < 1 ? " · Teilpunktesumme" : ""}
                            </small>
                          )}
                          {row.score != null && (row.provisional ?? !row.ready) && (
                            <small>Vorläufig</small>
                          )}
                        </td>
                        <td>
                          {number(row.ranking_score === undefined ? row.score : row.ranking_score)}
                          {row.eligibility === "excluded" && <small>Nicht in der Rangfolge</small>}
                        </td>
                        <td>
                          {row.malus == null
                            ? "Offen"
                            : `${number(row.malus * 100)} %`}
                          {row.malus != null && !summary.complete && <small>Vorläufig</small>}
                        </td>
                        <td>
                          {row.rank ?? "—"}
                          {row.rank != null && !summary.complete && <small>Vorläufig</small>}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            {summary?.rows.some((row) => row.warnings.length) && (
              <div className="decision-fields">
                {summary.rows
                  .filter((row) => row.warnings.length)
                  .map((row) => (
                    <div key={row.supplier_id}>
                      <h3>{row.name}</h3>
                      <ul className="decision-warnings">
                        {row.warnings.map((w, i) => (
                          <li key={i}>{w}</li>
                        ))}
                      </ul>
                    </div>
                  ))}
              </div>
            )}
            {project.run.status !== "running" && matrix.scores.some((s) => s.points != null)
              && matrix.criteria.some((c) => c.active && c.requirement_ids.length) && (
              <div className="advice-link">
                <button className="button secondary" onClick={() => {
                  setAdviceWanted(true);
                  setTab("configuration");
                }}>
                  <Sparkles size={15} /> KI-Vorschlag zur Gewichtung
                </button>
                <span className="field-hint">
                  Optional: Welche Kriterien sind laut Lastenheft wichtiger? Ein neuer Vorschlag braucht eine, höchstens zwei Copilot-Anfragen. Die Rangfolge ändert sich erst, wenn du Vorschläge übernimmst und speicherst.
                </span>
              </div>
            )}
          </section>
          <section className="decision-panel">
            <h2>Kriterienmatrix mit Belegen</h2>
            <div className="decision-table-scroll">
              <table className="decision-table criteria-table">
                <thead>
                  <tr>
                    <th>Kriterium</th>
                    {project.suppliers.map((s) => (
                      <th key={s.id}>{s.name}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {matrix.criteria
                    .filter((c) => c.active)
                    .map((c) => (
                      <tr key={c.id}>
                        <th>
                          {c.position} · {c.title}
                          {summary?.criteria_without_best?.includes(c.id) && (
                            <small className="criterion-warning">{missingBestHint}</small>
                          )}
                          <small>{c.explanation}</small>
                        </th>
                        {project.suppliers.map((supplier) => {
                          const resultRows = project.results.filter(
                            (r) =>
                              r.supplier_id === supplier.id &&
                              c.requirement_ids.includes(r.requirement_id),
                          );
                          const contribution = summary?.rows
                            .find((r) => r.supplier_id === supplier.id)
                            ?.contributions.find(
                              (v) => v.criterion_id === c.id,
                            );
                          const score = matrix.scores.find(
                            (s) => s.supplier_id === supplier.id && s.criterion_id === c.id,
                          );
                          return (
                            <td key={supplier.id}>
                              <strong>
                                {number(contribution?.points)} / 10
                              </strong>
                              {contribution?.points != null && (
                                <small>
                                  {scoreLabel(contribution.confirmed ?? score?.confirmed, score?.manual)}
                                </small>
                              )}
                              {score && scoreExplanation(score) && (
                                <p className="score-explanation">{scoreExplanation(score)}</p>
                              )}
                              <small>
                                Beitrag: {number(contribution?.contribution)} ·
                                Gewicht:{" "}
                                {contribution?.weight == null
                                  ? "Offen"
                                  : `${number(contribution.weight * 100)} %`}
                              </small>
                              <div className="status-counts">
                                {Object.entries(labels).map(([key, title]) => {
                                  const n = resultRows.filter(
                                    (r) => r.status === key,
                                  ).length;
                                  return n ? (
                                    <span key={key}>
                                      {n} {title}
                                    </span>
                                  ) : null;
                                })}
                                {!c.requirement_ids.length && (
                                  <span>Zuordnung offen</span>
                                )}
                                {c.requirement_ids.length >
                                  resultRows.length && (
                                  <span>
                                    {c.requirement_ids.length -
                                      resultRows.length}{" "}
                                    ausstehend
                                  </span>
                                )}
                              </div>
                              <RequirementLinks
                                requirements={c.requirement_ids.map(id => requirementsById.get(id)).filter(r => r !== undefined)}
                                supplier={supplier} results={resultRows} onDetail={onDetail}
                              />
                            </td>
                          );
                        })}
                      </tr>
                    ))}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
    </div>
  );
}
