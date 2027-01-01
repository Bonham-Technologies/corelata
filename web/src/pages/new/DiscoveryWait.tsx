import { DISCOVERY_STALLED, discoveryStalled, type useDiscovery } from "../../api/discoveries";
import { ErrorMessage } from "../../components/ErrorMessage";

/** Where a discovery that has nothing to show yet stands: it could not be read, waits, looks,
 * stopped answering or failed. Null once it has completed. `label` names the live region. */
export function discoveryWait(
  discovery: ReturnType<typeof useDiscovery>,
  { label, running, failed }: { label: string; running: string; failed: string },
) {
  const view = discovery.data;
  if (discovery.error) return <ErrorMessage error={discovery.error} />;
  if (view?.state === "completed") return null;
  if (view?.state === "failed") return <ErrorMessage error={new Error(view.error ?? failed)} />;
  const text = discoveryStalled(view)
    ? DISCOVERY_STALLED // polling has stopped (R-M16-2)
    : view?.state === "created"
      ? // queued behind reports, or no worker running: the server's start limit applies (R-M17-28)
        "Waiting for Corelata to start looking…"
      : running;
  // role="status" is a polite live region
  return (
    <p role="status" aria-label={label} className="muted">
      {text}
    </p>
  );
}
