type TestResult = { name: string; status: "passed" | "failed"; error?: string };
const results: TestResult[] = [];
const cases: { name: string; body: () => void | Promise<void> }[] = [];

export default function test(name: string, body: () => void | Promise<void>): void {
  cases.push({ name, body });
}

export const assert = {
  equal(actual: unknown, expected: unknown): void {
    if (!Object.is(actual, expected)) {
      throw new Error(`Expected ${String(expected)}, received ${String(actual)}`);
    }
  },
  ok(condition: unknown): void {
    if (!condition) throw new Error("Expected a truthy value");
  },
  throws(body: () => unknown, expected: RegExp): void {
    let thrown = false;
    try {
      body();
    } catch (error) {
      thrown = true;
      const message = error instanceof Error ? error.message : String(error);
      if (!expected.test(message)) throw new Error(`Unexpected error: ${message}`);
    }
    if (!thrown) throw new Error(`Expected an exception matching ${expected}`);
  },
};

export async function finish(): Promise<void> {
  for (const { name, body } of cases) {
    try {
      await body();
      results.push({ name, status: "passed" });
    } catch (error) {
      results.push({ name, status: "failed", error: String(error) });
    }
  }
  const target = document.createElement("pre");
  target.id = "mae-test-result";
  target.textContent = JSON.stringify({
    complete: true,
    passed: results.filter((r) => r.status === "passed").length,
    failed: results.filter((r) => r.status === "failed").length,
    tests: results,
  });
  document.body.append(target);
  if (location.protocol === "http:") await fetch("/__test-result", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: target.textContent,
  });
}
