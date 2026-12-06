export function OutdatedScores({ reasons, onStart, disabled }: {
  reasons?: string[];
  onStart: () => void;
  disabled: boolean;
}) {
  if (!reasons?.length) return null;
  return <div className="information-note action-group" role="status">
    <details>
      <summary><strong>Punkte veraltet</strong></summary>
      <ul className="decision-warnings">{reasons.map(reason => <li key={reason}>{reason}</li>)}</ul>
    </details>
    <button type="button" className="text-button" disabled={disabled} onClick={onStart}>Punkte neu berechnen</button>
  </div>;
}
