import { useEffect, useRef, useState } from "react";
import { ArrowUp, BookOpen, LoaderCircle, MessageSquare, Plus, Settings2, Square } from "lucide-react";
import { api } from "../api";
import { updateSession, useSessionState } from "../sessionState";
import type { ChatMessage, ChatState } from "../chatTypes";
import { ChatAnswerText } from "../components/ChatAnswerText";
import { DocumentDrawer } from "../components/DocumentDrawer";
import type { ComparisonController } from "../hooks/useComparison";
import { contextLabel, effortLabel } from "../modelOptions";
import type { Doc, Project } from "../types";

const starters = [
  "Welche wesentlichen Unterschiede gibt es zwischen den Angeboten?",
  "Welche offenen Punkte sollten wir mit den Lieferanten klären?",
  "Erkläre mir die kritischsten Abweichungen mit Quellen.",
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
  const [source, setSource] = useState<{ doc: Doc; page: number } | null>(null);
  const [pendingRequest, setPendingRequest] = useSessionState<{ key: string; id: string } | null>(`chat:${project.id}:request`, null);
  const messageArea = useRef<HTMLDivElement | null>(null);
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
  }, [messages.length, messages.at(-1)?.status]);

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
    }, 1000);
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

  return (
    <section className="chat-panel" aria-label="Freier Analyse-Chat">
      <div className="chat-toolbar">
        <div><h2><MessageSquare size={21} /> Analyse-Chat</h2><p>{project.name} · Prüfversion {chat?.conversation?.revision ?? project.revision ?? 1}</p></div>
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
      {!ready && <div className="information-note"><BookOpen size={20} /><p>Schließe zuerst die Analyse ab. Danach kannst du hier frei über die Ergebnisse, Anforderungen und Angebote sprechen.</p></div>}
      {ready && project.is_demo && <p className="chat-notice">Dieser Vergleich enthält fiktive Beispielbewertungen. Der Chat liefert echte Antworten über GitHub Copilot und nutzt dein Kontingent.</p>}
      {stale && <p className="chat-notice">Dieser Verlauf gehört zu einer früheren Prüfversion. Öffne einen neuen Chat, um die aktuellen Daten zu besprechen.</p>}
      {error && <div className="error-banner" role="alert">{error}</div>}
      <div className="chat-messages" ref={messageArea} onScroll={() => { const area = messageArea.current; if (area) followLatest.current = area.scrollHeight - area.scrollTop - area.clientHeight < 100; }} role="log" aria-label="Chatverlauf" aria-live="polite">
        {!messages.length && <div className="chat-empty"><MessageSquare size={34} /><h3>Was möchtest du über den Vergleich wissen?</h3>
          <p>Frage frei nach Unterschieden, Belegen oder offenen Punkten. Die Antworten verändern keine gespeicherten Bewertungen.</p>
          <div className="chat-starters">{starters.map(text => <button key={text} disabled={!ready || posting} onClick={() => setQuestion(text)}>{text}</button>)}</div>
        </div>}
        {messages.map(message => <div key={message.id} className="chat-turn">
          <article className="chat-question"><strong>Du</strong><p>{message.question}</p></article>
          <article className="chat-answer"><div className="chat-answer-label"><strong>GitHub Copilot</strong><span>{message.model} · {effortLabel(message.reasoning_effort)}</span></div>
            {message.status === "running" ? <p className="chat-working"><LoaderCircle className="spin" size={17} /> Copilot prüft die Vergleichsdaten und formuliert die Antwort …</p>
              : message.status === "completed" ? <ChatAnswerText text={message.answer ?? ""} />
              : <p role="status">{message.error}</p>}
            {message.citations.length > 0 && <details className="chat-citations"><summary><BookOpen size={16} /> {message.citations.length} Quellen prüfen</summary>
              {message.citations.map((citation, index) => <div key={`${citation.source_id}-${index}`}><strong>[{index + 1}] {citation.label}</strong><blockquote>{citation.quote}</blockquote>
                {citation.document_id && project.documents.some(doc => doc.id === citation.document_id) && <button className="text-button" onClick={() => {
                  const doc = project.documents.find(item => item.id === citation.document_id);
                  if (doc) setSource({ doc, page: citation.page_number ?? 1 });
                }}>Originalquelle öffnen</button>}
              </div>)}
            </details>}
            {(message.status === "failed" || message.status === "cancelled") && <button className="text-button" disabled={!!pending || stale} onClick={() => setQuestion(message.question)}>Frage erneut bearbeiten</button>}
          </article>
        </div>)}
      </div>
      <form className="chat-composer" onSubmit={event => { event.preventDefault(); void send(); }}>
        <label className="field-label" htmlFor="analysis-chat-question">Deine Frage zur Analyse</label>
        <textarea id="analysis-chat-question" value={question} maxLength={8000} rows={3}
          placeholder="Zum Beispiel: Warum wurde das Angebot von Lieferant A bei der Taktzeit nur teilweise erfüllt bewertet?"
          disabled={!ready || stale} onChange={event => setQuestion(event.target.value)}
          onKeyDown={event => { if ((event.ctrlKey || event.metaKey) && event.key === "Enter") { event.preventDefault(); void send(); } }} />
        <div className="chat-send-row"><button type="button" className="text-button" disabled={!!pending} onClick={() => state.setView("connection")}><Settings2 size={15} /> {modelInfo?.name ?? model} · {effortLabel(options.reasoning_effort)} · {contextLabel(modelInfo, options.context_tier)}</button>
          {pending ? <button type="button" className="button secondary" disabled={posting} onClick={() => void cancel()}><Square size={15} /> Antwort stoppen</button>
            : <button type="submit" className="button primary" disabled={!ready || stale || !question.trim() || posting}>{posting ? <LoaderCircle size={17} className="spin" /> : <ArrowUp size={17} />} Mit Copilot fragen</button>}
        </div>
        <p className="field-hint">Mit Senden gehen deine Frage, der Chatverlauf und passende Daten dieses Vergleichs an GitHub Copilot. Antworten fachlich prüfen. Strg + Enter sendet; Enter fügt einen Absatz ein.</p>
      </form>
      {source && <DocumentDrawer key={`${source.doc.id}:${source.page}`} doc={source.doc} projectId={project.id} initialPage={source.page} onClose={() => setSource(null)} />}
    </section>
  );
}
