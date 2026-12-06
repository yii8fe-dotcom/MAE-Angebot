import test, { assert } from "../../browserTestHarness.test.ts";
import {
  configurationProblems,
  matrixStamp,
  normalizeDirectScenario,
  weightSumLabel,
  withValidMandatoryReviews,
} from "./matrixLogic.ts";
import { errorMessage } from "../../api/api.ts";
const groups = ["quality", "performance", "service", "supplier"];
const criteria = groups.map((group) => ({
  id: group,
  title: group,
  group_id: group,
  active: true,
}));
const scenario = () => ({
  id: "a",
  name: "A",
  mode: "direct",
  main: { quality: 0.4, performance: 0.2, service: 0.1, supplier: 0.1 },
  sub: Object.fromEntries(groups.map((g) => [g, 1])),
  rules: { fixed_main: {}, supplier_min: 0 },
  pairwise_main: {},
  pairwise_sub: {},
});
test("explicit preview preserves proportions and does not mutate saved values", () => {
  const input = scenario();
  const result = normalizeDirectScenario(input, criteria);
  assert.equal(result.main.quality, 0.5);
  assert.equal(result.main.supplier, 0.125);
  assert.equal(input.main.quality, 0.4);
});
test("unknown weight is rejected; an explicit zero stays zero", () => {
  const input = scenario();
  input.main.service = null;
  assert.throws(() => normalizeDirectScenario(input, criteria), /fehlt/);
  input.main.service = 0;
  assert.equal(normalizeDirectScenario(input, criteria).main.service, 0);
});
test("supplier minimum preserves fixed main weights", () => {
  const input = scenario();
  input.rules = { fixed_main: { quality: 0.5 }, supplier_min: 0.25 };
  const result = normalizeDirectScenario(input, criteria);
  assert.equal(result.main.quality, 0.5);
  assert.equal(result.main.supplier, 0.25);
  assert.ok(Math.abs(result.main.performance - 1 / 6) < 1e-10);
  assert.ok(
    Math.abs(Object.values(result.main).reduce((n, v) => n + v, 0) - 1) < 1e-10,
  );
});
test("new criteria require explicit subweights before normalizing", () => {
  const input = scenario();
  const more = [
    ...criteria,
    { id: "quality2", title: "Neu", group_id: "quality", active: true },
  ];
  assert.throws(() => normalizeDirectScenario(input, more), /fehlt/);
  input.sub.quality2 = 1;
  const result = normalizeDirectScenario(input, more);
  assert.equal(result.sub.quality, 0.5);
  assert.equal(result.sub.quality2, 0.5);
});
test("zero sums and conflicting rules never invent weights", () => {
  const input = scenario();
  input.main = Object.fromEntries(groups.map((g) => [g, 0]));
  assert.throws(() => normalizeDirectScenario(input, criteria), /positives/);
  const conflict = scenario();
  conflict.rules = { fixed_main: { supplier: 0.1 }, supplier_min: 0.2 };
  assert.throws(
    () => normalizeDirectScenario(conflict, criteria),
    /widerspricht/,
  );
});
test("weight sums that fail validation never read as 100 %", () => {
  assert.ok(weightSumLabel(0.99999999).startsWith("99,999999"));
  assert.ok(weightSumLabel(1.00000002).startsWith("100,000002"));
  assert.equal(weightSumLabel(0.1 + 0.2 + 0.7), weightSumLabel(1));
  assert.ok(weightSumLabel(0.4).startsWith("40"));
});
test("overall must reviews follow the backend id set before saving", () => {
  const config = {
    criteria: [
      { id: "mapped", must: true, requirement_ids: ["r1"] },
      { id: "open", must: true, requirement_ids: [] },
    ],
    mandatory: [{ id: "safety" }],
    mandatory_reviews: ["mapped", "open", "safety"].map((id) => ({ supplier_id: "s", mandatory_id: id })),
  };
  const result = withValidMandatoryReviews(config);
  assert.equal(result.mandatory_reviews.map((r) => r.mandatory_id).join(","), "open,safety");
  assert.equal(config.mandatory_reviews.length, 3);
});
test("configuration problems name points, malus and manual requirements", () => {
  const config = {
    criteria: [{ id: "c", title: "Taktzeit" }],
    scores: [{ criterion_id: "c", points: 12 }],
    max_malus: 1.5,
    manual_requirements: [{ title: " ", text: "Sollwert" }],
  };
  const problems = configurationProblems(config).join(" ");
  assert.ok(problems.includes("Taktzeit") && problems.includes("0 und 10"));
  assert.ok(problems.includes("Malus"));
  assert.ok(problems.includes("Bezeichnung"));
  assert.equal(configurationProblems({ ...config, scores: [], max_malus: 0.05, manual_requirements: [] }).length, 0);
});
test("matrix stamp ignores the template and detects saved changes", () => {
  const matrix = { template: { profiles: [] }, revision: 3, scores: [{ points: 5 }] };
  assert.equal(matrixStamp(matrix), matrixStamp({ ...matrix, template: { profiles: [{ id: "x" }] } }));
  assert.ok(matrixStamp(matrix) !== matrixStamp({ ...matrix, scores: [{ points: 6 }] }));
  assert.ok(matrixStamp(matrix).length < 64);
});
test("new and changed points must be integers from 0 to 10, even when another supplier has 10", () => {
  const best = { criterion_id: "c", supplier_id: "a", points: 10 };
  const other = { ...best, supplier_id: "b", points: 7.5 };
  const matrix = { criteria: [{ id: "c", position: "1.1", title: "Taktzeit", active: true }],
    scores: [best, other], max_malus: 0 };
  for (const points of [-1, 2.2, 11]) {
    const draft = { ...matrix, scores: [best, { ...other, points }] };
    for (const saved of [undefined, matrix, { ...matrix, scores: [best] }]) {
      assert.ok(configurationProblems(draft, saved).some(p => p.includes("ganze Zahlen zwischen 0 und 10")));
    }
  }
  for (const points of [0, 1, 10, null]) {
    assert.equal(configurationProblems({ ...matrix, scores: [best, { ...other, points }] }, matrix).length, 0);
  }
});
test("the best-score rule follows changed values across suppliers and ignores unrelated legacy rows", () => {
  const criterion = { id: "c", position: "1.1", title: "Taktzeit", active: true };
  const first = { criterion_id: "c", supplier_id: "a", points: 10 };
  const second = { criterion_id: "c", supplier_id: "b", points: 0 };
  const legacy = { ...second, criterion_id: "legacy", points: 6.5 };
  const saved = { criteria: [criterion, { ...criterion, id: "legacy", title: "Altstand" }],
    scores: [first, second, legacy], max_malus: 0 };
  const changed = scores => configurationProblems({ ...saved, scores }, saved).join(" ");
  const message = "Kriterium 1.1 (Taktzeit): Mindestens ein Lieferant muss 10 Punkte erhalten.";
  assert.equal(changed([legacy, second, { ...first, points: 9 }]), message);
  assert.equal(changed([legacy, second, { ...first, points: null }]), message);
  assert.equal(changed([legacy, second]), message);
  assert.equal(changed([legacy]), "");
  assert.equal(changed([first, { ...second, points: 8 }, { ...legacy, confirmed: true }]), "");
  assert.equal(changed([first, second, { ...legacy, points: 7 }]),
    "Kriterium 1.1 (Altstand): Mindestens ein Lieferant muss 10 Punkte erhalten.");
  const onlyZero = { ...saved, criteria: [criterion], scores: [second] };
  assert.equal(configurationProblems(onlyZero).join(" "), message);
  assert.equal(configurationProblems(onlyZero, { ...onlyZero, scores: [] }).join(" "), message);
  assert.equal(configurationProblems({ ...onlyZero, criteria: [{ ...criterion, active: false }] }).length, 0);
});
test("validation lists from the server become readable German field messages", () => {
  const message = errorMessage([
    { loc: ["body", "scores", 2, "points"], type: "less_than_equal", ctx: { le: 10 }, msg: "Input should be less than or equal to 10" },
  ]);
  assert.equal(message, "Bitte die Angaben prüfen. Punktbewertungen › Nr. 3 › Punkte: darf höchstens 10 sein.");
  assert.equal(errorMessage("Lesbarer Fehler"), "Lesbarer Fehler");
  assert.equal(errorMessage([]), null);
});
