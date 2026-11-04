import { groupNames, type Criterion, type WeightScenario } from "./matrixTypes";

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
