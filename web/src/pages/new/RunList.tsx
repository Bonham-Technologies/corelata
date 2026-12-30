import { useId, useState } from "react";
import { Link } from "react-router";
import { useRuns } from "../../api/projects";
import { useInfo } from "../../api/system";
import type { RunSummary } from "../../api/types";
import { ErrorMessage } from "../../components/ErrorMessage";
import { Loading } from "../../components/Loading";
import { StatusText } from "../../components/StatusText";
import { whenText } from "../../lib/dates";
import { formatDateTime, isTerminal } from "../../lib/format";
import { fromSummary, runStatus } from "../../lib/status";

function OpenLink({ run }: { run: RunSummary }) {
  if (run.state === "completed") return <Link to={`/runs/${run.run_id}/review`}>Review</Link>;
  return <Link to={`/runs/${run.run_id}`}>{isTerminal(run.state) ? "Outcome" : "Progress"}</Link>;
}

/** All the project's reports, or those the signed-in user started (CRL-319). */
function WhoseReports({ mine, onChange }: { mine: boolean; onChange: (mine: boolean) => void }) {
  const name = useId();
  return (
    <div role="radiogroup" aria-label="Show reports" className="report-filter">
      {(
        [
          [false, "All"],
          [true, "Mine"],
        ] as const
      ).map(([value, label]) => (
        <label key={label}>
          <input
            type="radio"
            name={name}
            checked={mine === value}
            onChange={() => onChange(value)}
          />{" "}
          {label}
        </label>
      ))}
    </div>
  );
}

/** The project page's Reports card (M18 spec §5.2): newest first, paged by cursor as before.
 * `onUse` takes a row's statement for the next report (CRL-84). Where people sign in, each row
 * says who started the report and the list can be cut to one's own (CRL-319). */
export function RunList({
  projectId,
  onUse,
}: {
  projectId: string;
  onUse: (statement: string) => void;
}) {
  // null until All or Mine is chosen. From then on the card stays, so the choice made keeps focus
  // while a list is read again (one left for five minutes is no longer cached).
  const [choice, setChoice] = useState<boolean | null>(null);
  const mine = choice === true;
  const signedIn = Boolean(useInfo().data?.user);
  const runs = useRuns(projectId, mine);
  const ids = useId();
  const rows = runs.data?.pages.flatMap((page) => page.runs) ?? [];
  if (choice === null && rows.length === 0) {
    return runs.error ? <ErrorMessage error={runs.error} /> : null;
  }
  return (
    <section aria-label="Reports" className="card">
      <h2>Reports</h2>
      {signedIn ? <WhoseReports mine={mine} onChange={setChoice} /> : null}
      {runs.isPending ? <Loading what={mine ? "Loading your reports" : "Loading reports"} /> : null}
      {mine && runs.isSuccess && rows.length === 0 ? (
        <p className="muted">You have started no reports in this project.</p>
      ) : null}
      <ul aria-label="Reports" className="report-list" hidden={rows.length === 0}>
        {rows.map((run) => (
          <li key={run.run_id} className="report-row">
            <div className="when">
              <time dateTime={run.created_at} title={formatDateTime(run.created_at)}>
                {whenText(run.created_at)}
              </time>
              {run.started_by ? (
                <span className="muted started-by">
                  {" "}
                  by <span dir="auto">{run.started_by}</span>
                </span>
              ) : null}
            </div>
            <span className="statement clamped" title={run.value_statement}>
              {/* a revised report is marked apart from its statement, which describes the
                  row's Use this statement button (CRL-102) */}
              {run.parent_run_id ? <span className="muted">Revised report · </span> : null}
              <span id={`${ids}-${run.run_id}`} dir="auto">
                {run.value_statement}
              </span>
            </span>
            <StatusText status={runStatus(fromSummary(run))} />
            <OpenLink run={run} />
            {/* described by its statement: in a list of the page's buttons, each says which */}
            <button
              type="button"
              className="link"
              aria-describedby={`${ids}-${run.run_id}`}
              onClick={() => onUse(run.value_statement)}
            >
              Use this statement
            </button>
          </li>
        ))}
      </ul>
      {/* a failed next page (or refresh) keeps the rows shown; Show more tries again */}
      {runs.error ? <ErrorMessage error={runs.error} /> : null}
      {runs.hasNextPage ? (
        <button type="button" disabled={runs.isFetching} onClick={() => void runs.fetchNextPage()}>
          Show more
        </button>
      ) : null}
    </section>
  );
}
