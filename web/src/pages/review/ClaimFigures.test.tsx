import { figureKinds, figureMeta, figuresByClaim } from "./ClaimFigures";

it("splits a fact claim's figures from its worked-out ones (CRL-212)", () => {
  const check = { claim_id: "c1", unmatched_values: ["14,800", "350"], derived_values: ["350"] };
  expect(figureKinds(check)).toEqual({ missing: ["14,800"], estimated: [], derived: ["350"] });
  expect(figureMeta(check)).toBe("Figure not in cited evidence");
  expect(figureMeta({ ...check, unmatched_values: ["350"] })).toBe(
    "Figure not stated in cited evidence",
  );
  expect(figureMeta(undefined)).toBeNull();
});

it("reads a report from before the check as having no figures", () => {
  expect(figuresByClaim(undefined).size).toBe(0);
});
