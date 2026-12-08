import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { vi } from "vitest";
import type { ReportJson } from "../../api/types";
import { matrixReportJson, reportJson } from "../../test/fixtures";
import { hasHypothesesMatrix, HypothesesTab } from "./HypothesesTab";

it("finds the matrix only in a report that has one", () => {
  expect(hasHypothesesMatrix(undefined)).toBe(false);
  expect(hasHypothesesMatrix(reportJson)).toBe(false);
  expect(hasHypothesesMatrix(matrixReportJson)).toBe(true);
  // an alternative's column alone is enough, whichever list or flag it has
  const alt = { hypothesis: "h", assessment: "a" };
  const only = (a: object): ReportJson => ({ ...reportJson, alternatives: [{ ...alt, ...a }] });
  expect(hasHypothesesMatrix(only({}))).toBe(false);
  expect(hasHypothesesMatrix(only({ consistent: ["c1"] }))).toBe(true);
  expect(hasHypothesesMatrix(only({ inconsistent: ["c1"] }))).toBe(true);
  expect(hasHypothesesMatrix(only({ no_discriminating_evidence: true }))).toBe(true);
});

it("shows one row per claim and one column per hypothesis, each cell in words", async () => {
  const onSelectClaim = vi.fn();
  render(<HypothesesTab report={matrixReportJson} onSelectClaim={onSelectClaim} />);
  const table = screen.getByRole("table", { name: "Hypotheses by evidence" });
  const headers = within(table).getAllByRole("columnheader");
  expect(headers.map((h) => h.textContent)).toEqual([
    "Claim",
    "Main judgment Shippers will gain capacity.",
    "Alternative 1 Capacity stays flat.",
    "Alternative 2 Traffic moves to Burgas. No discriminating evidence",
  ]);
  const rows = within(table).getAllByRole("row").slice(1);
  expect(rows).toHaveLength(matrixReportJson.claims.length);
  const cells = (row: HTMLElement) =>
    within(row)
      .getAllByRole("cell")
      .map((c) => c.textContent);
  expect(within(rows[0]!).getByRole("rowheader")).toHaveTextContent(
    "c1 Varna will add a second grain terminal in 2027.",
  );
  expect(cells(rows[0]!)).toEqual(["Consistent", "Inconsistent", "Not assessed"]);
  expect(cells(rows[1]!)).toEqual(["Consistent", "Not assessed", "Not assessed"]);
  // the region that scrolls sideways is reachable by keyboard
  expect(screen.getByRole("region", { name: "Hypotheses matrix, scrollable" })).toHaveAttribute(
    "tabindex",
    "0",
  );
  await userEvent.click(screen.getByRole("button", { name: "Claim c3: show its evidence" }));
  expect(onSelectClaim).toHaveBeenCalledWith("c3");
});

it("shows a main judgment column even when the report gives it no text or evidence", () => {
  const bare: ReportJson = {
    ...reportJson,
    alternatives: [{ hypothesis: "Flat.", assessment: "Unlikely.", consistent: ["c1"] }],
  };
  render(<HypothesesTab report={bare} onSelectClaim={() => {}} />);
  const headers = screen.getAllByRole("columnheader").map((h) => h.textContent);
  expect(headers).toEqual(["Claim", "Main judgment", "Alternative 1 Flat."]);
  const first = screen.getAllByRole("row")[1]!;
  expect(
    within(first)
      .getAllByRole("cell")
      .map((c) => c.textContent),
  ).toEqual(["Not assessed", "Consistent"]);
});

it("shows only the main judgment when the report has no alternatives", () => {
  const rest: ReportJson = { ...matrixReportJson, alternatives: undefined };
  render(<HypothesesTab report={rest} onSelectClaim={() => {}} />);
  expect(screen.getAllByRole("columnheader")).toHaveLength(2);
});
