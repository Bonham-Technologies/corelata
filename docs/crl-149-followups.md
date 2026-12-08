# CRL-149 follow-ups: the hypotheses-by-evidence matrix

Rulings made while building CRL-149 (spec §6, §8.1 and §9, CRL-149 amendments), and what was left
for later. The owner chose option A: the matrix appears in the review screen only; an annex in
the Markdown, HTML and Word renders waits until analysts ask for it.

## Rulings

- **R-CRL149-1 (declaring it).** A pack turns the matrix on by listing `hypotheses_matrix` in its
  template's `section_order`, as `assumptions` and `indicators` are declared (R-CRL147-1). No
  render shows the matrix, so the section's place in the order is not used. The base pack does
  not list it, so its template, hash and runs are unchanged.
- **R-CRL149-2 (the main judgment).** The matrix has one column for the main judgment, the
  report's first key judgment (`main_judgment_evidence`, report level), and one for each
  alternative (`consistent`, `inconsistent` and `no_discriminating_evidence` on the
  alternative). Other key judgments get no column: ICD 203's "differing hypotheses" are the
  alternatives to the bottom line, and a column per key judgment would make each alternative's
  `inconsistent` ambiguous.
- **R-CRL149-3 (schema first, validator second).** The conveyor edits a draft whose claims
  exist, so its per-call schema draws every id list of the matrix from them (one `ClaimId` enum).
  The writer's claims have no ids until it writes them, so its lists are plain strings, and the
  validator (`corelata.hypotheses.reply_errors`) lists every id that names no claim, a claim in
  both lists of one hypothesis, the flag set beside inconsistent claims and a missing main
  judgment column, each on its own line of the one repair message the stage sends with every
  other error. The ids are not added to `referenced_claim_ids`, whose parse error would stop at
  the first one and hide the validator's other errors.
- **R-CRL149-4 (the engine's check).** An alternative with no inconsistent claim and no "no
  discriminating evidence" flag fails `icd203.tc.4`, the base pack's rule on "the systematic
  evaluation of differing hypotheses", as an engine finding the writer revises
  (`engine check: alternative 1 (...) has no inconsistent claim and is not flagged as having no
  discriminating evidence`). With `indicators` too, one `icd203.tc.4` finding carries both kinds
  of problem and both fixes. The flag is the writer's explicit statement that nothing in the
  evidence tells the alternative apart; the auditor still judges whether that is credible.
- **R-CRL149-5 (the conveyor).** The conveyor may reword a hypothesis and its assessment, not
  reorder the alternatives or change any list or flag of the matrix.
- **R-CRL149-6 (check runs).** As R-CRL147-3: a check run's stages read the pack without the
  section (`ResolvedPack.for_check`), the structurer is not asked for the matrix and the engine
  does not check it. A check of a report an analyst edited (CRL-168) keeps the delivered matrix
  for the claims it carries over; the ids of a claim the analyst deleted go with it.
- **R-CRL149-7 (format).** The fields are additive: empty lists, an unset flag and a missing main
  judgment column are left out of every dump, so a stored report loads with them empty and
  serialises as it was, and a pack without the section sends, byte for byte, the per-call schema
  main sent before (`engine/tests/stages/golden/report-body-before-crl149.json`).
- **R-CRL149-8 (prompt versions).** The wording went into `writer/v9` and `conveyor/v5`, which
  render `writer/v8` and `conveyor/v4` byte for byte without the section.
- **R-CRL149-9 (the review screen).** The review screen shows a Hypotheses tab, after Claims, only
  for a report with the matrix: one row per claim (its id opens it in the Claims tab) and one
  column per hypothesis, each cell saying "Consistent", "Inconsistent" or "Not assessed" in
  words, with colour only repeating it. A flagged alternative's heading says "No discriminating
  evidence". The table scrolls sideways inside a keyboard-focusable region of its pane.

## Later

- **Out of scope by owner decision:** an annex with the matrix in the Markdown, HTML and Word
  renders. The owner chose option A, the review screen only, "an annex in renders later if
  analysts ask". It would need a table block in the render outline (the renders have none) and
  the edited-report alignment (CRL-168) to skip it.
- The claim provenance (`cited_by`) and the Claims tab do not list the hypotheses a claim bears
  on; the Hypotheses tab does.
- An analyst cannot correct the matrix in the review screen; a return with a note asks the writer
  to.
- The bench's synthetic scenario set runs the base pack, which has no matrix; the end-to-end runs
  with it are engine tests over a test pack (`engine/tests/stages/test_hypotheses_matrix.py`), and
  the e2e axe pass fills a report's matrix in the browser, as the devstack's pack has none.
