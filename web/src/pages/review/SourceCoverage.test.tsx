import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { CoverageCounts, PassageView, RunTrace, SourcePassages } from "../../api/types";
import { deferred } from "../../test/deferred";
import { expectNoEngineWords } from "../../test/engine-words";
import { RUN_ID, runTrace } from "../../test/fixtures";
import { renderWithClient } from "../../test/render";
import { server } from "../../test/server";
import { coverageText } from "./SourceCoverage";
import { SourcesTab } from "./SourcesTab";

const COUNTS: CoverageCounts[] = [
  {
    source_id: "src1",
    passages: 3,
    cited: 1,
    read: 1,
    not_read_summarised: 0,
    not_read_withheld: 1,
    hidden: 1,
    suspect_uncited: 1,
    ordered_by: "document",
  },
  {
    source_id: "src2",
    passages: 2,
    cited: 0,
    read: 0,
    not_read_summarised: 2,
    not_read_withheld: 0,
    hidden: 0,
    suspect_uncited: 0,
    ordered_by: "ranker",
  },
];

function traceWith(coverage: CoverageCounts[] | undefined): RunTrace {
  return { ...runTrace, summary: { ...runTrace.summary, coverage } };
}

function page(
  sourceId: string,
  which: "read" | "not_read",
  items: PassageView[],
  total = items.length,
  offset = 0,
): SourcePassages {
  return { source_id: sourceId, which, total, offset, ordered_by: "document", items };
}

const READ: PassageView = { ref: "src1/u2", locator: "para 2", text: "Grain moves through Varna." };
const WITHHELD: PassageView = {
  ref: "src1/u3",
  locator: "para 3",
  text: "A long table of tonnage.",
  why: "withheld",
};

/** A source's uncited-passages disclosure, by its summary's whole text. */
function findSummary(text: RegExp) {
  return screen.findByText((_, el) => el?.tagName === "SUMMARY" && text.test(el.textContent ?? ""));
}

function coverageList(name: string): Element | null {
  return (
    [...document.querySelectorAll("details.coverage > summary")].find((el) =>
      el.textContent?.includes(name),
    ) ?? null
  );
}

type Seen = { source: string; which: string | null; offset: string | null };

function serve(coverage: CoverageCounts[] | undefined, pages: Record<string, SourcePassages[]>) {
  const seen: Seen[] = [];
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(traceWith(coverage))),
    http.get(`*/api/runs/${RUN_ID}/sources/:source/passages`, ({ params, request }) => {
      const url = new URL(request.url);
      const which = url.searchParams.get("which");
      const offset = url.searchParams.get("offset");
      seen.push({ source: String(params.source), which, offset });
      const list = pages[`${String(params.source)}:${which}`] ?? [];
      const found = list.find((p) => String(p.offset) === offset);
      return found
        ? HttpResponse.json(found)
        : HttpResponse.json({ detail: "no passage coverage" }, { status: 404 });
    }),
  );
  return seen;
}

it("says how many passages each source has cited, in a column of its own", async () => {
  serve(COUNTS, {});
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  expect(within(table).getByRole("columnheader", { name: "Cited" })).toBeInTheDocument();
  // CRL-324: a source is a rowgroup, whose reference row arrives with the report
  const sources = within(table).getAllByRole("rowgroup").slice(1);
  expect(sources[0]).toHaveTextContent("1 of 3 passages cited");
  expect(sources[1]).toHaveTextContent("0 of 2 passages cited");
  const heading = await within(sources[0]!).findByRole("rowheader", { name: "Source reference" });
  const width = within(table).getAllByRole("columnheader").length;
  expect(width).toBe(6);
  expect(within(heading.closest("tr")!).getByRole("cell")).toHaveAttribute(
    "colspan",
    String(width - 1),
  );
  expect(coverageText({ ...COUNTS[0]!, passages: 1 })).toBe("1 of 1 passage cited");
  expectNoEngineWords(table);
  expectNoEngineWords(screen.getByRole("note", { name: "Sources not cited" }));
});

it("calls out a source the report cites nothing of at the top of the tab", async () => {
  serve(COUNTS, {});
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const notice = await screen.findByRole("note", { name: "Sources not cited" });
  expect(notice).toHaveTextContent(
    "The report cites no passage of this source:letter.coglossa.json (src2) (2 passages)",
  );
  const tab = notice.parentElement!;
  expect(tab.firstElementChild).toBe(notice);
});

it("names a source with no passage a claim could rest on, and says why", async () => {
  const none = { ...COUNTS[1]!, passages: 0, not_read_summarised: 0, hidden: 2 };
  serve([{ ...COUNTS[0]!, cited: 0 }, none], {});
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const notice = await screen.findByRole("note", { name: "Sources not cited" });
  expect(notice).toHaveTextContent("The report cites no passage of these sources:");
  expect(notice).toHaveTextContent("port.txt (src1) (3 passages)");
  expect(notice).toHaveTextContent(
    "letter.coglossa.json (src2): it has no passage a claim could rest on (each is hidden or reads as instructions to an AI)",
  );
  // nothing uncited to list for it
  expect(coverageList("letter.coglossa.json")).toBeNull();
});

it("shows no notice, column or list when every source is cited, or none was recorded", async () => {
  serve([{ ...COUNTS[0]!, cited: 3, read: 0, not_read_withheld: 0 }], {});
  const { unmount } = renderWithClient(<SourcesTab runId={RUN_ID} />);
  await screen.findByRole("table", { name: "Sources" });
  expect(screen.queryByRole("note")).toBeNull();
  expect(screen.getByRole("columnheader", { name: "Cited" })).toBeInTheDocument();
  expect(document.querySelector("details.coverage")).toBeNull();
  expect(screen.queryByRole("region", { name: "Passages not cited" })).toBeNull();
  unmount();
  serve(undefined, {});
  renderWithClient(<SourcesTab runId={RUN_ID} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  expect(within(table).queryByRole("columnheader", { name: "Cited" })).toBeNull();
  expect(screen.queryByRole("region", { name: "Passages not cited" })).toBeNull();
  expect(screen.queryByRole("note")).toBeNull();
});

it("loads a source's passages only when its list is opened, and filters them", async () => {
  const seen = serve(COUNTS, {
    "src1:read": [page("src1", "read", [READ])],
    "src1:not_read": [page("src1", "not_read", [WITHHELD])],
  });
  const { user } = renderWithClient(<SourcesTab runId={RUN_ID} />);
  const summary = await findSummary(/Passages of port/);
  expect(summary).toHaveTextContent("Passages of port.txt not cited (2)");
  expect(seen).toEqual([]);
  await user.click(summary);
  const filter = await screen.findByRole("radiogroup", { name: "Show" });
  expect(within(filter).getByRole("radio", { name: "Read, not cited (1)" })).toBeChecked();
  expect(
    screen.getByText(/A model read these passages in full; no claim cites them\./),
  ).toHaveTextContent(
    "In the order of the source. Not listed: 1 hidden passage, 1 passage read as instructions to an AI.",
  );
  const read = await screen.findByRole("list", { name: "Read, not cited" });
  expect(within(read).getAllByRole("listitem")).toHaveLength(1);
  expect(seen).toEqual([{ source: "src1", which: "read", offset: "0" }]);
  // each passage opens in place
  const passage = within(read).getByText("src1/u2").closest("summary")!;
  expect(passage).toHaveTextContent("src1/u2 para 2");
  await user.click(passage);
  expect(within(read).getByText("Grain moves through Varna.")).toBeVisible();
  await user.click(within(filter).getByRole("radio", { name: "Not read (1)" }));
  const unread = await screen.findByRole("list", { name: "Not read" });
  expect(unread).toHaveTextContent("src1/u3 para 3 · left out for length");
  expect(screen.getByText(/No model read these passages in full\./)).toBeInTheDocument();
  expect(seen.map((s) => s.which)).toEqual(["read", "not_read"]);
  // the hidden and the uncited instruction passages appear in neither list
  expect(document.body).not.toHaveTextContent("src1/u4");
  expectNoEngineWords(screen.getByRole("region", { name: "Passages not cited" }));
});

it("orders by score with a ranker, says why a passage was not read, and pages on", async () => {
  const first = Array.from({ length: 50 }, (_, i) => ({
    ref: `src2/u${i + 1}`,
    locator: `para ${i + 1}`,
    text: `Passage ${i + 1}.`,
    score: 0.9 - i / 100,
    why: "summarised" as const,
  }));
  // CRL-220: a passage the ranking did not score shows no score, never "score 0"
  const last: PassageView[] = [
    { ref: "src2/u51", locator: "para 51", text: "Passage 51.", why: "summarised" },
  ];
  const seen = serve(COUNTS, {
    "src2:not_read": [page("src2", "not_read", first, 51), page("src2", "not_read", last, 51, 50)],
  });
  const { user } = renderWithClient(<SourcesTab runId={RUN_ID} />);
  await user.click(await findSummary(/Passages of letter/));
  // nothing was read in full, so the list opens on what was not
  const filter = await screen.findByRole("radiogroup", { name: "Show" });
  expect(within(filter).getByRole("radio", { name: "Not read (2)" })).toBeChecked();
  expect(screen.getByText(/Highest score against the value statement first\./)).toBeInTheDocument();
  const list = await screen.findByRole("list", { name: "Not read" });
  expect(within(list).getAllByRole("listitem")).toHaveLength(50);
  expect(within(list).getAllByRole("listitem")[0]).toHaveTextContent(
    "src2/u1 para 1 · score 0.9 · known only from its source's summary",
  );
  await user.click(screen.getByRole("button", { name: "Show more" }));
  await waitFor(() => expect(within(list).getAllByRole("listitem")).toHaveLength(51));
  const unscoredItem = within(list).getAllByRole("listitem")[50]!;
  expect(unscoredItem).toHaveTextContent("src2/u51 para 51 · known only from its source's summary");
  expect(unscoredItem).not.toHaveTextContent("score");
  expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
  expect(seen.map((s) => s.offset)).toEqual(["0", "50"]);
  await user.click(within(filter).getByRole("radio", { name: "Read, not cited (0)" }));
  expect(await screen.findByText("None.")).toBeInTheDocument();
  expect(seen).toHaveLength(2); // an empty list is not asked for
});

it("says the lexical ordering, and shows a loading state then an error", async () => {
  serve([{ ...COUNTS[0]!, ordered_by: "lexical" }], {});
  const gate = deferred();
  server.use(
    http.get(`*/api/runs/${RUN_ID}/sources/:source/passages`, async () => {
      await gate.promise;
      return HttpResponse.json({ detail: "the server is busy" }, { status: 503 });
    }),
  );
  const { user } = renderWithClient(<SourcesTab runId={RUN_ID} />);
  await user.click(await findSummary(/Passages of port/));
  expect(await screen.findByRole("status")).toHaveTextContent("Loading passages");
  expect(screen.getByText(/the ranking model was unavailable/)).toBeInTheDocument();
  gate.resolve();
  expect(await screen.findByRole("alert")).toHaveTextContent("the server is busy");
});

it("says plainly that a list gone since the tab loaded is no longer available", async () => {
  // CRL-220: the server's own detail for a 404 names the engine's run; the tab says its own
  serve(COUNTS, {});
  server.use(
    http.get(`*/api/runs/${RUN_ID}/sources/:source/passages`, () =>
      HttpResponse.json(
        { detail: `run ${RUN_ID} has no passage coverage for source src1` },
        { status: 404 },
      ),
    ),
  );
  const { user } = renderWithClient(<SourcesTab runId={RUN_ID} />);
  await user.click(await findSummary(/Passages of port/));
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent(
    "These passages are no longer available. Reload the page to see the report as it is now.",
  );
  expect(alert).not.toHaveTextContent("coverage");
  expectNoEngineWords(screen.getByRole("region", { name: "Passages not cited" }));
});

it("closing and reopening a source's list keeps its filter", async () => {
  serve(COUNTS, { "src1:read": [page("src1", "read", [READ])] });
  const { user } = renderWithClient(<SourcesTab runId={RUN_ID} />);
  const summary = await findSummary(/Passages of port/);
  await user.click(summary);
  await screen.findByRole("list", { name: "Read, not cited" });
  await user.click(summary);
  await waitFor(() => expect(screen.queryByRole("radiogroup")).toBeNull());
  await user.click(summary);
  expect(await screen.findByRole("list", { name: "Read, not cited" })).toBeInTheDocument();
});
