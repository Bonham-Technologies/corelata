# CRL-169 follow-ups: the report's handling marking from its sources

Rulings made while building phase 1 (spec §6.4 and §8.1, CRL-169 amendments), and what was left
for later. The ticket's scope is in the spec; this file says how the open choices were settled.

## Rulings

- **R-CRL169-1 (declaring the order).** The lexicon declares the order with
  `handling_markings_order: least_to_most_restrictive` rather than a boolean, so the direction is
  written where the list is. Unset, it is left out of every dump and the pack hashes as before.
  An ordered list names each marking once.
- **R-CRL169-2 (every source of the run, cited or not).** The ticket's wording, and the first
  build, took the most restrictive stated marking among the sources the claims cite. Review found
  that this under-marks by construction, with no model misbehaviour: every run source has an entry
  in the report's sources section carrying the analyst's stated descriptor, origin and reliability
  note, the source summary may name it as a key or conflicting source, and the writer reads its
  units and digests, so text from an uncited source can reach the report. A run with an uncited
  SECRET source and cited CUI sources would deliver a CUI report that names and describes the
  SECRET source. The banner is therefore the most restrictive stated marking among all the run's
  sources, which departs from the ticket's "cited by any claim" toward the stricter reading: the
  banner never falls below anything the report carries. Narrowing it back to cited sources needs
  portion marks and a sources section limited to cited sources (phase 2).
- **R-CRL169-3 (the deciding source).** Among sources sharing the deciding marking, the first in
  run order is named; the trace lists every source's marking, so the others are visible too. A
  source decides before an earlier report with the same marking (R-CRL169-8).
- **R-CRL169-4 (a mix, under any pack).** A run in which some sources state a marking and others
  do not is refused under an unordered pack too: the analyst started stating markings, and a
  silent gap is what the ticket forbids. A run with no stated marking under an unordered pack
  behaves as before. The check covers the run's sources, not every source of the project: a
  source the run does not read cannot raise its marking.
- **R-CRL169-5 (two checks).** The check runs when the run is queued (the API and CLI refuse it,
  naming each source) and again at the start of the pipeline (`ingesting`, before any model call),
  so a statement edited between the two cannot slip through. The derivation itself also fails
  the stage, never defaulting, if it meets a source without a marking or one off the list.
- **R-CRL169-6 (profiles).** A profile may not add markings to an ordered list: appended at the
  end they would rank above every marking of the pack, and a guess about their place could
  under-mark. It is a load error that says to add them to the pack's lexicon in order.
- **R-CRL169-7 (a model's stray marking).** A writer or conveyor reply is parsed without the
  marking under an ordered pack; one the model sends anyway is ignored, as the engine sets the
  field after every reply and again on the delivered draft.
- **R-CRL169-8 (earlier reports raise the banner).** Under an ordered pack the earlier accepted
  reports the writer reads (project memory, CRL-97; the ones `budget_tokens` cut are not read and
  do not count) raise the banner like sources: `changes_from_previous` quotes their key judgments
  verbatim. Each report's marking is read from the accepted report with its judgments. One whose
  marking is not on the ordered list (accepted under another list) or not recorded cannot be
  ranked, so the run stops at `ingesting` before any model call, and the derivation fails the
  stage if one reaches it; the operator adds the marking to the list or runs without project
  memory. The basis records each report's marking (`prior_reports`) and, when no source carries
  the banner's marking, the deciding report (`prior_report_id`, the first with it, newest first;
  `source_id` is then null). The review screen names that report by its title.
- **R-CRL169-9 (a stated marking that did not set the banner).** Under a pack without an order,
  where some sources state markings, the Sources tab marks each stated marking "not used for the
  report's marking", so a reader does not take it for the banner's basis.
- **R-CRL169-10 (a return's rerun counts the returned report).** A return with disputed claims
  gives the rerun's writer each disputed claim's text verbatim as a finding (CRL-139), but the
  rerun reads its earlier reports afresh with the current configuration, so it may no longer read
  what raised the returned report's banner (`max_reports` lowered or 0, a newer accept pushing it
  out, a superseded accept): a SECRET report returned over one claim could come back CUI while
  carrying that claim's text. Under an ordered pack such a rerun (one with `reviewer_findings`)
  counts the returned report's marking, which the worker reads from the parent run's report when
  the rerun starts. A marking off the ordered list, or not recorded (the parent run deleted, its
  link `SET NULL`), cannot be ranked, so the rerun stops at `ingesting` before any model call and
  the derivation fails the stage if it meets one; the remedy is a new run rather than a return.
  The basis records `returned_report_id` and `returned_report_marking`; when neither a source nor
  an earlier report carries the banner's marking, the returned report decided it (`source_id`
  null, no `prior_report_id`), and the review screen names it and shows its marking. A return
  with a note and no disputed claim hands the writer no text of the returned report (the note is
  the reviewer's own, like any writer guidance), and a rerun after a gate rejection has no report
  behind it, so neither counts the parent's marking.

## Later

- Portion marks (acceptance criterion 6 of CRL-169): each paragraph or claim marked from the
  sources it cites, the banner then following from the portions. Deferred by the owner to phase 2.
  — CRL-169
- A check run keeps the marking of the report it checks; it does not compare that marking with
  the stated markings of the sources the report cites. An audit finding for an under-marked
  checked report would fit there.
- `corelata run` (files on disk, no database) has no way to state a source's marking, so under an
  ordered pack it stops at its start; use `corelata ingest` and `corelata run --source-id`.
- `corelata profile extract` may propose handling markings for a profile; under an ordered pack
  such a draft fails to load and must be edited by hand.
