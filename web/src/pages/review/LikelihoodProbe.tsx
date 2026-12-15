import type { LikelihoodProbe } from "../../api/types";

type Judgment = LikelihoodProbe["judgments"][number];

/** The terms a key judgment was re-estimated as, and how many calls failed (CRL-146). */
export function describeSamples(judgment: Judgment): string {
  const terms = judgment.samples.length ? judgment.samples.join(", ") : "no estimate";
  const failed = judgment.errors?.length ?? 0;
  if (!failed) return terms;
  return `${terms} (${failed} call${failed === 1 ? "" : "s"} failed)`;
}

/** How stable each key judgment's likelihood term is when the auditor's model re-estimates it
 * from the judgment, its term masked, and its cited passages alone (CRL-146). Advisory: it is no
 * finding. Nothing when the run did not probe. */
export function LikelihoodProbeTable({ probe }: { probe: LikelihoodProbe | null | undefined }) {
  if (!probe) return null;
  return (
    <>
      <h3>Likelihood stability</h3>
      <p className="muted">
        Advisory: each key judgment was re-estimated {probe.samples} time
        {probe.samples === 1 ? "" : "s"} by {probe.model} from its cited passages alone, with its
        likelihood term hidden. A judgment is flagged when the terms lie more than one step of the
        likelihood scale apart.
      </p>
      {probe.judgments.length ? (
        <table aria-label="Likelihood stability">
          <thead>
            <tr>
              <th scope="col">Key judgment</th>
              <th scope="col">Writer&apos;s term</th>
              <th scope="col">Re-estimated</th>
              <th scope="col">Result</th>
            </tr>
          </thead>
          <tbody>
            {probe.judgments.map((j) => (
              <tr key={j.key_judgment}>
                <th scope="row" dir="auto">
                  {j.key_judgment}. {j.masked_text}
                </th>
                <td>{j.writer_term}</td>
                <td>{describeSamples(j)}</td>
                <td>{j.flagged ? <strong>Flagged</strong> : "Stable"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <p className="muted">No key judgment had a likelihood term and cited passages.</p>
      )}
    </>
  );
}
