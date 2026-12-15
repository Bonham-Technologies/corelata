import { render, screen, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { RankingSummary } from "../../api/types";
import { RUN_ID, runTrace } from "../../test/fixtures";
import { renderWithClient } from "../../test/render";
import { server } from "../../test/server";
import { ProcessTab } from "./ProcessTab";
import { formatScore, RankedPassages, rankingHeading } from "./RankedPassages";

const ranking: RankingSummary = {
  model: "bge-reranker",
  kind: "rerank",
  method: "ranker",
  units: 42,
  gate_units: [
    { ref: "src1/u31", score: 0.912345, rank: 1 },
    { ref: "src1/u1", score: 0, rank: 2 },
  ],
  writer_units: [{ ref: "src2/u24", score: 0.5, rank: 1 }],
};

it("formats a score and names who chose the passages", () => {
  expect(formatScore(0.912345)).toBe("0.9123");
  expect(formatScore(-2)).toBe("-2");
  expect(rankingHeading(ranking)).toBe("Passages chosen by bge-reranker");
  expect(rankingHeading({ ...ranking, method: "lexical" })).toBe(
    "Passages chosen by lexical weighting",
  );
});

it("lists each passage read in full with its rank and score", () => {
  render(<RankedPassages ranking={ranking} />);
  const table = screen.getByRole("table", { name: "Passages chosen by bge-reranker" });
  const rows = within(table).getAllByRole("row");
  expect(rows).toHaveLength(4);
  expect(rows[1]).toHaveTextContent("Checking the value statement1src1/u310.9123");
  expect(rows[3]).toHaveTextContent("Drafting1src2/u240.5");
  expect(screen.getByText(/scored the run's 42 passages/)).toHaveTextContent("beside its digest");
});

it("marks its column headers with a column scope", () => {
  render(<RankedPassages ranking={ranking} />);
  const table = screen.getByRole("table", { name: "Passages chosen by bge-reranker" });
  const cols = within(table).getAllByRole("columnheader");
  expect(cols.map((c) => c.textContent)).toEqual(["Read by", "Rank", "Passage", "Score"]);
  cols.forEach((c) => expect(c).toHaveAttribute("scope", "col"));
});

it("says when the ranker failed and the run fell back", () => {
  render(
    <RankedPassages
      ranking={{ ...ranking, method: "lexical", error: "timeout", writer_units: [] }}
    />,
  );
  expect(
    screen.getByRole("heading", { name: "Passages chosen by lexical weighting" }),
  ).toBeVisible();
  expect(screen.getByText(/The ranker bge-reranker failed \(timeout\)/)).not.toHaveTextContent(
    "beside its digest",
  );
});

it("says so when no passage was chosen, and names no reason it was not given", () => {
  render(
    <RankedPassages
      ranking={{ ...ranking, method: "lexical", gate_units: [], writer_units: [] }}
    />,
  );
  expect(screen.getByText("No passage was read in full by score.")).toBeInTheDocument();
  expect(screen.getByText(/failed \(no reason given\)/)).toBeInTheDocument();
});

it("shows nothing without a ranker", () => {
  const { container } = render(<RankedPassages ranking={undefined} />);
  expect(container).toBeEmptyDOMElement();
});

it("is part of the Process tab", async () => {
  const trace = { ...runTrace, summary: { ...runTrace.summary, ranking } };
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)));
  renderWithClient(<ProcessTab runId={RUN_ID} />);
  expect(
    await screen.findByRole("heading", { name: "Passages chosen by bge-reranker" }),
  ).toBeVisible();
});
