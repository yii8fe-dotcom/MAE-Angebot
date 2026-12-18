import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { ArrowUp, BookOpen, Download, LoaderCircle, PencilLine, Plus, Settings2, Square } from "lucide-react";
import { api, errorMessage } from "../../api/api";
import { updateSession, useSessionState } from "../../shared/sessionState";
import type { ChatMessage, ChatState } from "./chatTypes";
import { ChatAnswerText } from "./ChatAnswerText";
import { DocumentDrawer } from "../documents/DocumentDrawer";
import type { ComparisonController } from "../../shared/hooks/useComparison";
import { contextLabel, effortLabel } from "../../shared/modelOptions";
import type { Doc, Project } from "../../api/types";

const starters = [
  { label: "Angebotsunterschiede", question: "Welche wesentlichen Unterschiede gibt es zwischen den Angeboten?" },
  { label: "Offene Lieferantenfragen", question: "Welche offenen Punkte sollten wir mit den Lieferanten klären?" },
  { label: "Kritische Abweichungen mit Belegen", question: "Erkläre mir die kritischsten Abweichungen mit Quellen." },
];

export function ChatView({ state, project }: { state: ComparisonController; project: Project }) {
  const [chat, setChat] = useState<ChatState | null>(null);
  const [selectedId, setSelectedId] = useSessionState<string | null>(`chat:${project.id}:selected`, null);
  const questionKey = (id: string | null) => `chat:${project.id}:${id ?? "current"}:question`;
  const [question, setQuestion] = useSessionState(questionKey(selectedId), "");
  const latestQuestion = useRef(question);
  latestQuestion.current = question;
  const [error, setError] = useState("");
  const [posting, setPosting] = useState(false);
  const [exporting, setExporting] = useState<string | null>(null);
  const [source, setSource] = useState<{ doc: Doc; page: number } | null>(null);
  const [pendingRequest, setPendingRequest] = useSessionState<{ key: string; id: string } | null>(`chat:${project.id}:request`, null);
  const messageArea = useRef<HTMLDivElement | null>(null);
  const input = useRef<HTMLTextAreaElement | null>(null);
  const followLatest = useRef(true);
  const messages = chat?.conversation?.messages ?? [];
  const pending = messages.find(message => message.status === "running");
  const stale = !!chat?.conversation && chat.conversation.source_key !== chat.source_key;
  const ready = ["completed", "completed_with_warnings"].includes(project.run.status);
  const model = state.model || (project.run.mode === "copilot" ? project.run.model : "auto") || "auto";
  const options = state.model ? state.modelOptions : {
    reasoning_effort: project.run.reasoning_effort ?? null,
    context_tier: project.run.context_tier ?? "default" as const,
  };
  const modelInfo = state.connection.models.find(item => item.id === model);
  const base = `/api/projects/${project.id}/chat`;
  useEffect(() => {
    if (followLatest.current && messageArea.current)
      messageArea.current.scrollTop = messageArea.current.scrollHeight;
  }, [messages.length, messages.at(-1)?.status, messages.at(-1)?.partial?.length]);
  const visible = state.view === "chat";
  // The chat reports the saved revision. When it is newer (the chat changed something,
  // here or in another tab), reload the comparison so every view shows it; a failed
  // reload is tried again and then reported.
  const savedRevision = chat?.revision ?? 0;
  useEffect(() => {
    if (savedRevision <= (project.revision ?? 1)) return;
    let stopped = false;
    let timer = 0;
    const attempt = (left: number) => void state.reloadProject().then(ok => {
      if (stopped || ok) return;
      if (left > 0) timer = window.setTimeout(() => attempt(left - 1), 2000);
      else setError("Der Vergleich wurde geändert, die Ansicht konnte aber nicht neu geladen werden. Bitte die Seite neu laden.");
    });
    attempt(5);
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [savedRevision, project.revision]);
  useEffect(() => {
    // "Im Chat besprechen" fills the question; the cursor waits at its end.
    const field = input.current;
    if (!visible || !field || field.disabled) return;
    field.focus();
    field.setSelectionRange(field.value.length, field.value.length);
  }, [visible]);
  useLayoutEffect(() => {
    // The input grows with its text up to the CSS max-height, then scrolls.
    // The chat also mounts while hidden; a hidden field measures 0, so it keeps
    // its natural height then and is measured again once the chat is shown.
    const field = input.current;
    if (!field) return;
    field.style.height = "auto";
    if (field.scrollHeight) field.style.height = `${field.scrollHeight}px`;
  }, [question, visible]);
  function editQuestion(text: string) {
    setQuestion(text);
    window.requestAnimationFrame(() => input.current?.focus());
  }

  async function refresh(id = selectedId) {
    const next = await api<ChatState>(base + (id ? `?conversation_id=${encodeURIComponent(id)}` : ""));
    setChat(next);
    return next;
  }
  useEffect(() => {
    const controller = new AbortController();
    api<ChatState>(base + (selectedId ? `?conversation_id=${encodeURIComponent(selectedId)}` : ""), { signal: controller.signal })
      .then(next => { if (!controller.signal.aborted) { setChat(next); setError(""); } })
      .catch(e => { if (!controller.signal.aborted) setError(e.message); });
    return () => controller.abort();
  }, [base, selectedId, project.revision, project.run.status]);
  useEffect(() => {
    if (!pending) return;
    const controller = new AbortController();
    let fetching = false;
    const timer = window.setInterval(async () => {
      if (fetching) return;
      fetching = true;
      try {
        const next = await api<ChatState>(base + `?conversation_id=${encodeURIComponent(pending.conversation_id)}`, { signal: controller.signal });
        if (!controller.signal.aborted) { setChat(next); setError(""); }
      } catch {
        if (!controller.signal.aborted) setError("Der Chatstatus konnte nicht geladen werden. Der Verlauf wird automatisch erneut abgefragt.");
      } finally { fetching = false; }
    }, 600);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [base, pending?.id]);

  async function send() {
    if (!question.trim() || !ready || pending || stale || posting) return;
    setPosting(true);
    setError("");
    const payload = { question: question.trim(), conversation_id: chat?.conversation?.id, model, ...options };
    const key = JSON.stringify(payload);
    const request = pendingRequest?.key === key ? pendingRequest : { key, id: crypto.randomUUID() };
    setPendingRequest(request);
    try {
      const message = await api<ChatMessage>(base + "/messages", {
        method: "POST", body: JSON.stringify({ ...payload, request_id: request.id }),
      });
      setSelectedId(message.conversation_id);
      followLatest.current = true;
      setQuestion("");
      setPendingRequest(null);
      await refresh(message.conversation_id);
    } catch (e) { setError(e instanceof Error ? e.message : "Die Frage konnte nicht gesendet werden."); }
    finally { setPosting(false); }
  }
  async function newChat() {
    setPosting(true); setError("");
    try {
      const next = await api<ChatState>(base + "/conversations", { method: "POST" });
      const nextId = next.conversation?.id ?? null;
      // A question typed before "Neuer Chat" moves along into the new chat.
      const carried = latestQuestion.current;
      if (carried.trim() && nextId !== selectedId) {
        updateSession(questionKey(nextId), carried);
        setQuestion("");
      }
      setChat(next); setSelectedId(nextId); setPendingRequest(null);
    } catch (e) { setError(e instanceof Error ? e.message : "Der Chat konnte nicht geöffnet werden."); }
    finally { setPosting(false); }
  }
  async function cancel() {
    if (!pending) return;
    setPosting(true);
    try {
      await api(base + `/messages/${pending.id}/cancel`, { method: "POST" });
      await refresh(pending.conversation_id);
    } catch (e) { setError(e instanceof Error ? e.message : "Die Antwort konnte nicht gestoppt werden."); }
    finally { setPosting(false); }
  }

  async function downloadAnswer(message: ChatMessage) {
    setExporting(message.id);
    setError("");
    try {
      const response = await fetch(`${base}/messages/${encodeURIComponent(message.id)}/pdf`);
      if (!response.ok) {
        let detail: unknown;
        try { detail = (await response.json()).detail; } catch { /* Non-JSON server error. */ }
        throw new Error(errorMessage(detail) ?? "Die PDF-Datei konnte nicht erstellt werden.");
      }
      const url = URL.createObjectURL(await response.blob());
      try {
        const link = document.createElement("a");
        link.href = url;
        link.download = "MAE-Chatantwort.pdf";
        document.body.append(link);
        link.click();
        link.remove();
      } finally {
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Die PDF-Datei konnte nicht erstellt werden.");
    } finally { setExporting(null); }
  }

  return (
    <section className="chat-panel" aria-label="Freier Analyse-Chat">
      <div className="chat-toolbar">
        <div><h2>{project.name}</h2><p>Prüfversion {chat?.conversation?.revision ?? project.revision ?? 1}</p></div>
        <div className="action-group">
          {!!chat?.conversations.length && <select aria-label="Gespeicherten Chat auswählen" value={chat.conversation?.id ?? ""} disabled={!!pending || posting}
            onChange={e => setSelectedId(e.target.value || null)}>
            {!chat.conversation && <option value="">Aktuelle Prüfversion · neuer Chat</option>}
            {chat.conversations.map((conversation, index) => <option key={conversation.id} value={conversation.id}>
              Chat {chat.conversations.length - index} · Version {conversation.revision} · {new Date(conversation.created_at).toLocaleString("de-DE")}
            </option>)}
          </select>}
          <button className="button secondary" disabled={!ready || !!pending || posting} onClick={() => void newChat()}><Plus size={16} /> Neuer Chat</button>
        </div>
      </div>
      {!ready && <div className="information-note"><BookOpen size={20} /><p>Der Chat ist nach Abschluss der Analyse verfügbar.</p></div>}
      {ready && project.is_demo && <p className="chat-notice">Beispieldaten. Chatantworten kommen von GitHub Copilot und nutzen dein Kontingent.</p>}
      {stale && <p className="chat-notice">Frühere Prüfversion. Öffne für aktuelle Daten einen neuen Chat.</p>}
      {error && <div className="error-banner" role="alert">{error}</div>}
      <div className="chat-messages" ref={messageArea} onScroll={() => { const area = messageArea.current; if (area) followLatest.current = area.scrollHeight - area.scrollTop - area.clientHeight < 100; }} role="log" aria-label="Chatverlauf" aria-live="polite">
        {!messages.length && <div className="chat-empty">
          <p>Frag alles zu diesem Vergleich. Der Chat kennt das gespeicherte Ergebnis und liest bei Bedarf in den Originaldokumenten nach. Auf deine Anweisung ändert er Bewertungen und Punkte direkt, etwa „Stell ref-11f3a9 bei Lieferant B auf Erfüllt“.</p>
          <div className="chat-starters">{starters.map(({ label, question }) => <button key={label} disabled={!ready || posting} onClick={() => editQuestion(question)}>{label}</button>)}</div>
        </div>}
        {messages.map(message => <div key={message.id} className="chat-turn">
          <article className="chat-question" aria-label="Deine Frage"><p>{message.question}</p></article>
          <article className="chat-answer"><div className="chat-answer-label"><strong>GitHub Copilot</strong><span>{message.model} · {effortLabel(message.reasoning_effort)}</span>
            {message.status === "completed" && !!message.answer && <button type="button" className="text-button chat-pdf" disabled={exporting !== null}
              onClick={() => void downloadAnswer(message)}><Download size={15} /> {exporting === message.id ? "PDF wird erstellt …" : "Als PDF herunterladen"}</button>}
          </div>
            {message.status === "running" ? <>
                {message.partial && <ChatAnswerText text={message.partial} streaming />}
                {(message.activity || !message.partial) && <p className="chat-working"><LoaderCircle className="spin" size={17} /> {message.activity ?? "Copilot antwortet …"}</p>}
              </>
              : message.status === "completed" ? <ChatAnswerText text={message.answer ?? ""} />
              : <p role="status">{message.error}</p>}
            {!!message.changes?.length && <div className="chat-changes" role="status">
              <strong><PencilLine size={15} aria-hidden="true" /> {message.changes.length === 1 ? "Geändert" : `${message.changes.length} Änderungen gespeichert`}</strong>
              <ul>{message.changes.map((change, index) => <li key={index}>{change.summary}{change.title ? ` · ${change.title}` : ""}</li>)}</ul>
            </div>}
            {message.citations.length > 0 && <details className="chat-citations"><summary><BookOpen size={16} /> {message.citations.length} {message.citations.length === 1 ? "Quelle" : "Quellen"}</summary>
              {message.citations.map((citation, index) => <div key={`${citation.source_id}-${index}`}><strong>[{index + 1}] {citation.label}</strong>{citation.quote && <blockquote>{citation.quote}</blockquote>}
                {citation.document_id && project.documents.some(doc => doc.id === citation.document_id) && <button className="text-button" onClick={() => {
                  const doc = project.documents.find(item => item.id === citation.document_id);
                  if (doc) setSource({ doc, page: citation.page_number ?? 1 });
                }}>Originalquelle öffnen</button>}
              </div>)}
            </details>}
            {(message.status === "failed" || message.status === "cancelled") && <button className="text-button" disabled={!!pending || stale} onClick={() => editQuestion(message.question)}>Frage erneut bearbeiten</button>}
          </article>
        </div>)}
      </div>
      <form className="chat-composer" onSubmit={event => { event.preventDefault(); void send(); }}>
        <div className="chat-input">
          <textarea id="analysis-chat-question" ref={input} aria-label="Frage an GitHub Copilot" value={question} maxLength={8000} rows={1}
            placeholder={ready ? "Frage zu diesem Vergleich stellen …" : "Der Chat ist nach Abschluss der Analyse verfügbar."}
            disabled={!ready || stale} onChange={event => setQuestion(event.target.value)}
            onKeyDown={event => {
              // Enter sends; Shift+Enter adds a line. Never send while an IME is composing.
              if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); void send(); }
            }} />
          <div className="chat-send-row"><button type="button" className="text-button" disabled={!!pending} onClick={() => state.setView("connection")}><Settings2 size={15} /> {modelInfo?.name ?? model} · {effortLabel(options.reasoning_effort)} · {contextLabel(modelInfo, options.context_tier)}</button>
            {pending ? <button type="button" className="chat-send" aria-label="Antwort stoppen" title="Antwort stoppen" disabled={posting} onClick={() => void cancel()}><Square size={15} fill="currentColor" /></button>
              : <button type="submit" className="chat-send" aria-label="Mit Copilot fragen" title="Mit Copilot fragen (Enter)" disabled={!ready || stale || !question.trim() || posting}>{posting ? <LoaderCircle size={18} className="spin" /> : <ArrowUp size={19} />}</button>}
          </div>
        </div>
        <p className="chat-hint">Enter sendet · Umschalt+Enter für neue Zeile · Copilot erhält das Vergleichsergebnis, deine Fragen und gelesene Dokumentabschnitte und ändert auf Anweisung Bewertungen und Punkte.</p>
      </form>
      {source && <DocumentDrawer key={`${source.doc.id}:${source.page}`} doc={source.doc} projectId={project.id} initialPage={source.page} onClose={() => setSource(null)} />}
    </section>
  );
}
