# CRL-147 follow-ups: key assumptions and indicators

Rulings made while building CRL-147 (spec §6, §8.1 and §9, CRL-147 amendments), and what was left
for later. The owner chose option A: new optional template sections, off in every existing pack.

## Rulings

- **R-CRL147-1 (declaring them).** A pack turns each on by listing `assumptions` or `indicators`
  in its template's `section_order`, as `source_summary` (CRL-96) is declared: the section name is
  the report field's name, and its place in the order is where the renders put it. The base pack
  does not list them, so its template, hash and runs are unchanged; turning them on there is a
  separate owner decision. No profile switch was added: a profile cannot add a section to a
  pack's order today, and turning these on is a pack author's choice.
- **R-CRL147-2 (repair or engine finding).** What makes an entry meaningless (an assumption
  entry for a claim that is not of kind `assumption` or a second entry for one claim, a key
  judgment or alternative number that names nothing) is a repair message the writer and conveyor
  must fix before the draft is accepted. What the standard asks of the report as a whole (every
  assumption claim with an entry whose `if_wrong` says something, every key judgment below high
  confidence with an indicator that moves it) is the engine's check at audit, under
  `icd203.tc.3` and `icd203.tc.4`, routed to the writer like any finding, as an unsourced claim
  is (spec §8.4 invariant 1). A rule the auditor already failed keeps its finding with the
  engine's problems appended, as for `icd203.tc.2` (CRL-136). An indicator on an alternative
  does not count for a key judgment.
- **R-CRL147-3 (check runs).** A check maps a report someone else wrote, and the structurer is
  never asked for a section that report would have to be rewritten to have (R-CRL94-4), so it is
  not asked for these: a check run's stages read the pack without them
  (`ResolvedPack.for_check`), the engine does not fail `icd203.tc.3` or `tc.4` for missing
  entries, and the auditor still judges both rules from the report's prose. A check of a report
  an analyst edited (CRL-168) keeps the delivered indicators and the key assumptions of the claims
  it carries over; an entry whose claim the analyst deleted goes with it. The check's stages
  read the pack without the sections also after an oversize retry re-reads it (spec §7.5). The
  edited-report alignment reads "Key assumptions" and "Indicators" as the template's own headings
  only when the delivered run's snapshotted pack lists the sections; in any other pack a writer's
  analysis section of either name is analysis, as before CRL-147.
- **R-CRL147-4 (numbers, not ids).** Key judgments and alternatives have no ids, so entries name
  them by number from 1, as the reader counts them; adding ids would change the schema of packs
  without the sections. Because the numbers name positions, the conveyor may not reorder, add or
  remove key judgments or alternatives (each known by its confidence and claim ids) while an entry
  numbers them, and may reword `if_wrong` and an indicator's text but not what an entry names.
  The per-call schema leaves the numbers plain integers and the validator checks their range.
- **R-CRL147-5 (renders).** "Key assumptions" shows each assumption claim's text in bold, "If
  wrong: ..." and the key judgments that rest on it; "Indicators" shows "Key judgment N." or
  "Alternative: <hypothesis>" in bold, then the indicator. Each item links to its claims (the
  assumption claim; the claims of the judgment or alternative an indicator moves) and cites their
  sources, so claim ids and source numbers show as on any other item. A section with no entries
  is not rendered, so a check run or a writer that found no assumption adds no empty heading.
  The web review screen shows the HTML render, so it shows both sections with no change of its
  own.
- **R-CRL147-6 (prompt versions).** The wording went into new versions, `writer/v8` and
  `conveyor/v4`, which render `writer/v7` and `conveyor/v3` byte for byte without the sections
  (`tests/prompts/test_library.py`); the trace's prompt versions are the only difference a run
  without them shows. With `indicators` the writer's `gaps_and_indicators` line asks only for what
  is missing, the indicators having their own section.

## Later

- The key judgments are not numbered in the renders, so "Key judgment 2." asks the reader to
  count them; numbering the key judgments when the report has indicators would change those
  renders' list and the edited-report alignment (CRL-168) that reads them back.
- With the sections on, an analyst's edit to an `if_wrong` or indicator text in a delivered
  report is checked as a new claim, but the derived report keeps the delivered entry's text, as
  an edit to the gaps is handled; carrying the edited wording into the entry would need the
  alignment to read the entries back.
- A profile switch (`template: {assumptions: false}` or `true`) for a team that wants the sections
  on or off without editing the pack's template.
- The claim provenance (`cited_by`) and the review screen's Claims tab do not yet list a claim's
  key assumption entry; the HTML render links it.
- The bench's synthetic scenario set runs the base pack, which has neither section; the
  end-to-end runs with them are engine tests over a test pack
  (`engine/tests/stages/test_assumptions_indicators.py`). A bench scenario field naming a pack
  would let `corelata bench --scenarios real` measure them against a real model.
