import { groupNames, type Criterion, type MatrixConfiguration, type ScoreReview, type WeightAdviceItem, type WeightScenario } from "../../api/matrixTypes";

/** Same id set as the backend: overall must checks plus must criteria without mapped requirements. */
export function withValidMandatoryReviews(config: MatrixConfiguration): MatrixConfiguration {
  const ids = new Set([
    ...config.mandatory.map((m) => m.id),
    ...config.criteria.filter((c) => c.must && !c.requirement_ids.length).map((c) => c.id),
  ]);
  return {
    ...config,
    mandatory_reviews: config.mandatory_reviews.filter((r) => ids.has(r.mandatory_id)),
  };
}

export const missingBestHint = "Keine 10 in dieser Zeile – die beste Lösung muss 10 Punkte erhalten.";

export function scoreLabel(confirmed?: boolean, manual?: boolean) {
  return confirmed ? "Manuell geprüft" : manual ? "Manuell korrigiert" : "KI-Bewertung";
}

/** The reason for the points, the same text as `ScoreReview.explanation` writes into the Excel. */
export function scoreExplanation(score: ScoreReview) {
  return [score.rationale, ...score.warnings ?? []].join("\n").trim();
}

export function configurationProblems(config: MatrixConfiguration, saved?: MatrixConfiguration | null): string[] {
  const problems: string[] = [];
  const cellKey = (score: ScoreReview) => JSON.stringify([score.criterion_id, score.supplier_id]);
  const previous = new Map(saved?.scores.map(score => [cellKey(score), score]));
  const changedRows = new Set<string>();
  const maxima = new Map<string, number>();
  for (const score of config.scores) {
    const key = cellKey(score);
    const oldPoints = previous.get(key)?.points ?? null;
    previous.delete(key);
    if (score.points != null) {
      maxima.set(score.criterion_id, Math.max(maxima.get(score.criterion_id) ?? -Infinity, score.points));
    }
    if (saved && oldPoints === score.points) continue;
    changedRows.add(score.criterion_id);
    if (score.points != null && (!Number.isInteger(score.points) || score.points < 0 || score.points > 10)) {
      const title = config.criteria.find((c) => c.id === score.criterion_id)?.title ?? score.criterion_id;
      problems.push(`Punkte für „${title}“ müssen ganze Zahlen zwischen 0 und 10 sein.`);
    }
  }
  for (const removed of previous.values()) {
    if (removed.points != null) changedRows.add(removed.criterion_id);
  }
  for (const criterion of config.criteria) {
    const max = maxima.get(criterion.id);
    if (criterion.active && changedRows.has(criterion.id) && max != null && max !== 10) {
      problems.push(`Kriterium ${criterion.position} (${criterion.title}): Mindestens ein Lieferant muss 10 Punkte erhalten.`);
    }
  }
  if (!Number.isFinite(config.max_malus) || config.max_malus < 0 || config.max_malus > 1)
    problems.push("Der maximale Malus muss zwischen 0 und 100 % liegen.");
  if ((config.manual_requirements ?? []).some((r) => !r.title.trim() || !r.text.trim()))
    problems.push("Eigene Anforderungen benötigen eine Bezeichnung und einen Anforderungstext.");
  return problems;
}

/** Small change marker of a saved matrix. The immutable template is left out. */
export function matrixStamp(matrix: MatrixConfiguration | null | undefined): string {
  if (!matrix) return "";
  const text = JSON.stringify({ ...matrix, template: null });
  let first = 0x811c9dc5;
  let second = 0x9e3779b9;
  for (let index = 0; index < text.length; index++) {
    const code = text.charCodeAt(index);
    first = Math.imul(first ^ code, 0x01000193);
    second = Math.imul(second ^ code, 0x5bd1e995);
  }
  return `${matrix.revision}:${text.length}:${(first >>> 0).toString(36)}${(second >>> 0).toString(36)}`;
}

const sumFormat = { style: "percent", maximumFractionDigits: 4 } as const;
/** An invalid sum must never read as "100 %" because of rounding. */
export function weightSumLabel(sum: number): string {
  const text = sum.toLocaleString("de", sumFormat);
  if (Math.abs(sum - 1) <= 1e-8 || text !== (1).toLocaleString("de", sumFormat)) return text;
  // Outside the 1e-8 tolerance ten decimals always show the deviation, e.g. 99,999999 %.
  return sum.toLocaleString("de", { style: "percent", maximumFractionDigits: 10 });
}

export function weightProblems(scenario: WeightScenario, criteria: Criterion[]): string[] {
  const problems: string[] = [];
  const active = criteria.filter(c => c.active);
  const valid = (value: number | null | undefined): value is number =>
    value != null && Number.isFinite(value) && value >= 0 && value <= 1;
  const checkSum = (values: (number | null | undefined)[], label: string) => {
    if (values.some(v => !valid(v))) problems.push(`${label}: Alle Gewichte müssen zwischen 0 und 100 % liegen.`);
    else if (Math.abs(values.reduce<number>((sum, v) => sum + (v ?? 0), 0) - 1) > 1e-8)
      problems.push(`${label}: Die Summe muss 100 % ergeben.`);
  };
  checkSum(Object.keys(groupNames).map(g => scenario.main[g]), "Hauptgruppen");
  for (const [group, label] of Object.entries(groupNames)) {
    const members = active.filter(c => c.group_id === group);
    if (members.length) checkSum(members.map(c => scenario.sub[c.id]), label);
    else if (scenario.main[group] !== 0) problems.push(`${label}: Ohne aktive Kriterien muss das Gewicht 0 % sein.`);
    const fixed = scenario.rules.fixed_main[group];
    if (fixed != null && Math.abs((scenario.main[group] ?? -1) - fixed) > 1e-8)
      problems.push(`${label}: Das Gewicht widerspricht der aktivierten Vorlagenregel.`);
  }
  if ((scenario.main.supplier ?? 0) + 1e-8 < scenario.rules.supplier_min)
    problems.push(`Lieferantenbewertung: Die Vorlagenregel verlangt mindestens ${scenario.rules.supplier_min * 100} %.`);
  return problems;
}

export function followsAdvice(scenario: WeightScenario, item: WeightAdviceItem) {
  return Math.abs((scenario.sub[item.criterion_id] ?? -1) - item.suggested_weight) < 1e-9;
}

/** Puts one suggested weight into its group; the group keeps 100 %.
 *  The other suggested criteria make room first, so criteria without a suggestion keep
 *  their weight and accepting one by one ends at the same weights as accepting all. */
export function applyAdvice(
  scenario: WeightScenario,
  criteria: Criterion[],
  items: WeightAdviceItem[],
  id: string,
): WeightScenario {
  const target = items.find(i => i.criterion_id === id)!.suggested_weight;
  const group = criteria.find(c => c.id === id)!.group_id;
  const others = criteria.filter(c => c.active && c.group_id === group && c.id !== id).map(c => c.id);
  const weight = (key: string) => scenario.sub[key] ?? 0;
  const open = items.filter(i => others.includes(i.criterion_id) && !followsAdvice(scenario, i)).map(i => i.criterion_id);
  const unsuggested = others.filter(key => !items.some(i => i.criterion_id === key));
  const total = others.reduce((sum, key) => sum + weight(key), 0);
  const missing = 1 - target - total;
  if (Math.abs(missing) < 1e-12) return { ...scenario, mode: "direct", sub: { ...scenario.sub, [id]: target } };
  const room = [open, unsuggested, others].find(keys => {
    const sum = keys.reduce((n, key) => n + weight(key), 0);
    return sum > 0 && sum + missing >= -1e-9;
  });
  if (!room) return scenario;
  const before = room.reduce((sum, key) => sum + weight(key), 0);
  const sub = { ...scenario.sub, [id]: target };
  for (const key of room) sub[key] = Math.max(0, weight(key) * (before + missing) / before);
  // A neighbour that lands on its own suggestion takes the exact value, without float dust.
  for (const item of items)
    if (room.includes(item.criterion_id) && followsAdvice({ ...scenario, sub }, item)) sub[item.criterion_id] = item.suggested_weight;
  return { ...scenario, mode: "direct", sub };
}

/** Explicit preview action only: unknown inputs are never filled in. */
export function normalizeDirectScenario(
  scenario: WeightScenario,
  criteria: Criterion[],
): WeightScenario {
  const groups = ["quality", "performance", "service", "supplier"];
  const active = criteria.filter((c) => c.active);
  const activeGroups = groups.filter((group) =>
    active.some((c) => c.group_id === group),
  );
  if (!active.length)
    throw new Error("Mindestens ein aktives Kriterium ist erforderlich.");
  const value = (v: number | null | undefined, label: string) => {
    if (v == null)
      throw new Error(
        `${label}: Ein Gewicht fehlt. Bitte ausdrücklich einen Wert eingeben.`,
      );
    if (!Number.isFinite(v) || v < 0 || v > 1)
      throw new Error(`${label}: Gewicht muss zwischen 0 und 100 % liegen.`);
    return v;
  };
  const raw = Object.fromEntries(
    activeGroups.map((group) => [
      group,
      value(scenario.main[group], "Hauptgruppe"),
    ]),
  );
  const fixed = { ...scenario.rules.fixed_main };
  for (const [group, v] of Object.entries(fixed)) {
    value(v, "Feste Hauptgruppe");
    if (!activeGroups.includes(group))
      throw new Error(
        "Eine feste Gewichtungsregel betrifft eine inaktive Gruppe.",
      );
  }
  const allocate = () => {
    const remaining = 1 - Object.values(fixed).reduce((n, v) => n + v, 0);
    const free = activeGroups.filter((group) => !(group in fixed));
    const total = free.reduce((n, group) => n + raw[group], 0);
    if (remaining < -1e-8 || (!free.length && Math.abs(remaining) > 1e-8))
      throw new Error(
        "Die festen Hauptgewichte lassen sich nicht auf 100 % verteilen.",
      );
    if (remaining > 1e-8 && total <= 0)
      throw new Error(
        "Freie Hauptgruppen benötigen mindestens ein positives Gewicht.",
      );
    return {
      ...Object.fromEntries(groups.map((group) => [group, 0])),
      ...fixed,
      ...Object.fromEntries(
        free.map((group) => [
          group,
          total ? (raw[group] / total) * Math.max(0, remaining) : 0,
        ]),
      ),
    };
  };
  let main = allocate();
  const minimum = value(scenario.rules.supplier_min, "Lieferantenminimum");
  if (main.supplier + 1e-8 < minimum) {
    if ("supplier" in fixed || !activeGroups.includes("supplier"))
      throw new Error(
        "Das Lieferantenminimum widerspricht den festen oder aktiven Gruppen.",
      );
    fixed.supplier = minimum;
    main = allocate();
  }
  const sub = { ...scenario.sub };
  for (const group of activeGroups) {
    const members = active.filter((c) => c.group_id === group);
    const total = members.reduce(
      (n, c) => n + value(scenario.sub[c.id], c.title),
      0,
    );
    if (total <= 0)
      throw new Error(
        "Jede aktive Gruppe benötigt mindestens ein positives Untergewicht.",
      );
    for (const c of members) sub[c.id] = (scenario.sub[c.id] as number) / total;
  }
  return { ...scenario, mode: "direct", main, sub };
}
