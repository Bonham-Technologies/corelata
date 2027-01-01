import type { FigureCheck, ReportJson } from "../../api/types";

/** CRL-212: each claim's figures its cited evidence does not give, by claim id; empty for a
 * report with none, or from before the check. */
export function figuresByClaim(report: ReportJson | undefined): Map<string, FigureCheck> {
  return new Map((report?.metadata.figures ?? []).map((f) => [f.claim_id, f]));
}

/** The claim's figures split five ways: not in its evidence, in a passage it quotes but outside
 * the quoted words (CRL-326, whatever the claim's kind), estimates of a judgment, an assumption's
 * own (CRL-221), and worked out from its evidence. */
export function figureKinds(check: FigureCheck) {
  const derived = new Set(check.derived_values ?? []);
  const outside = new Set(check.unquoted_values ?? []);
  const rest = check.unmatched_values.filter((v) => !derived.has(v) && !outside.has(v));
  const soft = check.judgment === true || check.assumption === true;
  return {
    missing: soft ? [] : rest,
    unquoted: check.unmatched_values.filter((v) => outside.has(v)),
    estimated: check.judgment ? rest : [],
    assumed: check.assumption && !check.judgment ? rest : [],
    derived: check.unmatched_values.filter((v) => derived.has(v)),
  };
}

/** The claim row's note: "Figure not in cited evidence" when a figure is, else that one is only
 * outside the quoted words, else a softer one. */
export function figureMeta(check: FigureCheck | undefined): string | null {
  if (check === undefined) return null;
  const { missing, unquoted } = figureKinds(check);
  if (missing.length > 0) return "Figure not in cited evidence";
  return unquoted.length > 0
    ? "Figure outside the quoted words"
    : "Figure not stated in cited evidence";
}

/** The selected claim's figures that its evidence, as quoted, does not give, under that
 * evidence. */
export function FigureNote({ check }: { check: FigureCheck | undefined }) {
  if (check === undefined) return null;
  const { missing, unquoted, estimated, assumed, derived } = figureKinds(check);
  const lines: [string, string, string[]][] = [
    ["missing", "Figure not in cited evidence", missing],
    ["unquoted", "Figure outside the quoted words", unquoted],
    ["estimated", "Figure not stated in cited evidence (the claim is a judgment)", estimated],
    ["assumed", "Figure not stated in cited evidence (the claim is an assumption)", assumed],
    ["derived", "Figure appears worked out from cited evidence", derived],
  ];
  return (
    <ul aria-label="Figure check" className="figure-note">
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
