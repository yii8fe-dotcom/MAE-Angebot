import type { ContextTier } from "./types";

export type ChatCitation = {
  source_id: string;
  label: string;
  quote: string;
  document_id: string | null;
  section_id: string | null;
  page_number: number | null;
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
