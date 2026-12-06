import { ArrowLeftRight, Check, CircleHelp, CircleX, Clock3, Contrast, LoaderCircle } from "lucide-react";
import { labels, type Status } from "../../api/types";

const statusIcons = {
  fulfilled: Check,
  partial: Contrast,
  not_fulfilled: CircleX,
  not_evidenced: CircleHelp,
  contradictory: ArrowLeftRight,
};

export function statusLabel(status?: Status, running = false) {
  return status ? labels[status] : running ? "Wird geprüft" : "Ausstehend";
}

export function StatusBadge({ status, running = false, label }: {
  status?: Status;
  running?: boolean;
  label?: string;
}) {
  const Icon = status ? statusIcons[status] : running ? LoaderCircle : Clock3;
  return (
    <span className={`status-badge ${status ?? (running ? "active" : "pending")}`}>
      <Icon size={15} aria-hidden="true" className={!status && running ? "spin" : undefined} />
      {label ?? statusLabel(status, running)}
    </span>
  );
}
