import { render, screen, within } from "@testing-library/react";

import { FigureNote, figureKinds, figureMeta, figuresByClaim } from "./ClaimFigures";

it("splits a fact claim's figures from its worked-out ones (CRL-212)", () => {
  const check = { claim_id: "c1", unmatched_values: ["14,800", "350"], derived_values: ["350"] };
  expect(figureKinds(check)).toEqual({
    missing: ["14,800"],
    estimated: [],
    assumed: [],
    derived: ["350"],
  });
  expect(figureMeta(check)).toBe("Figure not in cited evidence");
  expect(figureMeta({ ...check, unmatched_values: ["350"] })).toBe(
    "Figure not stated in cited evidence",
  );
  expect(figureMeta(undefined)).toBeNull();
});

it("reads a report from before the check as having no figures", () => {
  expect(figuresByClaim(undefined).size).toBe(0);
});

it("words an assumption's own figures softly, as a judgment's (CRL-221)", () => {
  const check = {
    claim_id: "c2",
    unmatched_values: ["3,000", "40 percent"],
    derived_values: ["40 percent"],
    assumption: true,
  };
  expect(figureKinds(check)).toEqual({
    missing: [],
    estimated: [],
    assumed: ["3,000"],
    derived: ["40 percent"],
  });
  expect(figureMeta(check)).toBe("Figure not stated in cited evidence");
  render(<FigureNote check={check} />);
  const notes = within(screen.getByRole("list", { name: "Figures not in the evidence" }))
    .getAllByRole("listitem")
    .map((li) => li.textContent);
  expect(notes).toEqual([
    "Figure not stated in cited evidence (the claim is an assumption): 3,000",
    "Figure appears worked out from cited evidence: 40 percent",
  ]);
});
