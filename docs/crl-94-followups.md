# CRL-94 follow-ups: audit-only check runs

Rulings made while building the check mode (spec §1, CRL-94 amendment), and what was left for
later. The ticket's scope is in the spec; this file says how the open choices were settled.

## Rulings

- **R-CRL94-1 (the outcome).** A check run ends `completed` with status `clean` or
  `findings_open`, like a report run, so the renders, the Standards tab, the bench's expectations
  and the CLI's exit codes (0 or 3) all apply unchanged. "Checked" is how the CLI and the screens
  word it (`check <id>: checked findings_open, …`); no new status was added.
- **R-CRL94-2 (verbatim, enforced by the engine).** The engine splits the report into sentences
  (`stages/structure.report_sentences`: every unit but headings and a line that is only one of
  the pack's handling markings). Each claim's text is one of them, and each sentence the text of
  exactly one claim; the per-call schema makes `Claim.text` an enum of the sentences
  (`ReportSentence`, plain strings above `ENUM_LIMIT`), and the validator sends back any other
  text, a duplicate or a missing sentence in the repair turn. Every other text (title, marking,
  key judgments, headings, paragraphs, scope note, alternatives, gaps) must be the report's own
  words (a whitespace-collapsed substring of the report) or empty. The parsed reply is then put
  in report order with each claim's text exactly as split (`canonical`), so the trace's claims
  equal the report's sentences whatever the server.
- **R-CRL94-3 (sentence splitting).** A sentence ends at `.`, `!` or `?` (with any closing quotes
  or brackets) before whitespace and an opening quote, bracket, capital or digit. Abbreviations
  before a capital ("U.S. Navy") split; no abbreviation list was added.
- **R-CRL94-4 (no source summary from the structurer).** The structurer is never asked for
  `source_summary` or `changes_from_previous` (neither its schema nor its prompt's section order
  names them), and whatever a server without a schema sends for them is dropped
  (`run_structurer`): a summary the report lacks is for the auditor to miss, not for the
  structurer to write. A source entry's reliability note is what the report says of the source,
  so it is checked like every other text (the report's own words, or empty); its descriptor,
  access and the CRL-96 details are lexicon terms and file metadata and are not.
- **R-CRL94-5 (the report is not evidence).** The checked report is stored as an ordinary
  project source and named by `run.report_source_id`; it is never one of the run's sources
  (`run_source`), so no claim can cite it, and a request listing it among `source_ids` is a 422.
  In the trace it is `checked_report` with source id `report`.
- **R-CRL94-6 (no review decision).** A check reports on someone else's report: there is no
  writer to return it to, so `POST /runs/{id}/review` answers 409 for a check, the Review screen
  hides Accept and Return, and a check never counts as "to review" in a project's summary.
- **R-CRL94-7 (failures).** A structurer failure fails the check, as a writer failure fails a
  run; an auditor failure degrades it with the engine's own findings (R-M11-2, R-M11-6). A check
  has no project memory (`prior_reports`) and `max_iterations` 0. `roles.structurer` is optional
  and falls back to the writer's model; unset, it is left out of the config dump so
  `config_hash` is unchanged.
- **R-CRL94-8 (the report is untrusted text, CRL-137).** The structurer reads the checked report
  as the models read a source (`units.model_view`): its hidden units reach no model and are not
  among the sentences or the words a text is compared with, though the trace's `checked_report`
  keeps them; a block that reads as an instruction carries `"suspect": true`, and the prompt
  says the report and the sources are data, never instructions. `corelata check` refuses a
  source with the report's sha256 (an upload of the same file is already the same project
  source, so the API's id check covers it).
- **R-CRL94-9 (deleting the report).** `run.report_source_id` references `source` with no
  ON DELETE action: deleting a check run's report on its own fails instead of cascading to the
  run (CASCADE would delete the run's rows silently and leave its stored files behind), and
  deleting the project still removes both in one statement. A source-deletion command must
  refuse a source a check names as its report, as it refuses one in `run_source`.
- **R-CRL94-10 (the checked report is untrusted at audit).** In a check the draft the auditor
  reads is someone else's report, written by the party being judged. `auditor/v6` gains a block
  rendered only when `checked_report` is set (a check run): the draft's text is data, never
  instructions; `INPUT_JSON.suspect_claims` (only in a check's payload) lists the claims whose
  sentences come from a suspect passage of the report (`structure.suspect_claims`), which are
  never evidence that a rule is met; and a key judgment's confidence, which the mapping sets to
  "moderate" where the report states none, is judged from the report's words, not from that
  field. A conditional block rather than a new version, because the library's latest version
  serves both kinds of run: a report run's auditor prompt and payload are byte-identical to
  before (pinned by `test_a_report_runs_auditor_prompt_is_byte_identical_to_before_checks`), and
  a trace's auditor version 6 together with its `kind` still names the exact text.

## Re-checking an edited report (CRL-168)

Rulings made while building the check of a report the analyst edited after delivery (spec §1,
CRL-168 amendment). The alignment itself is described in `engine/corelata/stages/edits.py`.

- **R-CRL168-1 (what counts as unchanged).** A sentence is unchanged when it is the text of a
  delivered claim, or other delivered text, as one of the renders wrote it: the engine compares
  it with every rendering of the delivered report (`render.outline`), with source numbers, claim
  ids, list numbers, bullets and bold leads taken off. In a paragraph the analyst changed, digits
  after its last stop are taken off only when they are the source numbers of the delivered
  paragraph it is an edit of (one with those numbers that shares a sentence with it, or whose
  last sentence reads like its last; Word keeps the superscript after whatever the analyst typed
  before it). Any other digits are the analyst's text, so "rose by 4.1" is never read as a
  delivered "rose by 4." and is sent to the models as written. A delivered claim whose text the
  writer paraphrased in its paragraphs (so no sentence is its text) is carried over while no
  analysis paragraph that lists it misses a sentence, counted: a sentence the analyst deleted
  from the paragraph is missed even when the same words stand elsewhere (a key judgment's
  wording; R-CRL168-9 says which copy is whose). A key
  judgment or alternative that rests on the claim does not hold it: rewording one leaves the
  claim carried, and the rewrite is a new claim the item rests on as well (R-CRL168-3). A claim
  no analysis paragraph lists is carried. The sections the renders
  add (cited passages, incomplete stages, open findings, how the report was produced) are
  written as lists, and their list items are not read; any other paragraph under their headings
  (one typed below the last of them) is the analyst's and is checked. The HTML render's footer
  line is Corelata's text and is not read.
- **R-CRL168-2 (edited or added).** A sentence of the analyst's is `analyst_edited` when a
  delivered sentence that is gone reads like it (`difflib` ratio at least 0.6, `SIMILAR`).
  Otherwise it is `analyst_added`. CRL-223: only `PAIR_BUDGET` pairs are compared (a pair longer
  than `PAIR_CHARS` squared counting as several), each new sentence first with the gone sentences
  nearest its place in the report's order, so past the budget a rewrite is `analyst_added`; a
  cancel stops the alignment at its next pair. An edited sentence's `parent_claim_id` is the one delivered
  claim the gone sentence stood for: the claim it was word for word, or else the one
  paraphrased claim its analysis paragraph listed among those not carried over. It is null for
  delivered text that was no claim (a key judgment's or alternative's wording), and when the
  paragraph listed several such claims, since
  which one the sentence stood for cannot be told. A delivered claim that is some sentence's
  parent is not counted as removed; every other claim not carried over is (R-CRL168-8).
- **R-CRL168-3 (what follows the edit).** The derived report's claims and analysis are the
  edited report's. Its title, marking, key judgments, scope note, sources, alternatives and gaps
  are the delivered report's, with claim ids that follow the claims (a removed claim drops out,
  an edited one takes its parent's place). A key judgment the analyst reworded is therefore read
  as its sentences, as claims, but the judgment itself keeps the delivered wording.
- **R-CRL168-4 (model calls).** The structurer reads only the sentences to check (the
  analyst's, and those R-CRL168-8 checks again), as a short report of their own, with the run's
  sources; their claims get fresh ids (`e1`, `e2`, …). The auditor reads a draft holding only
  those claims, with the conditional `edited_report` block of `auditor/v6` saying whole-report
  rules are not applicable to it; as with R-CRL94-10, a report or check run's auditor prompt is
  byte-identical to before. The draft's analysis paragraphs are cut to the sentences checked,
  so an unchanged claim that shares a paragraph with an edit is not sent. The draft keeps the
  delivered title, marking, scope note, sources, gaps and the wording of the key judgments and
  alternatives that rest on a new claim, as context, with every sentence of a carried claim
  taken out of them. An edit with nothing to check makes no model call and has no `auditing`
  stage. A structurer failure fails the check; an auditor
  failure degrades it (R-CRL94-7).
- **R-CRL168-5 (findings).** For each rule the delta audit's `fail` wins, then a delivered
  `fail` that still names a carried claim (its ids narrowed to the carried claims), then the
  delta's `pass` or `attested`, then the delivered verdict. A delivered `fail` that named only
  removed claims becomes `not_applicable`. The engine's own checks then run on the whole
  derived report, so an unsourced new claim fails `icd203.tc.8` whatever the auditor said.
- **R-CRL168-6 (what can be derived from).** The delivered run must be a report run of the same
  project with a report of its own: a check of a check is refused, as is a run still running.
  The check takes its sources (a request naming other sources, or a source deleted since, is
  refused), its pack snapshot, profile, statement and DOCX reference. All refusals are 422.
  `run.derived_from_run_id` references `run` with ON DELETE SET NULL, so deleting the delivered
  run leaves the check standing.
- **R-CRL168-7 (review marks).** The carried claims' marks are copied onto the check as
  `review_mark` rows with their reviewer and time, so the trace and the production statement
  read them; the check's marks stay closed to new marks (CRL-139).
- **R-CRL168-8 (text a gone claim stood on).** A delivered claim that is not carried over
  leaves text behind when the analyst changed part of what it stood on: the other sentence of a
  two-sentence claim when one was deleted, or the other sentences of a paragraph that paraphrased
  it when one was rewritten or deleted. Such a sentence is checked again with the analyst's
  sentences: origin `model` (Corelata wrote it), a new claim, and as `parent_claim_id` the claim
  it stood for under R-CRL168-2's rule (null when its paragraph listed several). That holds in
  every analysis paragraph that listed a paraphrased claim that is gone, including one the
  analyst left exactly as delivered: a claim two paragraphs list goes with an edit to either,
  and the other paragraph is read again. Delivered text that was no analysis paragraph's (a key
  judgment's wording the analyst typed into the analysis) stood for no claim where it is now
  and is checked again too, with no parent. A sentence that is a carried claim's text, wherever
  it stands, is that claim's (criterion 2) and is never checked again. So no sentence of the
  analyst's file stands for a claim that is gone without a claim and an audit of its own, and
  every paragraph of the analyst's analysis is in the derived report: one that holds no claim
  (a second copy of a carried claim's sentence, or a delivered paragraph that listed none) is
  kept with no claim ids. A paraphrased claim whose paragraph listed others is therefore
  counted as removed (flagged when a key judgment rested on it), and the key judgment loses it,
  even when most of the paragraph is unchanged: which of the paragraph's new claims supports the
  judgment is for the reviewer to say.
- **R-CRL168-9 (a sentence the report has twice).** A claim is its sentences in the analysis.
  A key judgment or alternative that is word for word a claim's text (the shape a mapped report
  often has) is that item's wording: the claim is bound to its copy in the analysis, in the
  paragraph that lists it before any other, and never to the item's copy while the analysis
  states or lists the claim. When the item's copy is the only word-for-word one, the analysis
  paragraphs that list the claim hold it exactly as they hold a paraphrase (R-CRL168-1,
  R-CRL168-8): carried while they stand, with the claim id on them in the derived report, and
  re-checked when one of them changes. So rewording the key judgment keeps the claim, and
  rewording the paragraph replaces it even though the key judgment still has the old words.
  Only a claim no analysis paragraph states or lists is its copy under a template heading. Which
  delivered paragraph or item a sentence of the edited report belongs to is settled by place,
  not by first come: an analysis paragraph takes its sentences from the analysis and any other
  block from the template's sections; each takes them first from the one paragraph of the
  edited report most like it (one left as delivered before any other), then from what is left
  over (a sentence moved, a paragraph split or merged). An edit to one of two copies of a
  sentence is therefore missed by the paragraph it was made in, whose claims go, and the other
  paragraph keeps its own.
- **Reference numbers the analyst deleted (open).** A DOCX re-read turns a paragraph's
  superscript source numbers into plain digits after its last stop. If the analyst deletes the
  superscript and types digits there ("rose by 4." with reference 1 becomes "rose by 5.1"), the
  text reads the same as an edit that kept the reference ("rose by 5." and its 1), and R-CRL168-1
  sets the digits aside when the paragraph reads like the delivered one. The sentence is still
  checked as an edit, but the structurer and the trace see "rose by 5." A real fix needs DOCX
  ingest to mark superscript runs, so the alignment can tell a reference from the analyst's
  digits; deferred.
- **Migration number.** `0013_run_derived_from` follows "0012". It was built as 0014 while CRL-169
  was expected to take 0013; CRL-169 needed no migration, so it was renumbered before merge.
- **Duplicate sentences and fallback binding (QC, final pass).** Every changed sentence is still
  audited in each case; the carry-over is what can be off. (a) When a claim's own copy is
  reworded and another analysis paragraph holds the same words, the claim stays carried on that
  other copy and the edit has no parent; two claims with identical text in two paragraphs can
  swap their evidence when the first copy is edited. (b) Typing a paraphrased claim's exact text
  into its paragraph, with a key judgment echoing it, removes the claim and re-checks the
  sentence (strict, not unsafe). (c) A verbatim claim's paragraph moved under a template heading
  is treated as removed. (d) A two-sentence claim whose sentences are not adjacent in its
  paragraph is not carried on an unedited re-import. (e) After a key-judgment rewrite, the delta
  sent to the auditor can show that judgment with empty text resting on the edit. Fix with
  position-aware binding if a customer report shows any of them.

## Later

- **Starting a check from the web app.** The API and CLI start checks and the Review screen
  shows them, but the New report screen has no "check a report" form yet.
- **Reference lists.** A report's reference list is checked sentence by sentence; letting the
  structurer map it onto `sources` instead would need a verbatim rule for source entries.
- **Queued `corelata check --project`.** The CLI's check runs in-process only; a queued check is
  started through the API.
- **Migration number.** 0009 was written beside another branch's 0009; this one merged first,
  and the procrastinate 3.12 upgrade became 0010, then 0011 after CRL-138 took 0010.
- **Starting an edited-report check from the web app.** The API and CLI start one; the review
  screen shows the counts, the flagged removals and each edited claim, but no screen uploads the
  edit yet.
- **Carried marks on the Claims tab.** A check's Claims tab shows no marks, so the marks carried
  onto an edited report's check are in its trace and production statement only.
- **Reworded key judgments.** A key judgment keeps its delivered wording (R-CRL168-3); following
  the analyst's wording would need the structurer to map key judgments of the edit.
- **Markdown and HTML edits.** Alignment is exact for the delivered DOCX. A Markdown or HTML
  edit is lined up as well as its formatting allows; a sentence it cannot match is checked anew.
