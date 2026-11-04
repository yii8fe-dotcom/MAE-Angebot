import test, { assert } from "./browserTestHarness.test.ts";
import { normalizeDirectScenario } from "./matrixLogic.ts";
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
