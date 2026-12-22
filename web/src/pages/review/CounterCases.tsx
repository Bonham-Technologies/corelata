import type { Challenge, SourceSummary } from "../../api/types";

type Judgment = Challenge["judgments"][number];

const HEADING = "Counter-cases to the key judgments";

function CounterCase({ judgment }: { judgment: Judgment }) {
  if (judgment.error) return <>No counter-case: the call failed ({judgment.error}).</>;
  if (!judgment.counter_case) return <>The model found no counter-case in the passages it read.</>;
  return <span dir="auto">{judgment.counter_case}</span>;
}

/** The words a counter-case quotes, each with its source's name and ref; the ref alone for a
 * source the trace does not name. */
function Quotes({ quotes, sources }: { quotes: Judgment["quotes"]; sources: SourceSummary[] }) {
  if (!quotes?.length) return null;
  return (
    <ul>
      {quotes.map((q, i) => {
        const name = sources.find((s) => s.id === q.ref.split("/")[0])?.name;
        return (
          <li key={i}>
            <span dir="auto">“{q.text}”</span>{" "}
            <span className="muted">
              {name ? (
                <>
                  <span dir="auto">{name}</span> ·{" "}
                </>
              ) : null}
              <code>{q.ref}</code>
            </span>
          </li>
        );
      })}
    </ul>
  );
}

/** The challenger's counter-case to each key judgment (CRL-280). Advisory: it is no finding.
 * Nothing when the run had no challenger. */
export function CounterCases({
  challenge,
  sources,
}: {
  challenge: Challenge | null | undefined;
  sources: SourceSummary[];
}) {
  if (!challenge) return null;
  return (
    <>
      <h3>{HEADING}</h3>
      <p className="muted">
        Advisory: {challenge.model} argued against each key judgment from the run&apos;s own
        passages. This is a model&apos;s argument and not part of the assessment.
      </p>
      {challenge.judgments.length ? (
        <table aria-label={HEADING}>
          <thead>
            <tr>
              <th scope="col">Key judgment</th>
              <th scope="col">Counter-case</th>
              <th scope="col">Passages quoted</th>
            </tr>
          </thead>
          <tbody>
            {challenge.judgments.map((j) => (
              <tr key={j.key_judgment}>
                <th scope="row" dir="auto">
                  {j.key_judgment}. {j.judgment}
                </th>
                <td>
                  <CounterCase judgment={j} />
                </td>
                <td>
                  <Quotes quotes={j.quotes} sources={sources} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <p className="muted">The report has no key judgment.</p>
      )}
    </>
  );
}
