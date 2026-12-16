import { useId, useState } from "react";
import { ApiError } from "../../api/client";
import { type PassageList, useSourcePassages } from "../../api/reports";
import type { CoverageCounts, PassageView, SourceSummary } from "../../api/types";
import { ErrorMessage } from "../../components/ErrorMessage";
import { Loading } from "../../components/Loading";
import { plural } from "../../lib/words";
import { formatScore } from "./RankedPassages";

/** "4 of 20 passages cited" (CRL-213): the passages counted leave out the hidden ones and the
 * uncited ones that read as instructions to an AI. */
export function coverageText(c: CoverageCounts): string {
  return `${c.cited} of ${plural(c.passages, "passage")} cited`;
}

/** Why no model read a passage in full. */
const WHY: Record<NonNullable<PassageView["why"]>, string> = {
  summarised: "known only from its source's summary",
  withheld: "left out for length",
};

const ORDER: Record<CoverageCounts["ordered_by"], string> = {
  ranker: "Highest score against the value statement first.",
  lexical:
    "Highest score by the words they share with the value statement first (the ranking model was unavailable).",
  document: "In the order of the source.",
};

/** The sources the report cites no passage of, called out at the top of the tab (CRL-213). A
 * source with no passage a claim could rest on (every one hidden, or read as an instruction to
 * an AI) is named too, and says so. Nothing when every source is cited. */
export function UncitedSources({
  coverage,
  sources,
}: {
  coverage: CoverageCounts[];
  sources: SourceSummary[];
}) {
  const uncited = coverage.filter((c) => c.cited === 0);
  if (!uncited.length) return null;
  const name = (id: string) => sources.find((s) => s.id === id)?.name ?? id;
  return (
    <div className="notice coverage-notice" role="note" aria-label="Sources not cited">
      <p>
        <strong>
          The report cites no passage of {uncited.length === 1 ? "this source" : "these sources"}:
        </strong>
      </p>
      <ul>
        {uncited.map((c) => (
          <li key={c.source_id}>
            <span dir="auto">{name(c.source_id)}</span>{" "}
            <span className="muted">({c.source_id})</span>
            {c.passages === 0
              ? ": it has no passage a claim could rest on (each is hidden or reads as instructions to an AI)"
              : ` (${plural(c.passages, "passage")})`}
          </li>
        ))}
      </ul>
    </div>
  );
}

function Passage({ passage }: { passage: PassageView }) {
  return (
    <li>
      <details>
        <summary>
          <code>{passage.ref}</code> <span className="muted">{passage.locator}</span>
          {passage.score != null ? (
            <span className="muted"> · score {formatScore(passage.score)}</span>
          ) : null}
          {passage.why ? <span className="muted"> · {WHY[passage.why]}</span> : null}
        </summary>
        <p className="passage-text" dir="auto">
          {passage.text}
        </p>
      </details>
    </li>
  );
}

function Passages({
  runId,
  sourceId,
  which,
}: {
  runId: string;
  sourceId: string;
  which: PassageList;
}) {
  const pages = useSourcePassages(runId, sourceId, which);
  if (pages.isPending) return <Loading what="Loading passages" />;
  if (pages.error instanceof ApiError && pages.error.status === 404) {
    // CRL-220: the server's detail names the engine's words; this says it plainly
    return (
      <p role="alert" className="error">
        These passages are no longer available. Reload the page to see the report as it is now.
      </p>
    );
  }
  if (pages.error) return <ErrorMessage error={pages.error} />;
  const items = pages.data.pages.flatMap((p) => p.items);
  return (
    <>
      <ol className="passage-list" aria-label={which === "read" ? "Read, not cited" : "Not read"}>
        {items.map((p) => (
          <Passage key={p.ref} passage={p} />
        ))}
      </ol>
      {pages.hasNextPage ? (
        <button
          type="button"
          onClick={() => void pages.fetchNextPage()}
          disabled={pages.isFetchingNextPage}
        >
          {pages.isFetchingNextPage ? "Loading…" : "Show more"}
        </button>
      ) : null}
    </>
  );
}

/** One source's passages the report does not cite (CRL-213), behind a disclosure: opening it
 * loads the first page of the list its filter shows, "read, not cited" (a model read them in
 * full) or "not read" (no model read them in full). Each passage opens in place. Nothing when the
 * report cites every passage counted. */
export function UncitedPassages({
  runId,
  source,
  counts,
}: {
  runId: string;
  source: SourceSummary;
  counts: CoverageCounts;
}) {
  const notRead = counts.not_read_summarised + counts.not_read_withheld;
  const [open, setOpen] = useState(false);
  const [which, setWhich] = useState<PassageList>(counts.read > 0 ? "read" : "not_read");
  const name = useId();
  if (counts.read + notRead === 0) return null;
  const left = [
    counts.hidden ? plural(counts.hidden, "hidden passage") : "",
    counts.suspect_uncited
      ? `${plural(counts.suspect_uncited, "passage")} read as instructions to an AI`
      : "",
  ].filter(Boolean);
  return (
    <details className="coverage" onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary>
        Passages of <span dir="auto">{source.name}</span> not cited ({counts.read + notRead})
      </summary>
      {open ? (
        <>
          <div role="radiogroup" aria-label="Show" className="coverage-filter">
            {(
              [
                ["read", `Read, not cited (${counts.read})`],
                ["not_read", `Not read (${notRead})`],
              ] as const
            ).map(([value, label]) => (
              <label key={value}>
                <input
                  type="radio"
                  name={name}
                  value={value}
                  checked={which === value}
                  onChange={() => setWhich(value)}
                />{" "}
                {label}
              </label>
            ))}
          </div>
          <p className="muted">
            {which === "read"
              ? "A model read these passages in full; no claim cites them."
              : "No model read these passages in full."}{" "}
            {ORDER[counts.ordered_by]}
            {left.length ? ` Not listed: ${left.join(", ")}.` : ""}
          </p>
          {(which === "read" ? counts.read : notRead) > 0 ? (
            <Passages runId={runId} sourceId={source.id} which={which} />
          ) : (
            <p className="muted">None.</p>
          )}
        </>
      ) : null}
    </details>
  );
}
