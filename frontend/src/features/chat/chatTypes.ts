import type { ContextTier } from "../../api/types";

export type ChatCitation = {
  source_id: string;
  label: string;
  quote: string;
  document_id: string | null;
  section_id: string | null;
  page_number: number | null;
};
/** A change the chat saved on the user's instruction (change_analysis). */
export type ChatChange = {
  kind: "result" | "score";
  summary: string;
  supplier: string;
  supplier_id: string;
  requirement_id?: string;
  reference?: string;
  title?: string;
  criterion_id?: string;
  criterion?: string;
  before: Record<string, unknown> | null;
  after: Record<string, unknown>;
};
export type ChatMessage = {
  id: string;
  conversation_id: string;
  question: string;
  answer: string | null;
  citations: ChatCitation[];
  status: "running" | "completed" | "failed" | "cancelled";
  model: string;
  reasoning_effort: string | null;
  context_tier: ContextTier;
  created_at: string;
  error: string | null;
  // Saved changes; they stay saved even if the answer itself failed.
  changes?: ChatChange[];
  // Only while running: the answer written so far and what Copilot is doing.
  partial?: string | null;
  activity?: string | null;
};
export type Conversation = {
  id: string;
  source_key: string;
  revision: number;
  created_at: string;
  messages: ChatMessage[];
};
export type ChatState = {
  source_key: string;
  revision: number;
  ready: boolean;
  is_demo: boolean;
  conversations: Omit<Conversation, "messages">[];
  conversation: Conversation | null;
};
