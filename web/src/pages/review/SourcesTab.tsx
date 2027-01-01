import { useSources } from "../../api/projects";
import { useReportJson, useTrace } from "../../api/reports";
import type {
  MarkingBasis,
  PriorReport,
  ReportJson,
  ReportSourceEntry,
  SourceStatement,
  SourceSummary,
  SourceView,
} from "../../api/types";
import { ErrorMessage } from "../../components/ErrorMessage";
import { Loading } from "../../components/Loading";
import { plural } from "../../lib/words";
import { coverageText, UncitedPassages, UncitedSources } from "./SourceCoverage";

/** What the Notes column says about a source: a Coglossa export's reliability tier (CRL-96),
 * whether it was summarised before drafting, whether it was read from a scan (CRL-95) or from
 * pictures (CRL-174), and which other sources repeat its passages (CRL-277). `names`: each
 * source's name by id. */
function notes(s: SourceSummary, names: Map<string, string>): string {
  const parts: string[] = [];
  if (s.reliability_tier) parts.push(`Coglossa reliability tier ${s.reliability_tier}`);
  if (s.digested) parts.push("summarised before drafting");
  const ocr = [
    ...(s.ocr_pages > 0 ? [plural(s.ocr_pages, "page")] : []),
    ...(s.ocr_pictures > 0 ? [plural(s.ocr_pictures, "picture")] : []),
  ];
  if (ocr.length) parts.push(`text recovered by OCR (${ocr.join(", ")})`);
  for (const o of s.overlaps ?? []) {
    const name = names.get(o.source_id);
    const other = name ? `${name} (${o.source_id})` : o.source_id;
    parts.push(`shares ${plural(o.passages, "passage")} with ${other}`);
  }
  return parts.join("; ");
}

/** What the Notes column flags about a source's text (CRL-137): passages that read as
 * instructions to an AI system, and passages the document hides from its reader, which the
 * trace keeps and no model read. */
function flags(s: SourceSummary): string[] {
  const out: string[] = [];
  if (s.suspect_units > 0) {
    out.push(`${plural(s.suspect_units, "passage")} read as instructions to an AI`);
  }
  if (s.hidden_units > 0) {
    out.push(`${plural(s.hidden_units, "hidden passage")} withheld from the models`);
  }
  return out;
}

/** A source reference's fields, in the order the report gives them (CRL-96). */
const REFERENCE_FIELDS = [
  ["descriptor", "Descriptor"],
  ["reliability_note", "Reliability"],
  ["date_of_information", "Date of information"],
  ["origin", "Origin"],
  ["access", "Access"],
] as const;

type ReferenceLine = { label: string; value: string; byAnalyst: boolean };

/** What the report says about a source, each value labelled by who gave it (CRL-138): the
 * analyst stated it, or the model inferred it from the text. Without a report, only what the
 * analyst stated. */
export function referenceLines(
  entry: ReportSourceEntry | undefined,
  stated: SourceStatement | undefined,
): ReferenceLine[] {
  return REFERENCE_FIELDS.flatMap(([field, label]) => {
    const own = stated?.[field] ?? "";
    const value = entry ? (entry[field] ?? "") : own;
    return value ? [{ label, value, byAnalyst: own !== "" && own === value }] : [];
  });
}

/** Which source, earlier report or returned report set the report's handling marking, and by
 * what rule (CRL-169): shown when the engine set it from the sources' stated markings. On a
 * return's rerun it also names the returned report's marking, which the banner counts. */
function MarkingNote({
  basis,
  sources,
  earlier,
}: {
  basis: MarkingBasis;
  sources: SourceSummary[];
  earlier: PriorReport[];
}) {
  const id = basis.source_id ?? basis.prior_report_id ?? basis.returned_report_id ?? "";
  const name =
    basis.source_id !== null
      ? (sources.find((s) => s.id === id)?.name ?? id)
      : basis.prior_report_id
        ? `the earlier report ${earlier.find((r) => r.run_id === id)?.title ?? id}`
        : "the returned report";
  return (
    <p className="marking-basis">
      Handling marking <strong dir="auto">{basis.marking}</strong>, set by{" "}
      <span dir="auto">{name}</span> <span className="muted">({id})</span>: the {basis.rule}.
      {basis.returned_report_marking ? (
        <>
          {" "}
          The returned report <span className="muted">({basis.returned_report_id})</span>, whose
          disputed claims the writer read, is marked{" "}
          <strong dir="auto">{basis.returned_report_marking}</strong>.
        </>
      ) : null}
    </p>
  );
}

/** Under each source, what its reference says and how its text was made: in a row of its own,
 * because beside six other columns it had room for one word a line (CRL-324). Nothing when there is
 * nothing to say. */
function ReferenceRow({
  source: s,
  report,
  columns,
}: {
  source: SourceSummary;
  report: ReportJson | undefined;
  columns: number;
}) {
  const lines = referenceLines(
    report?.sources?.find((e) => e.source_id === s.id),
    s.stated,
  );
  const basis = report?.metadata.marking;
  if (
    !lines.length &&
    !s.stated?.handling_marking &&
    !s.processing &&
    !s.stated?.processing &&
    !s.uploaded_by &&
    !s.stated_by
  ) {
    return null;
  }
  return (
    <tr className="reference-row">
      <th scope="row">Source reference</th>
      <td colSpan={columns - 1}>
        {lines.map((line) => (
          <div key={line.label} className="reference-line">
            <span className="muted">{line.label}:</span> <span dir="auto">{line.value}</span>{" "}
            <span className={line.byAnalyst ? "badge stated" : "muted"}>
              {line.byAnalyst ? "stated by analyst" : "inferred by model"}
            </span>
          </div>
        ))}
        {s.stated?.handling_marking ? (
          <div className="reference-line">
            <span className="muted">Handling marking:</span>{" "}
            <span dir="auto">{s.stated.handling_marking}</span>{" "}
            <span className="badge stated">stated by analyst</span>
            {basis?.source_id === s.id ? (
              <>
                {" "}
                <span className="badge">sets the report&apos;s marking</span>
              </>
            ) : null}
            {report && !basis && !report.metadata.edits ? (
              <>
                {" "}
                {/* the model chose the marking: the pack does not order its markings. A check of
                    an edited report (CRL-278) carries the delivered report's marking, and the
                    run that delivered it says what set that */}
                <span className="muted">not used for the report&apos;s marking</span>
              </>
            ) : null}
          </div>
        ) : null}
        {/* CRL-278: how the text was made, as ingest recorded it and as the analyst says */}
        {s.processing ? (
          <div className="reference-line">
            <span className="muted">Processing:</span> <span dir="auto">{s.processing}</span>{" "}
            <span className="muted">recorded by Corelata</span>
          </div>
        ) : null}
        {s.stated?.processing ? (
          <div className="reference-line">
            <span className="muted">Processing:</span> <span dir="auto">{s.stated.processing}</span>{" "}
            <span className="badge stated">stated by analyst</span>
          </div>
        ) : null}
        {/* CRL-319: who, where people sign in; as the run was queued */}
        {s.uploaded_by ? (
          <div className="reference-line">
            <span className="muted">Uploaded by:</span> <span dir="auto">{s.uploaded_by}</span>
          </div>
        ) : null}
        {s.stated_by ? (
          <div className="reference-line">
            <span className="muted">Details last stated by:</span>{" "}
            <span dir="auto">{s.stated_by}</span>
          </div>
        ) : null}
      </td>
    </tr>
  );
}

/** What a source's upload left out or assumed (CRL-325), in the project page's words. The trace
 * does not carry these notices, so that a run and its trace stay as they were (R-CRL182-2): the
 * project's source list does, joined here by the file's SHA-256. One file can be two sources (a
 * Coglossa export and its translation guide), told apart by kind and name. None for a source
 * since removed from the project. */
function uploadNotices(s: SourceSummary, listed: SourceView[]): string[] {
  const same = listed.filter((v) => v.sha256 === s.sha256 && v.kind === s.kind);
  const view = same.find((v) => v.name === s.name) ?? same[0];
  return (view?.notices ?? []).map((n) => n.text);
}

/** Under a source, its upload's notices: in a row of their own, as its reference is. */
function NoticesRow({ notices, columns }: { notices: string[]; columns: number }) {
  if (!notices.length) return null;
  return (
    <tr className="reference-row">
      <th scope="row">Upload notices</th>
      <td colSpan={columns - 1}>
        {notices.map((text) => (
          <div key={text} className="reference-line">
            {text}
          </div>
        ))}
      </td>
    </tr>
  );
}

/** `projectId`: the run's project, whose source list holds the upload notices. */
export function SourcesTab({
  runId,
  projectId = null,
}: {
  runId: string;
  projectId?: string | null;
}) {
  const trace = useTrace(runId);
  const listed = useSources(projectId);
  const completed = trace.data?.summary.state === "completed";
  const report = useReportJson(runId, completed);
  if (trace.isPending) return <Loading what="Loading sources" />;
  if (trace.error) return <ErrorMessage error={trace.error} />;
  const summary = trace.data!.summary;
  const names = new Map(summary.sources.map((s) => [s.id, s.name]));
  const basis = report.data?.metadata.marking;
  // CRL-213: absent for a check, a run that delivered no report, and runs before it
  const coverage = new Map((summary.coverage ?? []).map((c) => [c.source_id, c]));
  const columns = coverage.size ? 6 : 5;
  const uncited = (summary.coverage ?? []).some(
    (c) => c.read + c.not_read_summarised + c.not_read_withheld > 0,
  );
  return (
    <div className="sources-tab">
      {summary.coverage ? (
        <UncitedSources coverage={summary.coverage} sources={summary.sources} />
      ) : null}
      <p className="muted">
        Standards pack {summary.pack_name} ({summary.pack_hash.slice(0, 12)})
        {summary.profile ? `, team profile ${summary.profile}` : ""}
      </p>
      {basis ? (
        <MarkingNote
          basis={basis}
          sources={summary.sources}
          earlier={summary.prior_reports ?? []}
        />
      ) : null}
      {listed.error && !listed.data ? (
        <p className="muted">
          The notices from each source&apos;s upload could not be loaded, so what was not read is
          not shown.
        </p>
      ) : null}
      <div className="sources-scroll" role="region" aria-label="Sources, scrollable" tabIndex={0}>
        <table aria-label="Sources">
          <thead>
            <tr>
              <th>Source</th>
              <th>Kind</th>
              <th>SHA-256</th>
              <th>Units</th>
              {coverage.size ? <th>Cited</th> : null}
              <th>Notes</th>
            </tr>
          </thead>
          {summary.sources.map((s) => (
            <tbody key={s.id}>
              <tr>
                <td dir="auto">
                  {s.name} <span className="muted">({s.id})</span>
                </td>
                <td>
                  {s.kind === "coglossa_export"
                    ? `Coglossa run ${s.coglossa_run_id ?? "?"}`
                    : s.format.toUpperCase()}
                </td>
                <td>
                  <code title={s.sha256}>{s.sha256.slice(0, 12)}</code>
                </td>
                <td>
                  {s.units} unit{s.units === 1 ? "" : "s"}
                </td>
                {coverage.size ? (
                  <td>{coverage.has(s.id) ? coverageText(coverage.get(s.id)!) : ""}</td>
                ) : null}
                <td>
                  {notes(s, names)}
                  {flags(s).map((flag) => (
                    <span key={flag} className="badge source-flag">
                      {flag}
                    </span>
                  ))}
                </td>
              </tr>
              <NoticesRow notices={uploadNotices(s, listed.data ?? [])} columns={columns} />
              <ReferenceRow source={s} report={report.data} columns={columns} />
            </tbody>
          ))}
        </table>
      </div>
      {uncited ? (
        <section aria-label="Passages not cited" className="coverage-sources">
          <h3>Passages the report does not cite</h3>
          {summary.sources.map((s) =>
            coverage.has(s.id) ? (
              <UncitedPassages key={s.id} runId={runId} source={s} counts={coverage.get(s.id)!} />
            ) : null,
          )}
        </section>
      ) : null}
    </div>
  );
}
