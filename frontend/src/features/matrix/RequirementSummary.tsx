import { useState } from "react";
import { Check, Copy, MessageSquare } from "lucide-react";
import type { Requirement } from "../../api/types";

/** The short reference the chat understands, with copy and "Im Chat besprechen". */
export function RequirementReference({ requirement, onDiscuss }: {
  requirement: Requirement;
  onDiscuss?: () => void;
}) {
  const [copied, setCopied] = useState(false);
  const reference = requirement.reference ?? requirement.id;
  return (
    <span className="requirement-ref">
      <code title={requirement.id}>{reference}</code>
      <button type="button" className="ref-action" title="Referenz kopieren" aria-label={`Referenz ${reference} kopieren`}
        onClick={(event) => {
          event.stopPropagation();
          void navigator.clipboard?.writeText(reference).then(() => {
            setCopied(true);
            window.setTimeout(() => setCopied(false), 1500);
          }).catch(() => {});
        }}>
        {copied ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
      </button>
      {onDiscuss && (
        <button type="button" className="ref-action" title="Im Chat besprechen" aria-label={`${reference} im Chat besprechen`}
          onClick={(event) => { event.stopPropagation(); onDiscuss(); }}>
          <MessageSquare size={13} aria-hidden="true" />
        </button>
      )}
    </span>
  );
}

/** Title first, then the requirement text, then reference, place and priority. */
export function RequirementSummary({ requirement, onDiscuss }: {
  requirement: Requirement;
  onDiscuss?: () => void;
}) {
  return (
    <>
      <strong className="requirement-title">{requirement.title}</strong>
      {requirement.text && requirement.text !== requirement.title && (
        <span className="requirement-preview">{requirement.text}</span>
      )}
      <small className="requirement-id">
        <RequirementReference requirement={requirement} onDiscuss={onDiscuss} />
        {requirement.source_label && <span>{requirement.source_label}</span>}
        {requirement.category && requirement.category !== "Allgemein" && <span>{requirement.category}</span>}
        <b>{requirement.priority}</b>
      </small>
    </>
  );
}
