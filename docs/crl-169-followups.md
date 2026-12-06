# CRL-169 follow-ups: the report's handling marking from its sources

Rulings made while building phase 1 (spec §6.4 and §8.1, CRL-169 amendments), and what was left
for later. The ticket's scope is in the spec; this file says how the open choices were settled.

## Rulings

- **R-CRL169-1 (declaring the order).** The lexicon declares the order with
  `handling_markings_order: least_to_most_restrictive` rather than a boolean, so the direction is
  written where the list is. Unset, it is left out of every dump and the pack hashes as before.
  An ordered list names each marking once.
- **R-CRL169-2 (cited sources, and none cited).** The banner is the most restrictive stated
  marking among the sources the claims cite, as the owner decided. When no claim cites any
  source, the engine takes every source of the run rather than no marking: never fewer sources
  than the rule names, and the trace says which rule applied.
- **R-CRL169-3 (the deciding source).** Among sources sharing the deciding marking, the first in
  run order is named; the trace lists every considered source's marking, so the others are
  visible too.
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
- The source entries of uncited sources still appear in the report's sources section (every run
  source has an entry), while only cited sources raise the banner, as decided. Revisit with
  portion marks if a source's entry alone should count.
