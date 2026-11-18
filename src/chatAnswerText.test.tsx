import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import test, { assert } from "./browserTestHarness.test";
import { ChatAnswerText, parseBlocks } from "./components/ChatAnswerText";

function render(text: string, streaming = false) {
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  flushSync(() => root.render(<ChatAnswerText text={text} streaming={streaming} />));
  const html = container.innerHTML;
  flushSync(() => root.unmount());
  container.remove();
  return html;
}

test("chat answers render headings, lists and tables like a chat assistant", () => {
  const text = "## Ergebnis\nKurz gesagt: **B** liegt vorn [1].\n\n- erster Punkt\n- zweiter Punkt\n\n| Lieferant | Punkte |\n|---|---|\n| A | 8 |\n| B | 10 |";
  assert.equal(parseBlocks(text).map(block => block.kind).join(","), "heading,paragraph,list,table");
  const html = render(text);
  assert.ok(html.includes("<h3>Ergebnis</h3>"));
  assert.ok(html.includes("<strong>B</strong>"));
  assert.ok(html.includes('<sup class="chat-cite">[1]</sup>'));
  assert.ok(html.includes("<li>zweiter Punkt</li>"));
  assert.ok(html.includes("<th>Lieferant</th>") && html.includes("<td>10</td>"));
});

test("model text is never interpreted as HTML and pending source marks stay small", () => {
  const html = render("<img src=x onerror=alert(1)> laut Angebot [[result:r1:s1]]", true);
  assert.ok(!html.includes("<img"));
  assert.ok(html.includes("chat-cite pending"));
  assert.ok(html.includes("streaming"));
});
