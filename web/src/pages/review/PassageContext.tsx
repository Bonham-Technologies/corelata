import { useId, useState } from "react";
import { ApiError } from "../../api/client";
import { usePassageContext } from "../../api/reports";
import type { Claim, ContextPassage } from "../../api/types";
import { ErrorMessage } from "../../components/ErrorMessage";
import { Loading } from "../../components/Loading";
import { plural } from "../../lib/words";
import { Passage } from "./Passage";

const SUSPECT = "Reads as an instruction to an AI system";

/** The words a claim quotes from a passage. */
export function quotesFrom(claim: Claim, ref: string): string[] {
  return (claim.quotes ?? []).filter((q) => q.ref === ref).map((q) => q.text);
}

/** One passage where it stands in its source: whether this claim cites it, what it is flagged
 * for, and a Word table cell's column heading. A hidden passage keeps its place and says so; the
 * server never sends its text or its locator. */
function Neighbour({ passage, claim }: { passage: ContextPassage; claim: Claim }) {
  const cited = (claim.evidence ?? []).includes(passage.ref);
  return (
    <li className={cited ? "context-cited" : undefined}>
      {passage.hidden ? null : (
        <p className="muted">
          {passage.locator}
          {passage.ocr ? " · read by OCR" : ""}
        </p>
      )}
      {cited || passage.suspect ? (
        <p className="row">
          {cited ? <span className="badge">Cited by claim {claim.id}</span> : null}
          {passage.suspect ? <span className="badge tone-warn">{SUSPECT}</span> : null}
        </p>
      ) : null}
      {passage.headers.map((h) => (
        <p key={h.text} className="context-heading">
          <span className="muted">Column heading (first row):</span>{" "}
          <span dir="auto">{h.text}</span>
          {h.suspect ? <span className="badge tone-warn">{SUSPECT}</span> : null}
        </p>
      ))}
      {passage.hidden ? (
        <p className="muted">Hidden in the document; not shown</p>
      ) : (
        <Passage text={passage.text} quotes={quotesFrom(claim, passage.ref)} />
      )}
    </li>
  );
}

function Neighbours({
  runId,
  reference,
  claim,
}: {
  runId: string;
  reference: string;
  claim: Claim;
}) {
  const pages = usePassageContext(runId, reference);
  const [added, setAdded] = useState("");
  if (pages.isPending) return <Loading what="Loading the passages around it" />;
  if (!pages.data) {
    if (pages.error instanceof ApiError && pages.error.status === 404) {
      return (
        <p role="alert" className="error">
          This passage is no longer available. Reload the page to see the report as it is now.
        </p>
      );
    }
    return <ErrorMessage error={pages.error} />;
  }
  const shown = pages.data.pages;
  const earlier = pages.hasPreviousPage ? "Earlier" : "Start of the source";
  const later = pages.hasNextPage ? "Later" : "End of the source";
  // The buttons stay where they are, `aria-disabled` while loading and at either end, so the
  // keyboard keeps its place; the status line says what a press added.
  async function more(side: "earlier" | "later") {
    if (pages.isFetching) return;
    if (side === "earlier" ? !pages.hasPreviousPage : !pages.hasNextPage) return;
    setAdded("");
    const result = await (side === "earlier" ? pages.fetchPreviousPage() : pages.fetchNextPage());
    if (!result.data || result.isError) return;
    const page = side === "earlier" ? result.data.pages[0] : result.data.pages.at(-1);
    setAdded(`${plural(page!.items.length, `${side} passage`)} added`);
  }
  return (
    <>
      <button
        type="button"
        aria-label={`${earlier}: ${reference}`} // a claim can have several contexts open
        aria-disabled={!pages.hasPreviousPage || pages.isFetching}
        onClick={() => void more("earlier")}
      >
        {earlier}
      </button>
      <ol className="context-list" aria-label={`Passages around ${reference}`}>
        {shown
          .flatMap((p) => p.items)
          .map((p) => (
            <Neighbour key={p.ref} passage={p} claim={claim} />
          ))}
      </ol>
      <button
        type="button"
        aria-label={`${later}: ${reference}`}
        aria-disabled={!pages.hasNextPage || pages.isFetching}
        onClick={() => void more("later")}
      >
        {later}
      </button>
      <p role="status" className="visually-hidden">
        {added}
      </p>
      {pages.error ? <ErrorMessage error={pages.error} /> : null}
    </>
  );
}

/** "Show in context" under a cited passage (CRL-315): opens, in place, the passages before and
 * after it in its source, two each way, then `CONTEXT_PAGE` at a time. Nothing is fetched until
 * it is opened. */
export function PassageContext({
  runId,
  reference,
  claim,
}: {
  runId: string;
  reference: string;
  claim: Claim;
}) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const label = open ? "Hide context" : "Show in context";
  return (
    <div className="context">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={id}
        aria-label={`${label}: ${reference}`}
        onClick={() => setOpen(!open)}
      >
        {label}
      </button>
      <div id={id} hidden={!open}>
        {open ? <Neighbours runId={runId} reference={reference} claim={claim} /> : null}
      </div>
    </div>
  );
}
