import type { ReactNode } from "react";

// A small Markdown subset rendered as React nodes; model output is never treated as HTML.
// Blocks: headings, paragraphs, bullet and numbered lists, tables, quotes, code fences.
// Inline: **bold**, `code`, citation numbers [1] and, while streaming, [[source]] marks.

type Block =
  | { kind: "heading"; level: number; text: string }
  | { kind: "paragraph"; text: string }
  | { kind: "list"; ordered: boolean; items: string[] }
  | { kind: "table"; header: string[]; rows: string[][] }
  | { kind: "quote"; text: string }
  | { kind: "code"; text: string };

const bullet = /^\s*[-*•]\s+/;
const numbered = /^\s*\d+[.)]\s+/;
const tableRow = /^\s*\|.*\|\s*$/;
const separator = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;

function cells(line: string) {
  return line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(cell => cell.trim());
}

export function parseBlocks(text: string): Block[] {
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  const blocks: Block[] = [];
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) { index++; continue; }
    if (line.trim().startsWith("```")) {
      const body: string[] = [];
      index++;
      while (index < lines.length && !lines[index].trim().startsWith("```")) body.push(lines[index++]);
      index++;
      blocks.push({ kind: "code", text: body.join("\n") });
      continue;
    }
    const heading = /^\s*(#{1,6})\s+(.*)$/.exec(line);
    if (heading) { blocks.push({ kind: "heading", level: heading[1].length, text: heading[2] }); index++; continue; }
    if (tableRow.test(line) && index + 1 < lines.length && separator.test(lines[index + 1])) {
      const header = cells(line);
      const rows: string[][] = [];
      index += 2;
      while (index < lines.length && tableRow.test(lines[index])) rows.push(cells(lines[index++]));
      blocks.push({ kind: "table", header, rows });
      continue;
    }
    if (bullet.test(line) || numbered.test(line)) {
      const ordered = numbered.test(line);
      const marker = ordered ? numbered : bullet;
      const items: string[] = [];
      while (index < lines.length && lines[index].trim()) {
        if (marker.test(lines[index])) items.push(lines[index].replace(marker, ""));
        else if (items.length && /^\s+/.test(lines[index])) items[items.length - 1] += " " + lines[index].trim();
        else break;
        index++;
      }
      blocks.push({ kind: "list", ordered, items });
      continue;
    }
    if (/^\s*>\s?/.test(line)) {
      const quote: string[] = [];
      while (index < lines.length && /^\s*>\s?/.test(lines[index])) quote.push(lines[index++].replace(/^\s*>\s?/, ""));
      blocks.push({ kind: "quote", text: quote.join("\n") });
      continue;
    }
    const paragraph: string[] = [];
    while (index < lines.length && lines[index].trim() && !/^\s*(#{1,6}\s|```|>)/.test(lines[index])
      && !bullet.test(lines[index]) && !numbered.test(lines[index])
      && !(tableRow.test(lines[index]) && index + 1 < lines.length && separator.test(lines[index + 1]))) {
      paragraph.push(lines[index++]);
    }
    blocks.push({ kind: "paragraph", text: paragraph.join("\n") });
  }
  return blocks;
}

function inline(text: string): ReactNode[] {
  return text.split(/(\*\*[^*]+\*\*|`[^`\n]+`|\[\[[^\]\n]+\]\]|\[\d+\])/g).map((part, index) => {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) return <strong key={index}>{part.slice(2, -2)}</strong>;
    if (part.startsWith("`") && part.endsWith("`") && part.length > 2) return <code key={index}>{part.slice(1, -1)}</code>;
    if (/^\[\[[^\]\n]+\]\]$/.test(part)) return <sup key={index} className="chat-cite pending" title="Quelle wird nach der Antwort verknüpft">·</sup>;
    if (/^\[\d+\]$/.test(part)) return <sup key={index} className="chat-cite">{part}</sup>;
    return part;
  });
}

export function ChatAnswerText({ text, streaming = false }: { text: string; streaming?: boolean }) {
  const blocks = parseBlocks(text);
  return <div className={streaming ? "chat-answer-text streaming" : "chat-answer-text"}>
    {blocks.map((block, index) => {
      switch (block.kind) {
        case "heading": return block.level <= 2 ? <h3 key={index}>{inline(block.text)}</h3> : <h4 key={index}>{inline(block.text)}</h4>;
        case "list": return block.ordered
          ? <ol key={index}>{block.items.map((item, i) => <li key={i}>{inline(item)}</li>)}</ol>
          : <ul key={index}>{block.items.map((item, i) => <li key={i}>{inline(item)}</li>)}</ul>;
        case "table": return <div key={index} className="chat-table"><table>
          <thead><tr>{block.header.map((cell, i) => <th key={i}>{inline(cell)}</th>)}</tr></thead>
          <tbody>{block.rows.map((row, r) => <tr key={r}>{row.map((cell, i) => <td key={i}>{inline(cell)}</td>)}</tr>)}</tbody>
        </table></div>;
        case "quote": return <blockquote key={index}>{inline(block.text)}</blockquote>;
        case "code": return <pre key={index}><code>{block.text}</code></pre>;
        default: return <p key={index}>{inline(block.text)}</p>;
      }
    })}
  </div>;
}
