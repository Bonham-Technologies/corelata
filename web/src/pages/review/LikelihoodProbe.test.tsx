import { render, screen, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { LikelihoodProbe } from "../../api/types";
import { RUN_ID, runTrace } from "../../test/fixtures";
import { renderWithClient } from "../../test/render";
import { server } from "../../test/server";
import { describeSamples, LikelihoodProbeTable } from "./LikelihoodProbe";
import { ProcessTab } from "./ProcessTab";

const probe: LikelihoodProbe = {
  model: "auditor-model",
  samples: 3,
  judgments: [
    {
      key_judgment: 1,
      writer_term: "likely",
      masked_text: "It is ___ that Varna will expand.",
      samples: ["likely", "roughly even chance", "unlikely"],
      flagged: true,
    },
    {
      key_judgment: 2,
      writer_term: "very likely",
      masked_text: "Traffic will ___ rise.",
      samples: ["very likely"],
      errors: ["down", "down"],
      flagged: false,
    },
  ],
};

it("describes the samples and the failed calls", () => {
  expect(describeSamples(probe.judgments[0]!)).toBe("likely, roughly even chance, unlikely");
  expect(describeSamples(probe.judgments[1]!)).toBe("very likely (2 calls failed)");
  expect(describeSamples({ ...probe.judgments[1]!, samples: [], errors: ["down"] })).toBe(
    "no estimate (1 call failed)",
  );
});

it("shows each key judgment's writer term next to its re-estimates", () => {
  render(<LikelihoodProbeTable probe={probe} />);
  const table = screen.getByRole("table", { name: "Likelihood stability" });
  const rows = within(table).getAllByRole("row");
  expect(rows).toHaveLength(3);
  expect(rows[1]).toHaveTextContent("1. It is ___ that Varna will expand.");
  expect(rows[1]).toHaveTextContent("likelylikely, roughly even chance, unlikely");
  expect(rows[1]).toHaveTextContent("Flagged");
  expect(rows[2]).toHaveTextContent("Stable");
  expect(screen.getByText(/re-estimated 3 times by auditor-model/)).toBeInTheDocument();
});

it("marks its column headers and each key judgment as a row header", () => {
  render(<LikelihoodProbeTable probe={probe} />);
  const table = screen.getByRole("table", { name: "Likelihood stability" });
  const cols = within(table).getAllByRole("columnheader");
  expect(cols).toHaveLength(4);
  cols.forEach((c) => expect(c).toHaveAttribute("scope", "col"));
  const rowHeaders = within(table).getAllByRole("rowheader");
  expect(rowHeaders).toHaveLength(2);
  expect(rowHeaders[0]).toHaveTextContent("1. It is ___ that Varna will expand.");
  rowHeaders.forEach((r) => expect(r).toHaveAttribute("scope", "row"));
});

it("says so when no key judgment was probed, and shows nothing without a probe", () => {
  const { rerender } = render(
    <LikelihoodProbeTable probe={{ ...probe, samples: 1, judgments: [] }} />,
  );
  expect(screen.getByText(/re-estimated 1 time by/)).toBeInTheDocument();
  expect(screen.getByText(/No key judgment had a likelihood term/)).toBeInTheDocument();
  rerender(<LikelihoodProbeTable probe={null} />);
  expect(screen.queryByText("Likelihood stability")).not.toBeInTheDocument();
});

it("is shown on the Process tab when the run probed", async () => {
  const trace = { ...runTrace, summary: { ...runTrace.summary, likelihood_probe: probe } };
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)));
  renderWithClient(<ProcessTab runId={RUN_ID} />);
  expect(await screen.findByRole("table", { name: "Likelihood stability" })).toBeInTheDocument();
});
