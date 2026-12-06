import { Link } from "react-router";
import type { ReportEdits } from "../../api/types";

/** A check of a report the analyst edited after Corelata delivered it (CRL-168): what changed
 * against the delivered report, and the removed claims a key judgment rested on. Only the edited
 * and added sentences were checked anew; every other claim kept its evidence. */
export function EditsSummary({
  edits,
  deliveredRunId,
}: {
  edits: ReportEdits | undefined;
  deliveredRunId: string;
}) {
  const flagged = (edits?.removed_claims ?? []).filter((c) => c.key_judgment);
  return (
    <section aria-label="Analyst's edits" className="edits-summary">
      <p className="muted">
        The analyst's edit of a report{" "}
        <Link to={`/runs/${deliveredRunId}/review`}>Corelata delivered</Link>, checked again. Only
        the sentences the analyst changed were checked anew.
      </p>
      {edits ? (
        <p>
          {edits.unchanged} unchanged, {edits.edited} edited, {edits.added} added, {edits.removed}{" "}
          removed
        </p>
      ) : null}
      {flagged.length ? (
        <>
          <p>A key judgment rested on these removed claims:</p>
          <ul aria-label="Removed claims a key judgment rested on">
            {flagged.map((c) => (
              <li key={c.claim_id}>
                <span className="claim-id">{c.claim_id}</span> <span dir="auto">{c.text}</span>
              </li>
            ))}
          </ul>
        </>
      ) : null}
    </section>
  );
}
