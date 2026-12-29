import { useEffect, useRef } from "react";
import { useSearchParams } from "react-router";
import { useDiscovery, useStartDiscovery } from "../../api/discoveries";
import { ErrorMessage } from "../../components/ErrorMessage";
import { SourceChanges } from "../../components/SourceChanges";
import { useUpdateSearchParams } from "../../lib/searchParams";
import { CHECK_PARAM } from "../../lib/startFrom";
import { discoveryWait } from "./DiscoveryWait";

/** "What does this change?" (CRL-317): checks the chosen sources against the project's accepted
 * reports. It starts no report. The check lives in the URL, as Suggest value's does, so a reload
 * reads it again. The page shows this only when the project can be checked. */
export function ChangeCheck({ projectId, sourceIds }: { projectId: string; sourceIds: string[] }) {
  const start = useStartDiscovery();
  const [params] = useSearchParams();
  const update = useUpdateSearchParams();
  const checkId = params.get(CHECK_PARAM);
  const heading = useRef<HTMLHeadingElement>(null);
  const focusHeading = useRef(false);

  function setCheckId(value: string | null) {
    update(
      (now) => {
        if (value) now.set(CHECK_PARAM, value);
        else now.delete(CHECK_PARAM);
        return now;
      },
      { replace: true },
    );
  }

  // The button disables while the check starts; its heading takes focus when it appears, not
  // when a reload reads a check from the URL.
  useEffect(() => {
    if (focusHeading.current && checkId && heading.current) {
      focusHeading.current = false;
      heading.current.focus();
    }
  }, [checkId]);

  function check() {
    setCheckId(null);
    start.mutate(
      { project_id: projectId, source_ids: sourceIds, kind: "changes" },
      {
        onSuccess: (view) => {
          focusHeading.current = true;
          setCheckId(view.discovery_id);
        },
      },
    );
  }

  return (
    <section aria-label="Accepted reports" className="card">
      <h2>Accepted reports</h2>
      <p className="muted">
        Select only the new sources above, then see which key judgments of this project&apos;s
        accepted reports they support or contradict. No report is started or changed.
      </p>
      <div className="row">
        <button type="button" onClick={check} disabled={sourceIds.length === 0 || start.isPending}>
          What does this change?
        </button>
        {sourceIds.length === 0 ? (
          <span className="muted">Select at least one source to check.</span>
        ) : null}
      </div>
      {start.error ? <ErrorMessage error={start.error} /> : null}
      {checkId ? (
        <>
          <h2 ref={heading} tabIndex={-1}>
            What these sources change
          </h2>
          <Result projectId={projectId} checkId={checkId} />
        </>
      ) : null}
    </section>
  );
}

function Result({ projectId, checkId }: { projectId: string; checkId: string }) {
  const discovery = useDiscovery(checkId);
  const wait = discoveryWait(discovery, {
    label: "What these sources change",
    running: "Checking the selected sources against the accepted reports…",
    failed: "The sources could not be checked.",
  });
  if (wait) return wait;
  const view = discovery.data!;
  return (
    <SourceChanges
      reports={view.reports ?? []}
      findings={view.changes ?? []}
      projectId={projectId}
      checkId={checkId}
      linked
    />
  );
}
