import { useId } from "react";
import type { ClaimVerification, ReportJson } from "../../api/types";
import { SUPPORT } from "../../lib/words";

/** CRL-145: the verifier's verdicts by claim id; empty for a run made without a verifier. */
export function verdictsByClaim(report: ReportJson | undefined): Map<string, ClaimVerification> {
  return new Map((report?.metadata.verifications ?? []).map((v) => [v.claim_id, v]));
}

/** A claim the verifier found partly or not supported: what the filter lists. */
export function doubtful(verification: ClaimVerification | undefined): boolean {
  return verification !== undefined && verification.verdict !== "supported";
}

/** The Claims tab's filter (CRL-145): with it on, the list shows only the claims the verifier
 * found partly or not supported. Shown only when the report has verdicts. */
export function SupportFilter({
  on,
  count,
  onChange,
}: {
  on: boolean;
  count: number;
  onChange: (on: boolean) => void;
}) {
  const id = useId();
  return (
    <div className="support-filter">
      <input id={id} type="checkbox" checked={on} onChange={(e) => onChange(e.target.checked)} />
      <label htmlFor={id}>Only claims not fully supported ({count})</label>
    </div>
  );
}

/** The selected claim's verdict and the verifier's reason, under its evidence heading. */
export function SupportNote({ verification }: { verification: ClaimVerification | undefined }) {
  if (verification === undefined) return null;
  return (
    <p className="support-note" data-verdict={verification.verdict}>
      <strong>{SUPPORT[verification.verdict]}</strong> by its passages, the verifier says:{" "}
      <span dir="auto">{verification.reason}</span>
    </p>
  );
}
