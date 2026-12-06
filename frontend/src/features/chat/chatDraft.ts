import { readSession, updateSession } from "../../shared/sessionState";
import type { Requirement, Supplier } from "../../api/types";

/** What "Im Chat besprechen" writes into the question field. */
export function chatTopic(requirement: Requirement, supplier?: Supplier, suppliers: Supplier[] = []) {
  const reference = requirement.reference ?? requirement.id;
  // Two offers can carry the same supplier name; the ID keeps the change unambiguous.
  const name = (value: string) => value.trim().toLowerCase();
  const twin = supplier && suppliers.some(other => other.id !== supplier.id && name(other.name) === name(supplier.name));
  const who = supplier ? ` bei ${supplier.name}${twin ? ` (supplier_id ${supplier.id})` : ""}` : "";
  return `${reference} „${requirement.title}“${who}: `;
}

/** Add a topic to the question draft of the chat that is open for this comparison. */
export function discussInChat(projectId: string, topic: string) {
  const selected = readSession<string | null>(`chat:${projectId}:selected`, null);
  const key = `chat:${projectId}:${selected ?? "current"}:question`;
  const draft = readSession(key, "");
  updateSession(key, draft.trim() ? `${draft.trimEnd()}\n${topic}` : topic);
}
