import { Check, CircleHelp, LoaderCircle, TriangleAlert } from "lucide-react";
import { labels, type Status } from "../types";
export function StatusBadge({
  status,
  running = false,
}: {
  status?: Status;
  running?: boolean;
}) {
  if (!status)
    return (
      <span className={"pending-status " + (running ? "evaluating" : "")}>
        {running ? <LoaderCircle size={13} className="spin" /> : <span />}
        {running ? "Wird geprüft" : "Ausstehend"}
      </span>
    );
  return (
    <span className={"status-badge " + status}>
      {status === "fulfilled" ? (
        <Check size={13} />
      ) : status === "not_evidenced" ? (
        <CircleHelp size={13} />
      ) : (
        <TriangleAlert size={13} />
      )}{" "}
      {labels[status]}
    </span>
  );
}
