import { render, screen, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { Challenge } from "../../api/types";
import { RUN_ID, runTrace } from "../../test/fixtures";
import { renderWithClient } from "../../test/render";
import { server } from "../../test/server";
import { CounterCases } from "./CounterCases";
import { ProcessTab } from "./ProcessTab";

const HEADING = "Counter-cases to the key judgments";
const sources = runTrace.summary.sources;
const source = sources[0]!;

const challenge: Challenge = {
  model: "challenger-model",
  judgments: [
    {
      key_judgment: 1,
      judgment: "It is likely that Varna will expand.",
      counter_case: "The budget covers repairs alone.",
      quotes: [
        { ref: `${source.id}/u2`, text: "funds the repair of berth 4" },
        { ref: "src9/u1", text: "no expansion is planned" },
      ],
    },
    { key_judgment: 2, judgment: "Traffic will rise.", counter_case: "", quotes: [] },
    {
      key_judgment: 3,
      judgment: "Tariffs will hold.",
      counter_case: "",
      quotes: [],
      error: "server down",
    },
  ],
};

it("shows each key judgment's counter-case with the passages it quotes", () => {
  render(<CounterCases challenge={challenge} sources={sources} />);
  expect(screen.getByRole("heading", { name: HEADING })).toBeInTheDocument();
  expect(screen.getByText(/challenger-model/)).toHaveTextContent(
    "a model's argument and not part of the assessment",
  );
  const table = screen.getByRole("table", { name: HEADING });
  const rows = within(table).getAllByRole("row");
  expect(rows).toHaveLength(4);
  expect(within(rows[1]!).getByRole("rowheader")).toHaveTextContent(
    "1. It is likely that Varna will expand.",
  );
  expect(rows[1]).toHaveTextContent("The budget covers repairs alone.");
  const quotes = within(rows[1]!).getAllByRole("listitem");
  expect(quotes[0]).toHaveTextContent(
    `“funds the repair of berth 4” ${source.name} · ${source.id}/u2`,
  );
  // a source the summary does not list: the ref alone
  expect(quotes[1]).toHaveTextContent(/^“no expansion is planned” src9\/u1$/);
});

it("tells a judgment with no counter-case from a call that failed", () => {
  render(<CounterCases challenge={challenge} sources={sources} />);
  const rows = screen.getAllByRole("row");
  expect(rows[2]).toHaveTextContent("The model found no counter-case in the passages it read.");
  expect(rows[3]).toHaveTextContent("No counter-case: the call failed (server down).");
  expect(within(rows[2]!).queryByRole("list")).not.toBeInTheDocument();
});

it("says so when the report has no key judgment, and shows nothing without a challenger", () => {
  const { rerender } = render(
    <CounterCases challenge={{ ...challenge, judgments: [] }} sources={sources} />,
  );
  expect(screen.getByText("The report has no key judgment.")).toBeInTheDocument();
  expect(screen.queryByRole("table")).not.toBeInTheDocument();
  rerender(<CounterCases challenge={undefined} sources={sources} />);
  expect(screen.queryByText(HEADING)).not.toBeInTheDocument();
});

it("is shown on the Process tab when the run had a challenger", async () => {
  const trace = { ...runTrace, summary: { ...runTrace.summary, challenge } };
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)));
  renderWithClient(<ProcessTab runId={RUN_ID} />);
  expect(await screen.findByRole("table", { name: HEADING })).toBeInTheDocument();
});
