import { act, screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { setEventSourceFactory } from "../../api/events";
import { POLL_MS } from "../../api/runs";
import type { ReviewState, RunState, SourceView } from "../../api/types";
import {
  AUDIT_INCOMPLETE,
  claimProvenance,
  degradedReportJson,
  findings,
  matrixReportJson,
  PARENT_RUN_ID,
  parentReportJson,
  project,
  reportHtml,
  reportJson,
  resolvedPack,
  RETURN_NOTE,
  reviewMarks,
  returnedParent,
  RUN_ID,
  runProgress,
  runTrace,
  source,
} from "../../test/fixtures";
import { deferred } from "../../test/deferred";
import { expectNoEngineWords, visiblePrimaryButtons } from "../../test/engine-words";
import { FakeEventSource } from "../../test/fake-events";
import { fakeOverflow, LONG_STATEMENT } from "../../test/layout";
import { renderApp } from "../../test/render";
import { server } from "../../test/server";

const banner = () => screen.getByRole("status", { name: "Where the review stands" });

/** The project's copy of the run's first source, with what its upload did not read (CRL-325). */
const notice = "1 table was not recognised; its text was read as paragraphs";
const noticed: SourceView = {
  ...source,
  notices: [{ code: "tables_not_recognised", count: 1, text: notice }],
};

const tabHandlers = [
  http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(runTrace)),
  http.get(`*/api/runs/${RUN_ID}/findings`, () => HttpResponse.json(findings)),
  http.get("*/api/packs/icd203-base/resolved", () => HttpResponse.json(resolvedPack)),
  http.get(`*/api/runs/${RUN_ID}/claims/c3`, () => HttpResponse.json(claimProvenance)),
  http.get(`*/api/projects/${project.id}/sources`, () => HttpResponse.json([noticed])),
];

it("shows the title, status and tabs for a completed run, with the claim in the URL", async () => {
  server.use(
    http.get(`*/api/runs/${RUN_ID}`, () =>
      HttpResponse.json(runProgress({ state: "completed", status: "findings_open", iteration: 2 })),
    ),
    http.get(`*/api/runs/${RUN_ID}/report`, () => HttpResponse.text(reportHtml)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () =>
      HttpResponse.json({
        ...reportJson,
        metadata: {
          ...reportJson.metadata,
          status: "findings_open",
          open_findings: ["icd203.tc.8@1"],
        },
      }),
    ),
    ...tabHandlers,
  );
  const { router, user } = renderApp(`/runs/${RUN_ID}/review?claim=c3&tab=sources`);
  expect(await screen.findByRole("heading", { name: reportJson.title })).toBeInTheDocument();
  expect(screen.getByText("1 standard not met").closest(".pill")).toBeInTheDocument();
  expect(banner()).toHaveTextContent("Ready to review. 1 standard not met.");
  expect(screen.getByRole("tab", { name: "Sources" })).toHaveAttribute("aria-selected", "true");
  expect(await screen.findByText(notice)).toBeInTheDocument(); // CRL-325
  await user.click(screen.getByRole("tab", { name: "Standards" }));
  expect(router.state.location.search).toBe("?claim=c3&tab=audit");
  expect(banner()).not.toHaveTextContent("Delivered without a full check");
}, 15_000);

it("shows the hypotheses matrix in its own tab when the report has one (CRL-149)", async () => {
  server.use(
    http.get(`*/api/runs/${RUN_ID}`, () =>
      HttpResponse.json(runProgress({ state: "completed", status: "clean" })),
    ),
    http.get(`*/api/runs/${RUN_ID}/report`, () => HttpResponse.text(reportHtml)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () => HttpResponse.json(matrixReportJson)),
    ...tabHandlers,
  );
  const { router, user } = renderApp(`/runs/${RUN_ID}/review?tab=hypotheses`);
  const table = await screen.findByRole("table", { name: "Hypotheses by evidence" });
  const tabs = screen.getAllByRole("tab").map((t) => t.textContent);
  expect(tabs).toEqual(["Claims", "Hypotheses", "Standards", "Process", "Sources"]);
  expect(screen.getByRole("tab", { name: "Hypotheses" })).toHaveAttribute("aria-selected", "true");
  expect(within(table).getAllByRole("row")).toHaveLength(3);
  // a claim's id opens it in the Claims tab
  await user.click(within(table).getByRole("button", { name: "Claim c3: show its evidence" }));
  expect(router.state.location.search).toBe("?tab=provenance&claim=c3");
  expect(screen.getByRole("tab", { name: "Claims" })).toHaveAttribute("aria-selected", "true");
}, 15_000);

it("has no Hypotheses tab for a report without the matrix (CRL-149)", async () => {
  server.use(
    http.get(`*/api/runs/${RUN_ID}`, () =>
      HttpResponse.json(runProgress({ state: "completed", status: "clean" })),
    ),
    http.get(`*/api/runs/${RUN_ID}/report`, () => HttpResponse.text(reportHtml)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () => HttpResponse.json(reportJson)),
    ...tabHandlers,
  );
  renderApp(`/runs/${RUN_ID}/review?tab=hypotheses`);
  expect(await screen.findByRole("list", { name: "Claims" })).toBeInTheDocument();
  expect(screen.queryByRole("tab", { name: "Hypotheses" })).toBeNull();
  expect(screen.getByRole("tab", { name: "Claims" })).toHaveAttribute("aria-selected", "true");
});

it("sends the analyst to the progress screen while the run is not complete", async () => {
  server.use(
    http.get(`*/api/runs/${RUN_ID}`, () => HttpResponse.json(runProgress({ state: "drafting" }))),
  );
  renderApp(`/runs/${RUN_ID}/review`);
  expect(await screen.findByText("This report has not been written yet.")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "See its progress" })).toHaveAttribute(
    "href",
    `/runs/${RUN_ID}`,
  );
});

it("shows a report fetch failure inline", async () => {
  server.use(
    http.get(`*/api/runs/${RUN_ID}`, () =>
      HttpResponse.json(runProgress({ state: "completed", status: "clean" })),
    ),
    http.get(`*/api/runs/${RUN_ID}/report`, () =>
      HttpResponse.json({ detail: "the database is unavailable: refused" }, { status: 503 }),
    ),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () => HttpResponse.json(reportJson)),
    ...tabHandlers,
  );
  renderApp(`/runs/${RUN_ID}/review`);
  expect(await screen.findByRole("alert")).toHaveTextContent("database is unavailable");
});

it("a run that does not exist says the report was not found and offers a new one (CRL-130)", async () => {
  server.use(
    http.get(`*/api/runs/${RUN_ID}`, () =>
      HttpResponse.json({ detail: `run ${RUN_ID} not found` }, { status: 404 }),
    ),
  );
  renderApp(`/runs/${RUN_ID}/review`);
  expect(await screen.findByRole("heading", { name: "Report not found" })).toBeInTheDocument();
  expect(screen.getByText(/does not exist, or it was deleted/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Start a new report" })).toHaveAttribute("href", "/new");
  expect(screen.queryByRole("alert")).toBeNull();
  await waitFor(() => expect(document.title).toBe("Report not found – Corelata"));
});

it("keeps the error line when the run cannot be read for another reason (CRL-130)", async () => {
  server.use(
    http.get(`*/api/runs/${RUN_ID}`, () =>
      HttpResponse.json({ detail: "the database is unavailable" }, { status: 503 }),
    ),
  );
  renderApp(`/runs/${RUN_ID}/review`);
  expect(await screen.findByRole("alert")).toHaveTextContent("the database is unavailable");
  expect(screen.queryByRole("heading", { name: "Report not found" })).toBeNull();
});

it("selects a claim from the report, opens provenance, and pluralises open findings", async () => {
  server.use(
    http.get(`*/api/runs/${RUN_ID}`, () =>
      HttpResponse.json(runProgress({ state: "completed", status: "findings_open" })),
    ),
    http.get(`*/api/runs/${RUN_ID}/report`, () => HttpResponse.text(reportHtml)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () =>
      HttpResponse.json({
        ...reportJson,
        metadata: {
          ...reportJson.metadata,
          status: "findings_open",
          open_findings: ["a@1", "b@1"],
        },
      }),
    ),
    ...tabHandlers,
    // selecting c1 opens the Provenance tab, which reads it
    http.get(`*/api/runs/${RUN_ID}/claims/c1`, () =>
      HttpResponse.json({ ...claimProvenance, claim: reportJson.claims[0]! }),
    ),
  );
  const { router } = renderApp(`/runs/${RUN_ID}/review?tab=audit`);
  await waitFor(() => expect(banner()).toHaveTextContent("2 standards not met."));
  const frame = (await screen.findByTitle("Report")) as HTMLIFrameElement;
  expect(frame.getAttribute("srcdoc")).toContain('p data-claim-ids="c1"');
  act(() => {
    const event = new MessageEvent("message", {
      data: { type: "corelata:select", claim: "c1" },
    });
    Object.defineProperty(event, "source", { value: frame.contentWindow });
    window.dispatchEvent(event);
  });
  await waitFor(() => expect(router.state.location.search).toBe("?tab=provenance&claim=c1"));
}, 15_000);

it("selecting a claim in the Provenance tab puts it in the URL", async () => {
  server.use(
    http.get(`*/api/runs/${RUN_ID}`, () =>
      HttpResponse.json(runProgress({ state: "completed", status: "clean" })),
    ),
    http.get(`*/api/runs/${RUN_ID}/report`, () => HttpResponse.text(reportHtml)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () => HttpResponse.json(reportJson)),
    ...tabHandlers,
  );
  const { router, user } = renderApp(`/runs/${RUN_ID}/review`);
  const list = await screen.findByRole("list", { name: "Claims" });
  await user.click(within(list).getAllByRole("button")[1]!);
  await waitFor(() => expect(router.state.location.search).toBe("?claim=c3"));
  expect(await screen.findByRole("region", { name: "Evidence for claim c3" })).toBeInTheDocument();
}, 15_000);

it("shows a failed report.json on the header and falls back to a plain title", async () => {
  server.use(
    http.get(`*/api/runs/${RUN_ID}`, () =>
      HttpResponse.json(runProgress({ state: "completed", status: "clean", iteration: 1 })),
    ),
    http.get(`*/api/runs/${RUN_ID}/report`, () => HttpResponse.text(reportHtml)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () =>
      HttpResponse.json({ detail: "report.json unavailable" }, { status: 500 }),
    ),
    ...tabHandlers,
  );
  renderApp(`/runs/${RUN_ID}/review`);
  expect(await screen.findByRole("heading", { name: "Report" })).toBeInTheDocument();
  // The Provenance tab reports the same failure below; the header's alert comes first.
  expect((await screen.findAllByRole("alert"))[0]).toHaveTextContent("report.json unavailable");
});

it("lists what did not complete when the report was delivered degraded", async () => {
  server.use(
    http.get(`*/api/runs/${RUN_ID}`, () =>
      HttpResponse.json(runProgress({ state: "completed", status: "findings_open" })),
    ),
    http.get(`*/api/runs/${RUN_ID}/report`, () => HttpResponse.text(reportHtml)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () =>
      HttpResponse.json(degradedReportJson),
    ),
    ...tabHandlers,
  );
  const { user } = renderApp(`/runs/${RUN_ID}/review`);
  await waitFor(() =>
    expect(banner()).toHaveTextContent(
      "Delivered without a full check. The standards check didn't finish after 2 attempts.",
    ),
  );
  // the engine's error stays under Details (M18 spec §4.1)
  const details = within(banner()).getByText("Details").closest("details")!;
  expect(details).not.toHaveAttribute("open");
  expect(within(details).getByRole("listitem")).toHaveTextContent(
    AUDIT_INCOMPLETE.slice(AUDIT_INCOMPLETE.indexOf(": ") + 2),
  );
  expect(screen.getByText("Checked in part")).toBeInTheDocument();
  await user.click(screen.getByRole("tab", { name: "Standards" }));
  // the notice's reason is its own element, marked as the engine's text
  const notice = await screen.findByText(
    (_, el) =>
      el?.tagName === "P" &&
      el.textContent ===
        "The standards check didn't finish: auditor: invalid output after repair: " +
          "findings.icd203.as.1: Field required",
  );
  expect(notice).toBeInTheDocument();
  expect(notice.querySelector("[data-raw-error]")).toHaveTextContent(
    "auditor: invalid output after repair: findings.icd203.as.1: Field required",
  );
}, 15_000);

function serveReview(json = reportJson) {
  server.use(
    http.get("*/api/projects", () => HttpResponse.json([project])),
    http.get(`*/api/runs/${RUN_ID}`, () =>
      HttpResponse.json(runProgress({ state: "completed", status: json.metadata.status })),
    ),
    http.get(`*/api/runs/${RUN_ID}/report`, () => HttpResponse.text(reportHtml)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () => HttpResponse.json(json)),
    ...tabHandlers,
  );
}

it("leads back to the project, names the tab, and has Accept as its one primary button", async () => {
  serveReview();
  renderApp(`/runs/${RUN_ID}/review`);
  const main = screen.getByRole("main");
  await within(main).findByRole("heading", { name: reportJson.title });
  const crumb = within(main).getByRole("navigation", { name: "Breadcrumb" });
  expect(within(crumb).getByRole("link", { name: project.name })).toHaveAttribute(
    "href",
    `/new?project=${project.id}`,
  );
  expect(within(main).getByText("Meets the standards").closest(".pill")).toBeInTheDocument();
  expect(visiblePrimaryButtons(main)).toHaveLength(1);
  expect(within(main).getByRole("button", { name: "Accept" })).toHaveClass("primary");
  expect(
    within(main)
      .getAllByRole("tab")
      .map((tab) => tab.textContent),
  ).toEqual(["Claims", "Standards", "Process", "Sources"]);
  await waitFor(() => expect(document.title).toBe(`${reportJson.title} – Corelata`));
});

describe("a checked report (CRL-94)", () => {
  function serveCheck() {
    serveReview();
    server.use(
      http.get(`*/api/runs/${RUN_ID}`, () =>
        HttpResponse.json(
          runProgress({
            state: "completed",
            status: "clean",
            kind: "check",
            report_source_id: "s-report",
            value_statement: "",
            max_iterations: 0,
          }),
        ),
      ),
    );
  }

  it("hides Accept, Return and the writing timeline, and offers the standards sheet", async () => {
    serveCheck();
    const { user } = renderApp(`/runs/${RUN_ID}/review?tab=process`);
    const main = screen.getByRole("main");
    await within(main).findByRole("heading", { name: reportJson.title });
    expect(within(main).queryByRole("button", { name: "Accept" })).toBeNull();
    expect(within(main).queryByRole("button", { name: "Return with note…" })).toBeNull();
    expect(
      within(main)
        .getAllByRole("tab")
        .map((tab) => tab.textContent),
    ).toEqual(["Claims", "Standards", "Sources"]);
    // a Process link falls back to Claims
    expect(screen.getByRole("tab", { name: "Claims" })).toHaveAttribute("aria-selected", "true");
    expect(
      within(main).getByText(/written outside Corelata, checked against the standards/),
    ).toBeInTheDocument();
    await user.click(within(main).getByRole("button", { name: "Download" }));
    expect(screen.getByRole("menuitem", { name: "Standards sheet (CSV)" })).toHaveAttribute(
      "href",
      `/api/runs/${RUN_ID}/exports/findings.csv`,
    );
  });

  it("counts the analyst's edits, flags a removed claim a key judgment rested on, and marks each edited claim (CRL-168)", async () => {
    const DELIVERED = "44444444-4444-4444-4444-444444444444";
    serveReview({
      ...reportJson,
      metadata: {
        ...reportJson.metadata,
        edits: {
          unchanged: 1,
          edited: 1,
          added: 0,
          removed: 1,
          sentences: [
            {
              text: reportJson.claims[0]!.text,
              origin: "model",
              claim_id: "c1",
              parent_claim_id: "c1",
            },
            {
              text: reportJson.claims[1]!.text,
              origin: "analyst_edited",
              claim_id: "c3",
              parent_claim_id: "c2",
            },
          ],
          removed_claims: [
            { claim_id: "c0", text: "Grain exports will grow.", key_judgment: true },
            { claim_id: "c4", text: "Rail links are slow.", key_judgment: false },
          ],
        },
      },
    });
    server.use(
      http.get(`*/api/runs/${RUN_ID}`, () =>
        HttpResponse.json(
          runProgress({
            state: "completed",
            status: "clean",
            kind: "check",
            report_source_id: "s-report",
            derived_from_run_id: DELIVERED,
            max_iterations: 0,
          }),
        ),
      ),
    );
    renderApp(`/runs/${RUN_ID}/review`);
    const main = screen.getByRole("main");
    const edits = await within(main).findByRole("region", { name: "Analyst's edits" });
    expect(within(edits).getByRole("link", { name: "Corelata delivered" })).toHaveAttribute(
      "href",
      `/runs/${DELIVERED}/review`,
    );
    expect(
      await within(edits).findByText("1 unchanged, 1 edited, 0 added, 1 removed"),
    ).toBeInTheDocument();
    const flagged = within(edits).getByRole("list", {
      name: "Removed claims a key judgment rested on",
    });
    expect(
      within(flagged)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["c0 Grain exports will grow."]);
    expect(within(main).queryByText(/written outside Corelata/)).toBeNull();
    const claims = await within(main).findByRole("list", { name: "Claims" });
    const [delivered, edited] = within(claims).getAllByRole("button");
    expect(delivered).not.toHaveTextContent("by the analyst");
    expect(edited).toHaveTextContent("Edited by the analyst");
    expectNoEngineWords(main);
  });

  it("still counts the analyst's edits once the delivered run is deleted (CRL-168)", async () => {
    serveReview({
      ...reportJson,
      metadata: {
        ...reportJson.metadata,
        edits: { unchanged: 2, edited: 0, added: 1, removed: 0, sentences: [] },
      },
    });
    server.use(
      http.get(`*/api/runs/${RUN_ID}`, () =>
        HttpResponse.json(
          runProgress({
            state: "completed",
            status: "clean",
            kind: "check",
            report_source_id: "s-report",
            derived_from_run_id: null,
            max_iterations: 0,
          }),
        ),
      ),
    );
    renderApp(`/runs/${RUN_ID}/review`);
    const main = screen.getByRole("main");
    const edits = await within(main).findByRole("region", { name: "Analyst's edits" });
    expect(
      within(edits).getByText("2 unchanged, 0 edited, 1 added, 0 removed"),
    ).toBeInTheDocument();
    expect(within(edits).queryByRole("link")).toBeNull();
    expect(within(edits).getByText(/since deleted/)).toBeInTheDocument();
    expect(within(main).queryByText(/written outside Corelata/)).toBeNull();
  });

  it("keeps the Claims, Standards and Sources tabs working, in plain words", async () => {
    serveCheck();
    const { user } = renderApp(`/runs/${RUN_ID}/review?claim=c3`);
    const main = screen.getByRole("main");
    await within(main).findByRole("region", { name: "Evidence for claim c3" });
    expectNoEngineWords(main);
    await user.click(screen.getByRole("tab", { name: "Standards" }));
    await within(main).findByRole("list", { name: "Met and not applicable" });
    expectNoEngineWords(main);
    await user.click(screen.getByRole("tab", { name: "Sources" }));
    expect(screen.getByRole("tab", { name: "Sources" })).toHaveAttribute("aria-selected", "true");
  }, 15_000);
});

it("opens the standards not met from the banner", async () => {
  serveReview({
    ...reportJson,
    metadata: { ...reportJson.metadata, status: "findings_open", open_findings: ["icd203.tc.8@1"] },
  });
  const { router, user } = renderApp(`/runs/${RUN_ID}/review`);
  await screen.findByRole("status", { name: "Where the review stands" });
  await user.click(await within(banner()).findByRole("button", { name: "Show them" }));
  expect(router.state.location.search).toBe("?tab=audit");
  expect(screen.getByRole("tab", { name: "Standards" })).toHaveAttribute("aria-selected", "true");
});

it("shows no engine word in the header, the banner, the claims and the standards (M18 spec §4)", async () => {
  serveReview();
  const { user } = renderApp(`/runs/${RUN_ID}/review?claim=c3`);
  const main = screen.getByRole("main");
  await within(main).findByRole("region", { name: "Evidence for claim c3" });
  expectNoEngineWords(main);
  await user.click(screen.getByRole("tab", { name: "Standards" }));
  await within(main).findByRole("list", { name: "Met and not applicable" });
  expectNoEngineWords(main);
}, 15_000);

// R-M18-27: the screen's "not met" is the engine's open_findings, the latest blocking and major
// fails; a minor fail leaves the report clean and is listed under Minor issues.
function servePlainWords(severity: "major" | "minor") {
  const rule = { ...resolvedPack.rules[0]!, id: "icd203.as.4", title: "Plain words", severity };
  const plain = {
    ...findings[1]!,
    rule_id: rule.id,
    verdict: "fail" as const,
    severity,
    evidence: "Paragraph 2 uses jargon.",
  };
  const open = severity === "minor" ? [] : [`${rule.id}@1`];
  serveReview({
    ...reportJson,
    metadata: {
      ...reportJson.metadata,
      status: open.length > 0 ? "findings_open" : "clean",
      open_findings: open,
    },
  });
  server.use(
    http.get(`*/api/runs/${RUN_ID}/findings`, () => HttpResponse.json([...findings, plain])),
    http.get("*/api/packs/icd203-base/resolved", () =>
      HttpResponse.json({ ...resolvedPack, rules: [...resolvedPack.rules, rule] }),
    ),
  );
}

it("calls a report with only a minor fail clean, says so, and lists it under Minor issues", async () => {
  servePlainWords("minor");
  const { user } = renderApp(`/runs/${RUN_ID}/review`);
  const main = screen.getByRole("main");
  await within(main).findByRole("heading", { name: reportJson.title });
  expect(within(main).getByText("Meets the standards").closest(".pill")).toBeInTheDocument();
  await waitFor(() =>
    expect(banner()).toHaveTextContent(
      "Ready to review. Every blocking and major standard that could be checked was met. " +
        "1 minor issue is listed under Standards.",
    ),
  );
  await user.click(screen.getByRole("tab", { name: "Standards" }));
  const minor = await within(main).findByRole("list", { name: "Minor issues" });
  expect(within(minor).getByRole("listitem")).toHaveTextContent("Plain words");
  expect(within(minor).getByRole("listitem")).toHaveTextContent("Minor");
  expect(within(main).queryByRole("list", { name: "Not met" })).toBeNull();
  expectNoEngineWords(main);
}, 15_000);

it("lists a major fail under Not met and counts it in the banner", async () => {
  servePlainWords("major");
  const { user } = renderApp(`/runs/${RUN_ID}/review`);
  const main = screen.getByRole("main");
  await within(main).findByRole("heading", { name: reportJson.title });
  expect(within(main).getByText("1 standard not met").closest(".pill")).toBeInTheDocument();
  expect(banner()).toHaveTextContent("Ready to review. 1 standard not met.");
  await user.click(screen.getByRole("tab", { name: "Standards" }));
  const notMet = await within(main).findByRole("list", { name: "Not met" });
  // the tab's Not met group is the same set as the banner's count
  expect(within(notMet).getAllByRole("listitem")).toHaveLength(1);
  expect(within(notMet).getByRole("listitem")).toHaveTextContent("Plain words");
  expect(within(main).queryByRole("list", { name: "Minor issues" })).toBeNull();
}, 15_000);

describe("a returned run whose rerun is being written follows the rerun's stream (CRL-77)", () => {
  const RERUN = "77777777-7777-7777-7777-777777777777";
  let reads: number;
  let review: ReviewState;

  beforeEach(() => {
    reads = 0;
    review = {
      decision: "returned",
      at: "2026-10-13T10:10:00Z",
      actor: "ana",
      child_run_id: RERUN,
      child_state: null,
      child_error: null,
      note: "n",
    };
    FakeEventSource.instances = [];
    setEventSourceFactory((url) => new FakeEventSource(url));
    server.use(
      http.get(`*/api/runs/${RUN_ID}`, () => {
        reads += 1;
        return HttpResponse.json(runProgress({ state: "completed", status: "clean", review }));
      }),
      http.get(`*/api/runs/${RUN_ID}/report`, () => HttpResponse.text(reportHtml)),
      http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () => HttpResponse.json(reportJson)),
      ...tabHandlers,
    );
    // Only the timers TanStack Query polls with: msw and React keep their own scheduling.
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval"] });
  });
  afterEach(() => {
    vi.useRealTimers();
    setEventSourceFactory(undefined);
  });

  const after = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
  const rerun = (state: RunState) =>
    runProgress({ run_id: RERUN, state, status: state === "completed" ? "clean" : null });

  async function open() {
    renderApp(`/runs/${RUN_ID}/review`);
    await after(0);
    await vi.waitFor(() =>
      expect(banner()).toHaveTextContent("The revised report is being written."),
    );
    expect(reads).toBe(1);
  }

  it("reads the run nothing while the rerun streams, and once when it ends", async () => {
    await open();
    const source = FakeEventSource.last();
    expect(source.url).toContain(`/runs/${RERUN}/events`);
    await after(10 * POLL_MS);
    act(() => source.emit("progress", rerun("drafting")));
    await after(10 * POLL_MS);
    expect(reads).toBe(1);
    review = { ...review, child_state: "completed" };
    act(() => source.emit("progress", rerun("completed")));
    await vi.waitFor(() => expect(reads).toBe(2));
    expect(source.closed).toBe(true);
    await vi.waitFor(() => expect(banner()).not.toHaveTextContent("is being written"));
    await after(10 * POLL_MS);
    expect(reads).toBe(2);
  });

  it("reads the run once when the rerun is deleted, and polls while it still says pending", async () => {
    await open();
    act(() => FakeEventSource.last().emit("deleted", {}));
    await vi.waitFor(() => expect(reads).toBe(2));
    // the run still names a rerun being written: no stream follows it now, so the page polls
    await after(POLL_MS);
    await vi.waitFor(() => expect(reads).toBe(3));
    expect(FakeEventSource.instances).toHaveLength(1);
  });

  it("polls when the stream fails", async () => {
    await open();
    act(() => FakeEventSource.last().fail());
    await after(POLL_MS);
    await vi.waitFor(() => expect(reads).toBe(2));
    await after(POLL_MS);
    await vi.waitFor(() => expect(reads).toBe(3));
  });

  it("polls without EventSource", async () => {
    setEventSourceFactory(null);
    await open();
    await after(POLL_MS);
    await vi.waitFor(() => expect(reads).toBe(2));
    expect(FakeEventSource.instances).toHaveLength(0);
  });
});

describe("the value statement (CRL-101)", () => {
  function serveCompleted(value_statement: string) {
    server.use(
      http.get(`*/api/runs/${RUN_ID}`, () =>
        HttpResponse.json(runProgress({ state: "completed", status: "clean", value_statement })),
      ),
      http.get(`*/api/runs/${RUN_ID}/report`, () => HttpResponse.text(reportHtml)),
      http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () => HttpResponse.json(reportJson)),
      ...tabHandlers,
    );
  }

  it("shows what was asked for in the header, under the title", async () => {
    const statement = runProgress().value_statement;
    serveCompleted(statement);
    renderApp(`/runs/${RUN_ID}/review`);
    await screen.findByRole("heading", { name: reportJson.title });
    const header = screen.getByRole("heading", { name: reportJson.title }).closest("header")!;
    const shown = within(header).getByRole("region", { name: "Value statement" });
    expect(within(shown).getByText(statement)).toHaveAttribute("dir", "auto");
    // a short statement needs no fold
    expect(within(shown).queryByRole("button")).toBeNull();
    await screen.findByRole("list", { name: "Claims" });
    expectNoEngineWords(screen.getByRole("main"));
  });

  it("folds a statement longer than three lines, and opens it", async () => {
    fakeOverflow();
    serveCompleted(LONG_STATEMENT);
    const { user } = renderApp(`/runs/${RUN_ID}/review`);
    const shown = await screen.findByRole("region", { name: "Value statement" });
    const text = within(shown).getByText(LONG_STATEMENT);
    const fold = within(shown).getByRole("button", { name: "Show the whole statement" });
    expect(fold).toHaveAttribute("aria-controls", text.id);
    expect(text).toHaveAttribute("data-folded");
    await user.click(fold);
    expect(text).not.toHaveAttribute("data-folded");
    await user.click(within(shown).getByRole("button", { name: "Show less" }));
    expect(text).toHaveAttribute("data-folded");
    await screen.findByRole("list", { name: "Claims" });
  });
});

describe("a revised report (CRL-102)", () => {
  /** The revised report, completed, and its original as `parent` answers (a Response for a
   * failure). */
  function serveRevision(parent: Response | ReturnType<typeof returnedParent>) {
    server.use(
      http.get(`*/api/runs/${RUN_ID}`, () =>
        HttpResponse.json(
          runProgress({ state: "completed", status: "clean", parent_run_id: PARENT_RUN_ID }),
        ),
      ),
      http.get(`*/api/runs/${PARENT_RUN_ID}`, () =>
        parent instanceof Response ? parent : HttpResponse.json(parent),
      ),
      http.get(`*/api/runs/${PARENT_RUN_ID}/exports/report.json`, () =>
        HttpResponse.json(parentReportJson),
      ),
      http.get(`*/api/runs/${RUN_ID}/report`, () => HttpResponse.text(reportHtml)),
      ...tabHandlers,
    );
  }

  const header = () => screen.getByRole("heading", { name: reportJson.title }).closest("header")!;

  it("says it is a revision, links the original's review by its title, and shows the note", async () => {
    serveRevision(returnedParent());
    renderApp(`/runs/${RUN_ID}/review`);
    await screen.findByRole("heading", { name: reportJson.title });
    const original = screen.getByRole("region", { name: "Original report" });
    expect(header()).toContainElement(original);
    const link = await within(original).findByRole("link", { name: parentReportJson.title });
    expect(link).toHaveAttribute("href", `/runs/${PARENT_RUN_ID}/review`);
    expect(link.closest("p")).toHaveTextContent(`Revision of ${parentReportJson.title}`);
    const note = await within(original).findByRole("region", { name: "Note for the writer" });
    expect(within(note).getByText(RETURN_NOTE)).toHaveAttribute("dir", "auto");
    await screen.findByRole("list", { name: "Claims" });
    expectNoEngineWords(screen.getByRole("main"));
  });

  it("shows no note, and no link, when the original is gone", async () => {
    const held = deferred();
    serveRevision(HttpResponse.json({ detail: "run not found" }, { status: 404 }));
    let asked = false;
    server.use(
      http.get(`*/api/runs/${PARENT_RUN_ID}`, async () => {
        asked = true;
        await held.promise;
        return HttpResponse.json({ detail: "run not found" }, { status: 404 });
      }),
    );
    renderApp(`/runs/${RUN_ID}/review`);
    const original = await screen.findByRole("region", { name: "Original report" });
    await waitFor(() => expect(asked).toBe(true));
    // no link to it while it is being read, only to take it back
    expect(within(original).queryByRole("link")).toBeNull();
    held.resolve();
    await waitFor(() =>
      expect(original).toHaveTextContent(
        "Revision of an earlier report that is no longer available.",
      ),
    );
    expect(within(original).queryByRole("link")).toBeNull();
    expect(within(original).queryByText(RETURN_NOTE)).toBeNull();
    expectNoEngineWords(screen.getByRole("main"));
  });

  it("shows no note when the original's decision is no longer the return that made it", async () => {
    serveRevision(
      returnedParent({ review: { decision: "accepted", at: "2026-10-13T11:00:00Z", note: "" } }),
    );
    renderApp(`/runs/${RUN_ID}/review`);
    const original = await screen.findByRole("region", { name: "Original report" });
    expect(
      await within(original).findByRole("link", { name: parentReportJson.title }),
    ).toBeInTheDocument();
    expect(within(original).queryByRole("region", { name: "Note for the writer" })).toBeNull();
  });

  it("says nothing of an original on a report that is not a revision", async () => {
    server.use(
      http.get(`*/api/runs/${RUN_ID}`, () =>
        HttpResponse.json(runProgress({ state: "completed", status: "clean" })),
      ),
      http.get(`*/api/runs/${RUN_ID}/report`, () => HttpResponse.text(reportHtml)),
      ...tabHandlers,
    );
    renderApp(`/runs/${RUN_ID}/review`);
    await screen.findByRole("list", { name: "Claims" });
    expect(screen.queryByRole("region", { name: "Original report" })).toBeNull();
    expect(screen.queryByText(/Revision of/)).toBeNull();
  });
});

describe("the report after a claim is marked (CRL-157)", () => {
  /** The report as served while `checked` claims are checked; with `production` it ends with the
   * section "How this report was produced" (CRL-139), which counts them. */
  const servedHtml = (production: boolean, checked: number) =>
    production
      ? reportHtml.replace(
          "</article>",
          '<section class="appendix"><h2>How this report was produced</h2><ul class="production">' +
            `<li data-claim-ids="">Review: ${checked} of 3 claims checked.</li></ul></section></article>`,
        )
      : reportHtml;

  function serve(production: boolean) {
    let checked = 0;
    const reads: number[] = [];
    server.use(
      http.get(`*/api/runs/${RUN_ID}`, () =>
        HttpResponse.json(runProgress({ state: "completed", status: "findings_open" })),
      ),
      http.get(`*/api/runs/${RUN_ID}/report`, () => {
        reads.push(checked);
        return HttpResponse.text(servedHtml(production, checked));
      }),
      http.put(`*/api/runs/${RUN_ID}/marks/c3`, () => {
        checked = 1;
        const mark = {
          claim_id: "c3",
          mark: "checked" as const,
          comment: "",
          actor: "ana",
          at: "2026-11-26T09:00:00Z",
        };
        return HttpResponse.json(reviewMarks({ marks: [mark], checked: 1 }));
      }),
      ...tabHandlers,
    );
    return reads;
  }

  const srcdoc = () => screen.getByTitle("Report").getAttribute("srcdoc") ?? "";

  async function markC3() {
    const { router, user } = renderApp(`/runs/${RUN_ID}/review?claim=c3`);
    const review = await screen.findByRole("region", { name: "Your review of claim c3" });
    await waitFor(() => expect(screen.getByTitle("Report")).toBeInTheDocument());
    await user.click(within(review).getByRole("button", { name: "Mark checked" }));
    await waitFor(() =>
      expect(within(review).getByRole("status")).toHaveTextContent("Checked by ana"),
    );
    return router;
  }

  it("reads the report again when its profile counts the marks, keeping the claim", async () => {
    const reads = serve(true);
    const router = await markC3();
    await waitFor(() => expect(srcdoc()).toContain("Review: 1 of 3 claims checked."));
    expect(reads).toEqual([0, 1]);
    expect(router.state.location.search).toBe("?claim=c3");
  });

  it("does not read the report again when its profile does not count the marks", async () => {
    const reads = serve(false);
    await markC3();
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(reads).toEqual([0]);
  });
});
