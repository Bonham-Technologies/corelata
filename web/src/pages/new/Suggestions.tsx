import { useDiscovery } from "../../api/discoveries";
import { plural } from "../../lib/words";
import { discoveryWait } from "./DiscoveryWait";

export function Suggestions({
  discoveryId,
  onPick,
}: {
  discoveryId: string;
  onPick: (text: string) => void;
}) {
  const discovery = useDiscovery(discoveryId);
  const wait = discoveryWait(discovery, {
    label: "Suggestions",
    running: "Looking for value in the selected sources…",
    failed: "No suggestions could be made.",
  });
  if (wait) return wait;
  const candidates = discovery.data?.candidates ?? [];
  if (candidates.length === 0)
    return <p className="muted">No value statement was found in these sources.</p>;
  return (
    <ul aria-label="Suggested value statements" className="suggestions">
      {candidates.map((c, i) => {
        const evidenceCount = (c.evidence ?? []).length;
        return (
          <li key={i}>
            <p dir="auto">
              <strong>{c.text}</strong>
            </p>
            <p className="muted">
              For <span dir="auto">{c.audience}</span> · {plural(evidenceCount, "passage")}
            </p>
            {c.confidence_note ? <p className="muted">{c.confidence_note}</p> : null}
            <button type="button" onClick={() => onPick(c.text)}>
              Use this statement
            </button>
          </li>
        );
      })}
    </ul>
  );
}
