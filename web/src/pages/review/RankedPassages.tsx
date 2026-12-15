import type { RankingSummary, SourceSummary } from "../../api/types";

type RankedUnit = RankingSummary["gate_units"][number];

/** A score as the ranker gave it, to at most four decimals. */
export function formatScore(score: number): string {
  return String(Number(score.toFixed(4)));
}

/** Who chose the passages the models read in full (CRL-171): the ranker's model, or the lexical
 * weighting a run fell back to when the ranker failed. */
export function rankingHeading(ranking: RankingSummary): string {
  return ranking.method === "ranker"
    ? `Passages chosen by ${ranking.model}`
    : "Passages chosen by lexical weighting";
}

/** What a ranked passage is (CRL-233): its first line, then its source's name and its ref. A
 * passage whose unit or source the trace cannot name shows its ref alone. */
function PassageCell({ unit, sources }: { unit: RankedUnit; sources: SourceSummary[] }) {
  const sourceId = unit.ref.split("/")[0];
  const name = sources.find((s) => s.id === sourceId)?.name;
  if (!unit.first_line && !name) return <code>{unit.ref}</code>;
  return (
    <>
      {unit.first_line ? (
        <span className="ranked-line" dir="auto">
          {unit.first_line}
        </span>
      ) : null}
      <span className="muted ranked-ref">
        {name ? (
          <>
            <span dir="auto">{name}</span> ·{" "}
          </>
        ) : null}
        <code>{unit.ref}</code>
      </span>
    </>
  );
}

function Rows({
  step,
  units,
  sources,
}: {
  step: string;
  units: RankedUnit[];
  sources: SourceSummary[];
}) {
  return units.map((u) => (
    <tr key={`${step}-${u.ref}`}>
      <td>{step}</td>
      <td>{u.rank}</td>
      <td>
        <PassageCell unit={u} sources={sources} />
      </td>
      <td>{formatScore(u.score)}</td>
    </tr>
  ));
}

/** The passages the gate and the writer read in full by the ranker's scores, each with its rank
 * and score (CRL-171), its first line and its source (CRL-233). Nothing when the run had no
 * ranker. */
export function RankedPassages({
  ranking,
  sources = [],
}: {
  ranking: RankingSummary | null | undefined;
  sources?: SourceSummary[];
}) {
  if (!ranking) return null;
  const heading = rankingHeading(ranking);
  const none = !ranking.gate_units.length && !ranking.writer_units.length;
  return (
    <>
      <h3>{heading}</h3>
      <p className="muted">
        {ranking.method === "ranker"
          ? `${ranking.model} (${ranking.kind}) scored the run's ${ranking.units} passages against the value statement; the highest were read in full.`
          : `The ranker ${ranking.model} failed (${ranking.error ?? "no reason given"}), so the run's ${ranking.units} passages were scored by the words they share with the value statement.`}
        {ranking.writer_units.length
          ? " The writer read a digested source's best passages in full beside its digest."
          : ""}
      </p>
      {none ? (
        <p className="muted">No passage was read in full by score.</p>
      ) : (
        <table aria-label={heading}>
          <thead>
            <tr>
              <th scope="col">Read by</th>
              <th scope="col">Rank</th>
              <th scope="col">Passage</th>
              <th scope="col">Score</th>
            </tr>
          </thead>
          <tbody>
            <Rows
              step="Checking the value statement"
              units={ranking.gate_units}
              sources={sources}
            />
            <Rows step="Drafting" units={ranking.writer_units} sources={sources} />
          </tbody>
        </table>
      )}
    </>
  );
}
