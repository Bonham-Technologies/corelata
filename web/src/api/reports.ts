import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { client, exportUrl, reportUrl, unwrap, unwrapText } from "./client";
import type {
  ClaimProvenance,
  Finding,
  PassageContext,
  ReportJson,
  RunTrace,
  SourcePassages,
} from "./types";

export const reportKeys = {
  html: (runId: string) => ["runs", runId, "report", "html"] as const,
  json: (runId: string) => ["runs", runId, "report", "json"] as const,
  trace: (runId: string) => ["runs", runId, "trace"] as const,
  findings: (runId: string) => ["runs", runId, "findings"] as const,
  claim: (runId: string, claimId: string) => ["runs", runId, "claims", claimId] as const,
  passages: (runId: string, sourceId: string, which: PassageList) =>
    ["runs", runId, "sources", sourceId, "passages", which] as const,
  context: (runId: string, ref: string) => ["runs", runId, "context", ref] as const,
};

// Every query passes TanStack Query's `signal`, so leaving the page cancels what it was still
// loading instead of finishing it for nobody (CRL-40).

/** The rendered report ends with "How this report was produced" (CRL-139), whose last line counts
 * the review marks: only when the run's profile has `format.production_statement` on, and never
 * on a check. The engine renders that section's lines as `<ul class="production">`
 * (engine/tests/test_review_marks.py pins it), and report text cannot make that tag (it is
 * escaped), so the served report itself says whether a mark changes it (CRL-157). */
export function countsReviewMarks(html: string | undefined): boolean {
  return html?.includes('<ul class="production">') ?? false;
}

/** The rendered report with claim ids on (spec §9: default on for HTML in the review UI). It is
 * read again only when a mark changes it (`useMarkClaim`, CRL-157). */
export function useReportHtml(runId: string, enabled = true) {
  return useQuery({
    queryKey: reportKeys.html(runId),
    queryFn: ({ signal }) => unwrapText(reportUrl(runId, "html", { claimIds: true }), signal),
    staleTime: Infinity,
    enabled,
  });
}

export function useReportJson(runId: string, enabled = true) {
  return useQuery({
    queryKey: reportKeys.json(runId),
    queryFn: async ({ signal }) =>
      JSON.parse(await unwrapText(exportUrl(runId, "report.json"), signal)) as ReportJson,
    staleTime: Infinity,
    enabled,
  });
}

export function useTrace(runId: string) {
  return useQuery({
    queryKey: reportKeys.trace(runId),
    queryFn: ({ signal }) =>
      unwrap<RunTrace>(
        client.GET("/api/runs/{run_id}/trace", { params: { path: { run_id: runId } }, signal }),
      ),
    staleTime: Infinity,
  });
}

export function useFindings(runId: string, enabled = true) {
  return useQuery({
    queryKey: reportKeys.findings(runId),
    enabled,
    queryFn: ({ signal }) =>
      unwrap<Finding[]>(
        client.GET("/api/runs/{run_id}/findings", {
          params: { path: { run_id: runId } },
          signal,
        }),
      ),
    staleTime: Infinity,
  });
}

export function useClaim(runId: string, claimId: string | null) {
  return useQuery({
    queryKey: reportKeys.claim(runId, claimId ?? ""),
    queryFn: ({ signal }) =>
      unwrap<ClaimProvenance>(
        client.GET("/api/runs/{run_id}/claims/{claim_id}", {
          params: { path: { run_id: runId, claim_id: claimId! } },
          signal,
        }),
      ),
    enabled: claimId !== null,
    staleTime: Infinity,
  });
}

/** CRL-213: which of a source's uncited passages: read in full by a model, or by none. */
export type PassageList = "read" | "not_read";

export const PASSAGE_PAGE = 50;

/** A source's passages the report does not cite, `PASSAGE_PAGE` at a time in the order the run's
 * coverage lists them, each with its text. Fetched only once `enabled` (the list is shown). */
export function useSourcePassages(
  runId: string,
  sourceId: string,
  which: PassageList,
  enabled = true,
) {
  return useInfiniteQuery({
    queryKey: reportKeys.passages(runId, sourceId, which),
    queryFn: ({ pageParam, signal }) =>
      unwrap<SourcePassages>(
        client.GET("/api/runs/{run_id}/sources/{source_id}/passages", {
          params: {
            path: { run_id: runId, source_id: sourceId },
            query: { which, offset: pageParam, limit: PASSAGE_PAGE },
          },
          signal,
        }),
      ),
    initialPageParam: 0,
    getNextPageParam: (last: SourcePassages) =>
      last.offset + PASSAGE_PAGE < last.total ? last.offset + PASSAGE_PAGE : undefined,
    enabled,
    staleTime: Infinity,
  });
}

/** CRL-315: the passages shown on each side when a cited passage is opened in its source, and how
 * many "Earlier" and "Later" add. */
export const CONTEXT_SIDE = 2;
export const CONTEXT_PAGE = 10;

/** The passages around the passage `ref` ("src1/u7") of a run's source, in document order. The
 * first page has the passage itself; a later one starts from the first or last passage shown,
 * which the server leaves out when only one side is asked for. */
export function usePassageContext(runId: string, ref: string) {
  return useInfiniteQuery({
    queryKey: reportKeys.context(runId, ref),
    queryFn: ({ pageParam, signal }) => {
      const [sourceId, unitId] = pageParam.ref.split("/") as [string, string];
      return unwrap<PassageContext>(
        client.GET("/api/runs/{run_id}/sources/{source_id}/passages/{unit_id}/context", {
          params: {
            path: { run_id: runId, source_id: sourceId, unit_id: unitId },
            query: { before: pageParam.before, after: pageParam.after },
          },
          signal,
        }),
      );
    },
    initialPageParam: { ref, before: CONTEXT_SIDE, after: CONTEXT_SIDE },
    getPreviousPageParam: (first: PassageContext) =>
      first.more_before && first.items.length
        ? { ref: first.items[0]!.ref, before: CONTEXT_PAGE, after: 0 }
        : undefined,
    getNextPageParam: (last: PassageContext) =>
      last.more_after && last.items.length
        ? { ref: last.items.at(-1)!.ref, before: 0, after: CONTEXT_PAGE }
        : undefined,
    staleTime: Infinity,
  });
}
