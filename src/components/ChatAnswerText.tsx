// Render common emphasis as React text nodes; never interpret model output as HTML.
export function ChatAnswerText({ text }: { text: string }) {
  return <p className="chat-answer-text">{text.split(/(\*\*[^*]+\*\*|`[^`\n]+`)/g).map((part, index) => {
    if (part.startsWith("**") && part.endsWith("**")) return <strong key={index}>{part.slice(2, -2)}</strong>;
    if (part.startsWith("`") && part.endsWith("`")) return <code key={index}>{part.slice(1, -1)}</code>;
    return part;
  })}</p>;
}
