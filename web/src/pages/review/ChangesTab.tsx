import { Link } from "react-router";
import { useRunChanges } from "../../api/runs";
import { ErrorMessage } from "../../components/ErrorMessage";
import { Loading } from "../../components/Loading";
import { SourceChanges } from "../../components/SourceChanges";
import { formatDateTime } from "../../lib/format";

/** Beside an accepted report: what the latest check of new sources found for it (CRL-317). It
 * tells a report no check has read from one where a check found nothing. */
export function ChangesTab({ runId, projectId }: { runId: string; projectId: string }) {
  const changes = useRunChanges(runId);
  if (changes.isPending) return <Loading what="Loading what new sources change" />;
  if (changes.error) return <ErrorMessage error={changes.error} />;
  const check = changes.data;
  if (!check) {
    return (
      <p className="muted">
        No new source has been checked against this report.{" "}
        <Link to={`/new?project=${projectId}`}>Check new sources</Link>
      </p>
    );
  }
  return (
    <>
      <p className="muted">
        Checked {formatDateTime(check.checked_at)} against{" "}
        <span dir="auto">{check.sources.map((s) => s.name).join(", ")}</span>.
      </p>
      <SourceChanges
        reports={check.reports}
        findings={check.findings}
        projectId={projectId}
        checkId={check.check_id}
      />
    </>
  );
}
