import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { reportJson as report, RUN_ID, runTrace } from "../../test/fixtures";
import { renderWithClient } from "../../test/render";
import { server } from "../../test/server";
import { expectNoEngineWords } from "../../test/engine-words";
import { referenceLines, SourcesTab } from "./SourcesTab";

/** Each source's part of the table: its own row and, under it, its reference's. */
function sourceRows(table: HTMLElement) {
  return within(table).getAllByRole("rowgroup").slice(1);
}

it("lists the run's sources with kind, units, digest flag and Coglossa run id", async () => {
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(runTrace)));
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  const rows = sourceRows(table);
  expect(rows).toHaveLength(2);
  expect(rows[0]).toHaveTextContent("port.txt");
  expect(rows[0]).toHaveTextContent("3 units");
  expect(rows[0]).toHaveTextContent("aaaaaaaaaaaa");
  expect(within(rows[0]!).getByTitle("a".repeat(64))).toHaveTextContent("aaaaaaaaaaaa");
  expect(rows[1]).toHaveTextContent("cccccccccccc");
  expect(within(table).getByRole("columnheader", { name: "SHA-256" })).toBeInTheDocument();
  expect(rows[1]).toHaveTextContent("Coglossa run run-42");
  expect(rows[1]).toHaveTextContent("Coglossa reliability tier B; summarised before drafting");
  expect(screen.getByText(/Standards pack icd203-base \(bbbbbbbbbbbb\)/)).toBeInTheDocument();
});

it("shows a trace error", async () => {
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () =>
      HttpResponse.json({ detail: "run not found" }, { status: 404 }),
    ),
  );
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("run not found");
});

it("shows the profile, a missing Coglossa run id and singular units", async () => {
  const trace = {
    ...runTrace,
    summary: {
      ...runTrace.summary,
      profile: "brief",
      sources: [
        { ...runTrace.summary.sources[1]!, coglossa_run_id: null, units: 1, digested: false },
      ],
    },
  };
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)));
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  const row = sourceRows(table)[0]!;
  expect(row).toHaveTextContent("Coglossa run ?");
  expect(row).toHaveTextContent("Coglossa reliability tier B");
  expect(row).not.toHaveTextContent(";");
  expect(row).toHaveTextContent("1 unit");
  expect(row).not.toHaveTextContent("1 units");
  expect(screen.getByText(/team profile brief/)).toBeInTheDocument();
});

it("says when a source's text was recovered by OCR, alongside the summary note", async () => {
  const [plain, coglossa] = runTrace.summary.sources;
  const trace = {
    ...runTrace,
    summary: {
      ...runTrace.summary,
      sources: [
        { ...plain!, name: "scan.pdf", format: "pdf", ocr_pages: 1 },
        { ...coglossa!, ocr_pages: 3, ocr_pictures: 2 },
        { ...plain!, name: "photo.png", format: "png", ocr_pictures: 1 },
      ],
    },
  };
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)));
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  const rows = sourceRows(table);
  expect(rows[0]).toHaveTextContent("text recovered by OCR (1 page)");
  expect(rows[0]).not.toHaveTextContent("summarised");
  expect(rows[1]).toHaveTextContent(
    "summarised before drafting; text recovered by OCR (3 pages, 2 pictures)",
  );
  expect(rows[2]).toHaveTextContent("text recovered by OCR (1 picture)"); // CRL-174
  expectNoEngineWords(table);
});

it("flags passages that read as instructions to an AI and hidden passages (CRL-137)", async () => {
  const [plain, coglossa] = runTrace.summary.sources;
  const trace = {
    ...runTrace,
    summary: {
      ...runTrace.summary,
      sources: [
        { ...plain!, name: "page.html", format: "html", suspect_units: 1, hidden_units: 2 },
        { ...coglossa!, suspect_units: 3, hidden_units: 1 },
      ],
    },
  };
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)));
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  const rows = sourceRows(table);
  expect(within(rows[0]!).getByText("1 passage read as instructions to an AI")).toHaveClass(
    "badge",
  );
  expect(within(rows[0]!).getByText("2 hidden passages withheld from the models")).toHaveClass(
    "badge",
  );
  expect(rows[1]).toHaveTextContent(
    "Coglossa reliability tier B; summarised before drafting" +
      "3 passages read as instructions to an AI" +
      "1 hidden passage withheld from the models",
  );
});

it("says which sources repeat each other's passages (CRL-277)", async () => {
  const [plain, coglossa] = runTrace.summary.sources;
  const trace = {
    ...runTrace,
    summary: {
      ...runTrace.summary,
      sources: [
        { ...plain!, overlaps: [{ source_id: coglossa!.id, passages: 3 }] },
        { ...coglossa!, overlaps: [{ source_id: plain!.id, passages: 1 }] },
        { ...plain!, id: "src3", overlaps: [{ source_id: "src9", passages: 2 }] },
      ],
    },
  };
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)));
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  const rows = sourceRows(table);
  expect(rows[0]).toHaveTextContent(`shares 3 passages with ${coglossa!.name} (${coglossa!.id})`);
  expect(rows[1]).toHaveTextContent(
    "Coglossa reliability tier B; summarised before drafting; " +
      `shares 1 passage with ${plain!.name} (${plain!.id})`,
  );
  expect(rows[2]).toHaveTextContent("shares 2 passages with src9");
  expectNoEngineWords(table);
});

it("shows no flag for a source with nothing hidden or suspect", async () => {
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(runTrace)));
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  expect(table.querySelector(".source-flag")).toBeNull();
});

it("labels each value of a source's reference as stated by the analyst or inferred (CRL-138)", async () => {
  const [plain, coglossa] = runTrace.summary.sources;
  const trace = {
    ...runTrace,
    summary: {
      ...runTrace.summary,
      sources: [{ ...plain!, stated: { origin: "Varna Port Authority" } }, coglossa!],
    },
  };
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)));
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  const rows = sourceRows(table);
  await within(rows[0]!).findByText("Varna Port Authority");
  const lines = [...rows[0]!.querySelectorAll(".reference-line")].map((l) => l.textContent);
  expect(lines).toEqual([
    "Descriptor: official government publication inferred by model",
    "Reliability: The authority's own figures. inferred by model",
    "Origin: Varna Port Authority stated by analyst",
    "Access: direct inferred by model",
  ]);
  expect(within(rows[0]!).getByText("stated by analyst")).toHaveClass("badge");
  expect(rows[1]).toHaveTextContent("Descriptor: translated document inferred by model");
  expect(rows[1]).not.toHaveTextContent("Reliability");
  expectNoEngineWords(table);
});

it("gives a source's reference a row of its own, in a region that scrolls (CRL-324)", async () => {
  const [plain, coglossa] = runTrace.summary.sources;
  const bare = { ...plain!, id: "src3", name: "bare.txt" };
  const trace = {
    ...runTrace,
    summary: { ...runTrace.summary, sources: [plain!, coglossa!, bare] },
  };
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)));
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const region = await screen.findByRole("region", { name: "Sources, scrollable" });
  expect(region).toHaveAttribute("tabindex", "0"); // a keyboard can scroll it
  const table = within(region).getByRole("table", { name: "Sources" });
  expect(within(table).queryByRole("columnheader", { name: "Source reference" })).toBeNull();
  await within(table).findByText("official government publication");
  const [first, , last] = sourceRows(table);
  const [own, reference] = within(first!).getAllByRole("row");
  expect(own).toHaveTextContent("port.txt");
  expect(own).not.toHaveTextContent("Descriptor");
  expect(within(reference!).getByRole("rowheader", { name: "Source reference" })).toBeVisible();
  expect(reference).toHaveTextContent("Descriptor: official government publication");
  // the reference spans every column its heading does not
  const width = within(table).getAllByRole("columnheader").length;
  expect(within(reference!).getByRole("cell")).toHaveAttribute("colspan", String(width - 1));
  expect(within(last!).getAllByRole("row")).toHaveLength(1); // nothing to say, no empty row
});

it("shows how a source's text was made, by record and by the analyst (CRL-278)", async () => {
  const [plain, coglossa] = runTrace.summary.sources;
  const made = "translated by Coglossa 0.6.0, Coglossa run run-42, models not recorded";
  const trace = {
    ...runTrace,
    summary: {
      ...runTrace.summary,
      sources: [
        { ...plain!, processing: "transcript", stated: { processing: "Whisper large-v3" } },
        { ...coglossa!, processing: made },
        { ...plain!, id: "src3" },
      ],
    },
  };
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)));
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  const rows = sourceRows(table);
  expect(rows[0]).toHaveTextContent("Processing: transcript recorded by Corelata");
  expect(rows[0]).toHaveTextContent("Processing: Whisper large-v3 stated by analyst");
  expect(rows[1]).toHaveTextContent(`Processing: ${made} recorded by Corelata`);
  expect(rows[1]).not.toHaveTextContent("stated by analyst");
  expect(rows[2]).not.toHaveTextContent("Processing");
  expectNoEngineWords(table);
});

it("shows only the analyst's values for a run without a report", async () => {
  const [plain, coglossa] = runTrace.summary.sources;
  const trace = {
    ...runTrace,
    summary: {
      ...runTrace.summary,
      state: "failed" as const,
      status: null,
      sources: [{ ...plain!, stated: { access: "indirect" } }, coglossa!],
    },
  };
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)));
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  const rows = sourceRows(table);
  expect(rows[0]).toHaveTextContent("Access: indirect stated by analyst");
  expect(rows[1]!.querySelector(".reference-line")).toBeNull();
});

it("labels a stated value the report does not carry as the model's", () => {
  expect(
    referenceLines(
      { source_id: "src1", descriptor: "x", reliability_note: "" },
      { descriptor: "y" },
    ),
  ).toEqual([{ label: "Descriptor", value: "x", byAnalyst: false }]);
  expect(referenceLines(undefined, undefined)).toEqual([]);
});

it("shows each source's stated marking and which source set the report's (CRL-169)", async () => {
  const [plain, coglossa] = runTrace.summary.sources;
  const trace = {
    ...runTrace,
    summary: {
      ...runTrace.summary,
      sources: [
        { ...plain!, stated: { handling_marking: "SECRET" } },
        { ...coglossa!, stated: { handling_marking: "CUI" } },
      ],
    },
  };
  const marking = {
    marking: "SECRET",
    source_id: plain!.id,
    rule: "most restrictive stated marking among all the run's sources",
    sources: { [plain!.id]: "SECRET", [coglossa!.id]: "CUI" },
  };
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () =>
      HttpResponse.json({ ...report, metadata: { ...report.metadata, marking } }),
    ),
  );
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const note = await screen.findByText(/set by/);
  expect(note).toHaveTextContent(
    `Handling marking SECRET, set by port.txt (${plain!.id}): the most restrictive stated ` +
      "marking among all the run's sources.",
  );
  const table = screen.getByRole("table", { name: "Sources" });
  const rows = sourceRows(table);
  expect(rows[0]).toHaveTextContent(
    "Handling marking: SECRET stated by analyst sets the report's marking",
  );
  expect(rows[1]).toHaveTextContent("Handling marking: CUI stated by analyst");
  expect(rows[1]).not.toHaveTextContent("sets the report's marking");
  expect(table).not.toHaveTextContent("not used for the report's marking");
  expectNoEngineWords(table);
});

it("names the earlier report that set the report's marking (CRL-169)", async () => {
  const [plain] = runTrace.summary.sources;
  const earlier = {
    run_id: "r-earlier",
    title: "Varna capacity",
    accepted_at: "2026-11-12T09:00:00Z",
    cut: false,
    key_judgments: [],
    handling_marking: "SECRET",
  };
  const trace = {
    ...runTrace,
    summary: {
      ...runTrace.summary,
      sources: [{ ...plain!, stated: { handling_marking: "CUI" } }],
      prior_reports: [earlier],
    },
  };
  const rule =
    "most restrictive stated marking among all the run's sources and the earlier reports";
  const marking = {
    marking: "SECRET",
    source_id: null,
    rule,
    sources: { [plain!.id]: "CUI" },
    prior_reports: { "r-earlier": "SECRET" },
    prior_report_id: "r-earlier",
  };
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () =>
      HttpResponse.json({ ...report, metadata: { ...report.metadata, marking } }),
    ),
  );
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  expect(await screen.findByText(/set by/)).toHaveTextContent(
    `Handling marking SECRET, set by the earlier report Varna capacity (r-earlier): the ${rule}.`,
  );
  const table = screen.getByRole("table", { name: "Sources" });
  expect(table).toHaveTextContent("Handling marking: CUI stated by analyst");
  expect(table).not.toHaveTextContent("sets the report's marking");
});

it("names an earlier report by its id when the trace does not list it", async () => {
  const marking = {
    marking: "SECRET",
    source_id: null,
    rule: "r",
    sources: {},
    prior_reports: { "r-gone": "SECRET" },
    prior_report_id: "r-gone",
  };
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(runTrace)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () =>
      HttpResponse.json({ ...report, metadata: { ...report.metadata, marking } }),
    ),
  );
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  expect(await screen.findByText(/set by/)).toHaveTextContent(
    "Handling marking SECRET, set by the earlier report r-gone (r-gone): the r.",
  );
});

it("says a stated marking did not set the report's when the marking was not derived", async () => {
  const [plain] = runTrace.summary.sources;
  const trace = {
    ...runTrace,
    summary: {
      ...runTrace.summary,
      sources: [{ ...plain!, stated: { handling_marking: "UNCLASSIFIED" } }],
    },
  };
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () => HttpResponse.json(report)),
  );
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  const row = sourceRows(table)[0]!;
  expect(await within(row).findByText("not used for the report's marking")).toBeInTheDocument();
  expect(row).toHaveTextContent(
    "Handling marking: UNCLASSIFIED stated by analyst not used for the report's marking",
  );
  expect(screen.queryByText(/set by/)).toBeNull();
  expectNoEngineWords(table);
});

it("does not say a stated marking went unused in a check of an edited report (CRL-278)", async () => {
  // the check keeps the delivered report's marking, which these stated markings may have set
  const [plain] = runTrace.summary.sources;
  const trace = {
    ...runTrace,
    summary: {
      ...runTrace.summary,
      sources: [{ ...plain!, stated: { handling_marking: "SECRET" } }],
    },
  };
  const edits = { unchanged: 2, edited: 0, added: 1, removed: 0, sentences: [] };
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () =>
      HttpResponse.json({ ...report, metadata: { ...report.metadata, edits } }),
    ),
  );
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  expect((await within(table).findAllByText("inferred by model")).length).toBeGreaterThan(0);
  expect(table).toHaveTextContent("Handling marking: SECRET stated by analyst");
  expect(table).not.toHaveTextContent("not used for the report's marking");
});

it("names the source by its id when the trace does not list it", async () => {
  const marking = { marking: "SECRET", source_id: "src9", rule: "r", sources: {} };
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(runTrace)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () =>
      HttpResponse.json({ ...report, metadata: { ...report.metadata, marking } }),
    ),
  );
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  expect(await screen.findByText(/set by/)).toHaveTextContent(
    "Handling marking SECRET, set by src9 (src9): the r.",
  );
});

it("names the returned report that set a rerun's marking, and its marking (CRL-169)", async () => {
  const [plain] = runTrace.summary.sources;
  const trace = {
    ...runTrace,
    summary: {
      ...runTrace.summary,
      sources: [{ ...plain!, stated: { handling_marking: "CUI" } }],
    },
  };
  const rule =
    "most restrictive stated marking among all the run's sources and the returned report this " +
    "run revises";
  const marking = {
    marking: "SECRET",
    source_id: null,
    rule,
    sources: { [plain!.id]: "CUI" },
    returned_report_id: "r-returned",
    returned_report_marking: "SECRET",
  };
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () =>
      HttpResponse.json({ ...report, metadata: { ...report.metadata, marking } }),
    ),
  );
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  expect(await screen.findByText(/set by/)).toHaveTextContent(
    `Handling marking SECRET, set by the returned report (r-returned): the ${rule}. The ` +
      "returned report (r-returned), whose disputed claims the writer read, is marked SECRET.",
  );
  const table = screen.getByRole("table", { name: "Sources" });
  expect(table).not.toHaveTextContent("sets the report's marking");
});

it("names a returned report the banner counted when a source decided", async () => {
  const [plain] = runTrace.summary.sources;
  const marking = {
    marking: "SECRET",
    source_id: plain!.id,
    rule: "r",
    sources: { [plain!.id]: "SECRET" },
    returned_report_id: "r-returned",
    returned_report_marking: "CUI",
  };
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(runTrace)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () =>
      HttpResponse.json({ ...report, metadata: { ...report.metadata, marking } }),
    ),
  );
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  expect(await screen.findByText(/set by/)).toHaveTextContent(
    `Handling marking SECRET, set by port.txt (${plain!.id}): the r. The returned report ` +
      "(r-returned), whose disputed claims the writer read, is marked CUI.",
  );
});

it("says who uploaded each source and who last stated its details (CRL-319)", async () => {
  const [plain, coglossa] = runTrace.summary.sources;
  const trace = {
    ...runTrace,
    summary: {
      ...runTrace.summary,
      sources: [
        { ...plain!, uploaded_by: "ana", stated_by: "ben", stated: { origin: "Varna Daily" } },
        { ...coglossa!, uploaded_by: "ana" },
        { ...plain!, id: "src3" },
      ],
    },
  };
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)));
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const rows = sourceRows(await screen.findByRole("table", { name: "Sources" }));
  expect(rows[0]).toHaveTextContent("Uploaded by: ana");
  expect(rows[0]).toHaveTextContent("Details last stated by: ben");
  expect(rows[1]).toHaveTextContent("Uploaded by: ana");
  expect(rows[1]).not.toHaveTextContent("Details last stated by");
  expect(rows[2]).not.toHaveTextContent("Uploaded by");
});

it("names who stated details the report does not use, with no uploader known (CRL-319)", async () => {
  // the pack asks for no source details, so the report's entry leaves the stated origin out
  const entry = { source_id: "src3", descriptor: "", reliability_note: "" };
  const plain = runTrace.summary.sources[0]!;
  const sources = [{ ...plain, id: "src3", stated_by: "ben", stated: { origin: "Varna Daily" } }];
  const trace = { ...runTrace, summary: { ...runTrace.summary, sources } };
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)),
    http.get(`*/api/runs/${RUN_ID}/exports/report.json`, () =>
      HttpResponse.json({ ...report, sources: [entry] }),
    ),
  );
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  await waitFor(() => expect(table).not.toHaveTextContent("Varna Daily")); // the report is read
  expect(table).toHaveTextContent("Details last stated by: ben");
});
