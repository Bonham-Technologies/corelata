# CRL-145 follow-ups: the optional verifier role

Rulings made while building claim verification (spec §8.1, CRL-145 amendment), and what was left
for later. The owner chose an optional `roles.verifier` with an enum schema, off by default, with
no MiniCheck prompt mode and no folding into the auditor.

## Rulings

- **R-CRL145-1 (where verdicts live).** No migration: each iteration's verdicts are the
  `verifying` stage row's `output` (`{"verdicts": [...]}`), which the worker already stores and
  the trace reads back, and the delivered draft's are in `ReportMetadata.verifications`, inside
  the stored report. `RunRecord` gains no field.
- **R-CRL145-2 (which claims).** Only claims that cite at least one unit of the run are asked
  about; a claim that cites none is the engine's unsourced check's already. Units of digested
  sources are read in full: the verifier sees the unit's words even where the writer saw a digest.
- **R-CRL145-3 (what fails).** Only `not_supported` fails, and only `icd203.tc.8` (the rule on
  judgments matching their evidence); `icd206.src.2` keeps its own checks. `partly` is shown to
  the reviewer and fails nothing, so a judgment that reasonably goes beyond its facts does not
  loop. The auditor's prompt and payload are unchanged: it is not told the verdicts.
- **R-CRL145-4 (failure).** The stage retry asks again only about the claims still without a
  verdict. After it, the run degrades as for the conveyor (R-M11-2): no verdicts for that draft,
  `verification incomplete after N attempts: <error>` in `metadata.degradations`, the audit
  runs. A later iteration's verification may complete; the earlier line stays, as a skipped
  conveyance's does.
- **R-CRL145-5 (the step on screen).** The writing page lists "Checking each claim against its
  passages" after editing once a run has reached it; a run without a verifier lists the steps it
  always did, since the progress API does not say whether the installation has one.
- **R-CRL145-6 (the dev stack).** `api/devstack.py` sets a verifier, so the end-to-end journeys
  and the axe scans cover the verdicts and the filter; the journey's step count is 9 there.

## Deferred

- A check run (CRL-94) has no verifier: its report is someone else's and is not revised, so a
  verdict could only be shown. Adding the stage there needs its own ruling on whether a
  `not_supported` verdict becomes a finding.
- Calls are made one claim after another, as digests are. Running them side by side (the
  backend's `max_concurrency` bounds them) would cut a long report's wall time.
- The renders (Markdown, HTML, DOCX) do not show verdicts; the Claims tab and `trace.json` do.
- The Help dialog's list of steps does not describe the verifier's step.
