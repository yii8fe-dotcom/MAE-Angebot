import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../../browserTestHarness.test";
import type { Project } from "../../api/types";
import type { ComparisonController } from "../../shared/hooks/useComparison";
import { MatrixView } from "./MatrixView";

function projectWithStatus(status: Project["run"]["status"]): Project {
  return {
    id: "pdf-project",
    name: "PDF-Test",
    is_demo: false,
    documents: [],
    suppliers: [
      { id: "supplier-a", name: "Nordwerk", document_id: "offer-a" },
      { id: "supplier-b", name: "Vektor", document_id: "offer-b" },
    ],
    requirements: [],
    results: [],
    run: { status },
  } as unknown as Project;
}

test("supplier PDF links are terminal-only and share the default-off deviations option", () => {
  const project = projectWithStatus("completed");
  const state = {
    mode: "demo",
    busy: null,
    connection: { connected: true },
    run: () => Promise.resolve(),
    control: () => Promise.resolve(),
    setView: () => {},
    loadDemo: () => Promise.resolve(),
    openStart: () => {},
  } as unknown as ComparisonController;
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const render = () => flushSync(() => root.render(
    <MatrixView state={state} project={project} onDetail={() => {}} />,
  ));
  try {
    render();
    const option = container.querySelector<HTMLInputElement>(
      'input[aria-label="Bekannte Abweichungen einschließen"]',
    )!;
    assert.ok(!option.checked);
    const links = [...container.querySelectorAll<HTMLAnchorElement>(
      'a[aria-label^="Fehlende Informationen als PDF"]',
    )];
    assert.equal(links.length, 2);
    assert.ok(links.every(link => !link.href.includes("include_deviations")));
    assert.ok(links[0].href.includes("supplier-a"));

    flushSync(() => option.click());
    const optedIn = [...container.querySelectorAll<HTMLAnchorElement>(
      'a[aria-label^="Fehlende Informationen als PDF"]',
    )];
    assert.ok(optedIn.every(link => link.href.includes("include_deviations=true")));

    project.run.status = "running";
    render();
    assert.equal(container.querySelectorAll(
      'a[aria-label^="Fehlende Informationen als PDF"]',
    ).length, 0);
    assert.equal(container.querySelector(
      'input[aria-label="Bekannte Abweichungen einschließen"]',
    ), null);

    project.run.status = "completed_with_warnings";
    render();
    assert.equal(container.querySelectorAll(
      'a[aria-label^="Fehlende Informationen als PDF"]',
    ).length, 2);

    for (const status of ["idle", "paused", "failed", "cancelled"] as const) {
      project.run.status = status;
      render();
      assert.equal(container.querySelectorAll(
        'a[aria-label^="Fehlende Informationen als PDF"]',
      ).length, 0);
      assert.equal(container.querySelector(
        'input[aria-label="Bekannte Abweichungen einschließen"]',
      ), null);
    }
  } finally {
    flushSync(() => root.unmount());
    container.remove();
  }
});
