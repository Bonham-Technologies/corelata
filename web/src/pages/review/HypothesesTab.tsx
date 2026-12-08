import type { HypothesisEvidence, ReportAlternative, ReportJson } from "../../api/types";

/** How a claim bears on a hypothesis, as the matrix's cell says it in words (never colour only). */
type Bearing = "consistent" | "inconsistent" | "none";

const BEARING: Record<Bearing, string> = {
  consistent: "Consistent",
  inconsistent: "Inconsistent",
  none: "Not assessed",
};

type Column = { key: string; label: string; text: string; flagged: boolean } & HypothesisEvidence;

/** The report has the hypotheses-by-evidence matrix (CRL-149): the pack's template listed
 * `hypotheses_matrix`, so the writer weighed the main judgment and each alternative against the
 * claims. A report without it (every report before, and every pack without the section) shows no
 * Hypotheses tab. */
export function hasHypothesesMatrix(report: ReportJson | undefined): boolean {
  if (!report) return false;
  return (
    report.main_judgment_evidence !== undefined ||
    (report.alternatives ?? []).some(
      (a) =>
        (a.consistent ?? []).length > 0 ||
        (a.inconsistent ?? []).length > 0 ||
        a.no_discriminating_evidence === true,
    )
  );
}

function alternativeColumn(alt: ReportAlternative, i: number): Column {
  return {
    key: `alt-${i}`,
    label: `Alternative ${i + 1}`,
    text: alt.hypothesis,
    flagged: alt.no_discriminating_evidence === true,
    consistent: alt.consistent ?? [],
    inconsistent: alt.inconsistent ?? [],
  };
}

function columns(report: ReportJson): Column[] {
  const main = report.main_judgment_evidence ?? { consistent: [], inconsistent: [] };
  return [
    {
      key: "main",
      label: "Main judgment",
      text: report.key_judgments?.[0]?.text ?? "",
      flagged: false,
      ...main,
    },
    ...(report.alternatives ?? []).map(alternativeColumn),
  ];
}

function bearing(column: Column, claimId: string): Bearing {
  if (column.inconsistent.includes(claimId)) return "inconsistent";
  if (column.consistent.includes(claimId)) return "consistent";
  return "none";
}

/** The Hypotheses tab (CRL-149): one row per claim and one column per hypothesis, the main
 * judgment first and then each alternative, each cell saying whether the claim is consistent
 * with the hypothesis, inconsistent with it or not assessed. An alternative the writer found no
 * evidence to tell apart from the main judgment says so in its heading. A claim's id opens it in
 * the Claims tab. */
export function HypothesesTab({
  report,
  onSelectClaim,
}: {
  report: ReportJson;
  onSelectClaim: (claimId: string) => void;
}) {
  const cols = columns(report);
  return (
    <div className="hypotheses">
      <p className="muted">
        How each claim bears on the main judgment and on each alternative, as the writer weighed
        them. An alternative with no inconsistent claim was not told apart from the main judgment.
      </p>
      <div
        className="matrix-scroll"
        role="region"
        aria-label="Hypotheses matrix, scrollable"
        tabIndex={0}
      >
        <table aria-label="Hypotheses by evidence">
          <thead>
            <tr>
              <th scope="col">Claim</th>
              {cols.map((col) => (
                <th scope="col" key={col.key}>
                  <span className="matrix-label">{col.label}</span>
                  {col.text ? <span dir="auto"> {col.text}</span> : null}
                  {col.flagged ? (
                    <span className="matrix-flag muted"> No discriminating evidence</span>
                  ) : null}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {report.claims.map((c) => (
              <tr key={c.id}>
                <th scope="row">
                  <button
                    type="button"
                    className="link claim-id"
                    aria-label={`Claim ${c.id}: show its evidence`}
                    onClick={() => onSelectClaim(c.id)}
                  >
                    {c.id}
                  </button>{" "}
                  <span dir="auto">{c.text}</span>
                </th>
                {cols.map((col) => {
                  const b = bearing(col, c.id);
                  return (
                    <td key={col.key} className={`bearing bearing-${b}`}>
                      {BEARING[b]}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
