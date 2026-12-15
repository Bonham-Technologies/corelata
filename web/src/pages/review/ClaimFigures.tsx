import type { FigureCheck, ReportJson } from "../../api/types";

/** CRL-212: each claim's figures its cited evidence does not give, by claim id; empty for a
 * report with none, or from before the check. */
export function figuresByClaim(report: ReportJson | undefined): Map<string, FigureCheck> {
  return new Map((report?.metadata.figures ?? []).map((f) => [f.claim_id, f]));
}

/** The claim's figures split four ways: not in its evidence, estimates of a judgment, an
 * assumption's own (CRL-221), and worked out from its evidence. Only the first are a problem;
 * the others are worded softly. */
export function figureKinds(check: FigureCheck) {
  const derived = new Set(check.derived_values ?? []);
  const rest = check.unmatched_values.filter((v) => !derived.has(v));
  const soft = check.judgment === true || check.assumption === true;
  return {
    missing: soft ? [] : rest,
    estimated: check.judgment ? rest : [],
    assumed: check.assumption && !check.judgment ? rest : [],
    derived: check.unmatched_values.filter((v) => derived.has(v)),
  };
}

/** The claim row's note: "Figure not in cited evidence" when a figure is, else a softer one. */
export function figureMeta(check: FigureCheck | undefined): string | null {
  if (check === undefined) return null;
  return figureKinds(check).missing.length > 0
    ? "Figure not in cited evidence"
    : "Figure not stated in cited evidence";
}

/** The selected claim's figures that its cited evidence does not give, under its evidence. */
export function FigureNote({ check }: { check: FigureCheck | undefined }) {
  if (check === undefined) return null;
  const { missing, estimated, assumed, derived } = figureKinds(check);
  const lines: [string, string, string[]][] = [
    ["missing", "Figure not in cited evidence", missing],
    ["estimated", "Figure not stated in cited evidence (the claim is a judgment)", estimated],
    ["assumed", "Figure not stated in cited evidence (the claim is an assumption)", assumed],
    ["derived", "Figure appears worked out from cited evidence", derived],
  ];
  return (
    <ul aria-label="Figures not in the evidence" className="figure-note">
      {lines
        .filter(([, , values]) => values.length > 0)
        .map(([kind, label, values]) => (
          <li key={kind} data-kind={kind}>
            <strong>{label}:</strong> <span dir="auto">{values.join(", ")}</span>
          </li>
        ))}
    </ul>
  );
}
