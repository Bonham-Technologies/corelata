import { Link } from "react-router";
import type { CheckedReport, JudgmentChange } from "../api/types";
import { updateLink } from "../lib/startFrom";
import { CHANGE_EFFECT, SUSPECT_PASSAGE } from "../lib/words";

/** What a check of new sources found (CRL-317), report by report: each key judgment it bears on,
 * with the passages that show it and one line of why. A report with nothing found, and one that
 * was not read, say so. With `checkId` each report that something bears on offers the update. */
export function SourceChanges({
  reports,
  findings,
  projectId,
  checkId,
  linked = false,
  onUpdate,
}: {
  reports: CheckedReport[];
  findings: JudgmentChange[];
  projectId?: string;
  checkId?: string;
  /** Name each report as a link to it; not on the report's own page. */
  linked?: boolean;
  /** The update was started: called as its link is followed. */
  onUpdate?: () => void;
}) {
  return (
    <div className="source-changes">
      {reports.map((report) => {
        const changes = findings.filter((f) => f.run_id === report.run_id);
        const touched = new Set(changes.map((c) => c.judgment)).size;
        const others = report.key_judgments.length - touched;
        return (
          <section key={report.run_id} aria-label={report.title}>
            {linked ? (
              <h3 dir="auto">
                <Link to={`/runs/${report.run_id}/review?tab=changes`}>{report.title}</Link>
              </h3>
            ) : null}
            {report.cut ? (
              <p className="muted">
                Not checked: left out so that newer reports fit in what the model reads.
              </p>
            ) : changes.length === 0 ? (
              <p className="muted">
                No change found: these sources support or contradict none of its key judgments, and
                show none of its indicators.
              </p>
            ) : (
              <>
                <ul aria-label={`What changes in ${report.title}`} className="suggestions">
                  {changes.map((change, i) => (
                    <Change key={i} change={change} />
                  ))}
                </ul>
                {others > 0 ? (
                  <p className="muted">
                    Nothing found on its other {others === 1 ? "" : `${others} `}key judgment
                    {others === 1 ? "" : "s"}.
                  </p>
                ) : null}
                {projectId && checkId ? (
                  <Link
                    className="button"
                    to={updateLink(projectId, report.run_id, checkId)}
                    onClick={onUpdate}
                  >
                    Start an update
                  </Link>
                ) : null}
              </>
            )}
          </section>
        );
      })}
    </div>
  );
}

function Change({ change }: { change: JudgmentChange }) {
  return (
    <li>
      <p>
        <strong>{CHANGE_EFFECT[change.effect]}</strong> · key judgment {change.judgment} (
        {change.confidence} confidence)
      </p>
      <p dir="auto">{change.judgment_text}</p>
      {change.indicator ? (
        <p>
          Watched for: <span dir="auto">{change.indicator}</span>
        </p>
      ) : null}
      {change.passages.map((passage) => (
        <figure key={passage.ref}>
          <blockquote dir="auto">{passage.text}</blockquote>
          <figcaption className="muted">
            <span dir="auto">{passage.source_name}</span> · {passage.locator}
            {passage.suspect ? (
              <>
                {" "}
                <span className="badge tone-warn">{SUSPECT_PASSAGE}</span>
              </>
            ) : null}
          </figcaption>
        </figure>
      ))}
      <p>
        Why: <span dir="auto">{change.reason}</span>
      </p>
    </li>
  );
}
