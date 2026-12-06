import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "../browserTestHarness.test";
import { AppVersion } from "./components/DesktopControls";

async function render(release: string | null) {
  const original = window.fetch;
  window.fetch = async input => {
    if (!String(input).endsWith("/api/desktop/status")) throw new Error("Unerwartete Anfrage " + input);
    return Response.json({ desktop: false, version: "0.1.0", release });
  };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  try {
    flushSync(() => root.render(<AppVersion />));
    for (let i = 0; i < 100 && !container.textContent; i++) await new Promise(r => setTimeout(r, 10));
    return container.textContent ?? "";
  } finally {
    flushSync(() => root.unmount());
    container.remove();
    window.fetch = original;
  }
}

test("the sidebar names the installed release", async () => {
  assert.equal(await render("v0.1.9"), "MAE v0.1.9");
  assert.equal(await render(null), "MAE · Entwicklungsstand");
});
