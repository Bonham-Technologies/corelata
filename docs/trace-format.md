# Trace format

A run directory written by `corelata run` (and, for a queued run, what `corelata export RUN_ID --out DIR` writes from the database) is described
by one document: `trace.json`, a `RunRecord` with `schema_version: "1"`. Its JSON Schema is
generated into `schema/run-record.schema.json`; CI fails when the committed schema and the
models disagree (`make schema` regenerates it).

## Files in a run directory

| File | Present when | Content |
|---|---|---|
| `trace.json` | always | the `RunRecord`: everything below |
| `gate.json` | the gate ran | `GateVerdict` |
| `report.json` | a report was delivered | `Report` (body + `metadata`) |
| `report.md`, `report.html`, `report.docx`, `report.pdf` | a report was delivered (the DOCX and the PDF each only when its export succeeded, CRL-172) | renders of `report.json`, with numbered source references (CRL-96); the appendix "Cited passages" lists the claims' quotes (when any claim quotes), "Stages incomplete at delivery" lists `metadata.degradations` and "Audit findings open at delivery" lists `delivered_open_findings` (the findings `metadata.open_findings` names); with the profile's `format.production_statement`, "How this report was produced" comes last, except on a check run (CRL-139); with the profile's `format.challenge_annex`, a run that had a challenger ends with the annex "Counter-cases to the key judgments" ("Counter-cases", below) |
| `findings.csv` | a check run delivered its report (CRL-94) | the findings sheet: one row per rule of the audit, in pack order (`rule_id`, `title`, `verdict`, `severity`, `claim_ids`, `cited_units`, `evidence`, `recommendation`; ids space-separated; a cell starting `=`, `+`, `-` or `@` gets a leading `'`) |
| `reference.docx` | the run's profile named one (queued runs only) | the profile's DOCX reference as stored when the run was queued; `corelata report DIR --format docx` uses it |

`corelata report RUN_DIR --format …` re-renders any of the three from `trace.json` alone; the
DOCX uses the neutral template unless `--docx-reference` names the profile's reference document
(or `DIR/reference.docx` when present, which `corelata export` writes).

## RunRecord

- Identity: `run_id`, `created_at`, `corelata_version`, `config_hash`, `prompt_versions`
  (prompt id → version used), `pack_name`, `pack_hash`, `pack_snapshot` (the resolved pack as
  JSON — edit the pack directory later and this run still means what it meant), `profile`,
  `parent_run_id` (the run this one reruns after a review "return" or a gate rejection; null
  for a first run), `extra_guidance` (additional writer guidance the analyst or a reviewer
  supplied; empty when none).
- Who (CRL-319): `started_by`, the signed-in user who started the run: the reviewer, for the rerun
  a review "return" makes. Absent when nobody was signed in (`auth.mode: none`, `corelata run`),
  and in every older trace; `cli` for a command that stores its run in the database where people
  sign in.
- Kind (CRL-94): `kind` is `"check"` for a check run, which audits `checked_report` (the
  finished report as ingested, source id `report`, never one of `sources`) without rewriting it:
  its stages are `ingesting`, `structuring`, `auditing`, `rendering`, its one draft has the role
  `structurer` and claims that are the report's sentences, and it has no `gate`. A report run's
  trace has neither key (read as `"report"`).
- Edited report (CRL-168): a check of a report the analyst edited after Corelata delivered it
  also has `derived_from_run_id`, the delivered run. Its `pack_snapshot`, `profile`, `sources`
  and `value_statement` are that run's. Its one draft (role `structurer`) has the edited report's
  claims: a sentence identical to a delivered claim is that claim, with the claim's id, evidence
  and quotes, and was sent to no model; a rewritten or added sentence, a delivered sentence of
  the analysis standing for a claim that is gone (in any paragraph that listed it, changed or
  not), and delivered text the analyst moved into the analysis, is a new claim (`e1`, `e2`, …)
  that the structurer mapped with no evidence carried over. Its `auditing` stage audited only
  the new claims (absent when there were none), and its `findings` are those findings
  merged with the delivered run's last audit, with the engine's checks run on the whole report.
  `review_marks` starts with the marks of the delivered claims that were carried over, each
  with its reviewer and time. Every other trace has no `derived_from_run_id`.
- Outcome: `state` (spec §7.2 state machine; terminal states `completed`, `gate_rejected`,
  `failed`, `cancelled` — a `cancelled` run keeps the stages and model calls made before the
  analyst's cancel took effect and has no `report`; with a streamed backend (CRL-148) the cancel
  can cut a stage, whose last `stages[]` entry then has `ok: false` and the error
  `cancelled while it ran`, and the model call it cut is not in `llm_calls`), `status` (`clean` | `findings_open`, completed runs only), `error`.
- Inputs: `value_statement`, `sources[]` (each with its ordered `units[]`: `id`, `text`,
  `locator`, `kind`, `meta`), `digests[]` for sources over the digest threshold,
  `prior_reports[]` (CRL-97, below). A caption cue's `locator` is its start and end to the second
  (`00:01:12–00:01:15`), or to the millisecond (`00:01:12.000–00:01:15.500`) for the units of one
  source that would otherwise share one; cues with exactly the same times still do (CRL-296). A unit OCR
  read from a scanned PDF page or a picture has `meta` `{"ocr": true, "ocr_confidence": <0-100>}` (Tesseract's mean word confidence), and its
  source's `provenance` names `ocr_pages` (CRL-95), `ocr_pictures` (the locators of the pictures
  it read text in: `image`, `slide:N/image:K`, CRL-174), `ocr_languages`
  (`ingest.ocr: auto`) and `ocr_engine` (`Tesseract 5.3.0`, or `Tesseract` when its version could
  not be read, CRL-278). A Coglossa export's `provenance` has `coglossa_run_id`,
  `coglossa_version`, `document` and, when the export names any, `coglossa_models` (CRL-278: the
  models of its candidates, then of its other roles, each once; past 20 the last entry is
  "and N more"); its guide's has the run id, version and models, and `part: guide`. No model is
  sent `ocr_engine`, `coglossa_models` or a guide's version, and sources stored before CRL-278
  have none of the three. A unit whose
  text the document hides from its reader (HTML `hidden`, `aria-hidden="true"`, an inline
  hiding style such as `display:none`, `visibility:hidden` or `font-size:0`, read as CSS reads
  it, escapes, `calc()` and the last `font-size` declaration included, and listed in the
  operator guide's "Instructions in sources"; DOCX `w:vanish`) has `"hidden": true`: it is kept
  here and no model request contains it. A unit whose text reads as an instruction to an AI system
  has `"suspect": true` and reaches the models flagged the same way (CRL-137, operator guide
  "Instructions in sources"). Other units have empty `meta`.
- Process: `stages[]` — one entry per attempt of every stage, with `iteration`, `ok`,
  `started_at`, `finished_at`, `output` (small, stage-specific) or `error`; `drafts[]` — every
  writer and conveyor output with its `role` and `iteration`; `findings[]` — one `Finding` per
  rule per audit iteration (`rule_id`, `verdict`, `severity`, `route_to`, `evidence`,
  `cited_units`, `claim_ids`, `recommendation`, `iteration`); a finding's id is
  `<rule_id>@<iteration>`.
- Loop: `iterations` (revisions performed), `max_iterations`.
- Delivered: `report` — the final conveyed draft (the writer's when the conveyance was skipped)
  plus `metadata` (`run_id`, `pack_name`, `pack_hash`, `profile`, `iteration`, `status`,
  `open_findings` ids, `degradations`: the stages it was delivered without, M11, any pattern
  check cut short, CRL-256, below, and any model server that cut its prompts, CRL-239, below; absent in older traces, read as empty; `prior_reports`, CRL-97, below; `marking`, CRL-169, below; `edits`, CRL-168, below).
- Edits (CRL-168): on a check of an edited report, `report.metadata.edits` says who wrote each
  sentence. `sentences[]` lists the edited report's sentences in order, each with `text`,
  `origin` (`model`: as delivered; `analyst_edited`: the analyst rewrote a delivered sentence;
  `analyst_added`: the analyst wrote it where nothing was delivered), `claim_id` (the claim of
  this report it is, or null for delivered text that was no claim) and `parent_claim_id` (the
  delivered claim it is or stands for, or null). A `model` sentence with a new claim id (`e1`, …)
  was checked again: the delivered claim it stood in is gone (part of that claim's text was
  deleted, or a paragraph that paraphrased it was changed, which re-checks every paragraph that
  listed it), or it is delivered text the analyst moved into the analysis from another part. A
  paraphrased claim stands on its analysis paragraphs only: rewording a key judgment that rests
  on it keeps it. A key judgment's sentence that repeats a claim word for word has a null
  `claim_id`: the claim is its copy in the analysis, or, with no copy there, stands on the
  paragraphs that list it like a paraphrase (R-CRL168-9). The parent of an edited or
  re-checked sentence is the one delivered claim it stood for, null when it stood for none or
  its paragraph listed several (`docs/crl-94-followups.md`, R-CRL168-2 and R-CRL168-8). Every
  delivered claim is carried over (a `claim_id`, or listed by a paragraph left as delivered),
  some sentence's `parent_claim_id`, or in `removed_claims[]`, which lists the delivered claims
  the edited report no longer has (`claim_id`, `text`, `key_judgment`: true when a delivered key
  judgment listed it). Every paragraph of the edited report's analysis is in the derived
  report's `analysis`, one that holds no claim with empty `claim_ids`. The HTML render's footer
  line is not read. `unchanged`, `edited`, `added` and `removed` are the counts the review
  screen shows. Every other report has no `edits`.
- Review (CRL-139): `review_marks[]` — every mark a reviewer put on a claim of the delivered
  report, in the order they were made (`claim_id`, `mark`: `checked` or `disputed`, `comment`, `actor`, `at`); a
  claim's latest mark is its mark. The worker stores `trace.json` when the run completes, before
  any review, so the stored file has none; the download (`GET /api/runs/{id}/exports/trace.json`)
  and `corelata export` add the marks made since. `reviewer_findings[]` — on a rerun made by a
  return, one finding per claim of the returned report the reviewer disputed (`rule_id`
  `review.disputed`, `verdict` `fail`, `claim_ids` the returned report's claim id, `evidence` its
  text, `cited_units` its passages, `recommendation` the reviewer's comment, `route_to`
  `writer`, `iteration` 0), which the rerun's first writer call reads as its findings. Both keys
  are absent when empty, so a trace without them reads as before.
- Cost: `usage` (calls and tokens, total and by role), `llm_calls[]` (one per model call;
  `request` and `response` present when `audit.store_llm_io` is on). A call also has
  `reasoning` and `reasoning_chars` (CRL-140) when its model has `store_reasoning: true`,
  `audit.store_llm_io` is on and the reply carried reasoning (the server's `reasoning` or
  `reasoning_content` field, else a leading `<think>` block of `response`): `reasoning` is the
  model's thinking cut to the model's `reasoning_max_chars`, `reasoning_chars` its whole length
  (larger than `reasoning`'s when cut). Every other call, and every older trace, has neither key.
  The digest calls are listed in document order (source, then chunk, each chunk's attempts in
  order), although a run requests the chunks concurrently (CRL-170). A part read from an earlier
  run or suggestion (`digests[].reused`, CRL-338, "Reused summaries" below) has no call here and
  counts nothing in `usage`.
  A call that was retried has one entry per attempt. With `retry.outage_wait_s` set (CRL-314) a
  long outage gives many: those past `retry.max_attempts` have a null `request`, which the
  earlier attempts show.
  The trace view (`GET /api/runs/{id}/trace`) shows neither; `response` keeps the reply as the
  model sent it, `<think>` block included.
  Both cover the run's last attempt only. A run whose worker was taken for dead is started over
  (spec §16), and the new attempt clears the earlier one's stages and calls. An execution the
  fence stopped (its run ended under it, or another worker started the run over, CRL-56) writes
  nothing more, so the model calls it made after its last write are dropped, not recorded with
  a marker: the worker's log line for the stop gives their count and tokens.

## Claims and quotes

A claim in a draft or the report is `{id, text, kind, evidence, likelihood_term, quotes}`.
`evidence` lists unit refs (`<source_id>/<unit_id>`). `quotes` (CRL-93) lists the words the claim
copies from those units, each `{ref, text}` with `ref` one of the claim's evidence refs. It is
present only when the run had `pipeline.evidence_quotes` set to `required` or `optional` and
the claim quotes something; an empty list is left out, so a run with `off` (and every older
trace) has no `quotes` key at all. Read a missing key as empty.

`derived` (CRL-232) is the writer's answer to whether the claim states a figure it worked out
from figures in its cited units (a sum, a difference, a share or a percent change): `true` or
`false` on every claim a writer (`writer` prompt version 11 and later) wrote, kept as the writer
gave it through the conveyor's passes. A writer reply that left it out (a server that does not
enforce the schema) is recorded as `false`. It is absent from a claim with no answer: every claim
of an older trace, every claim the structurer of a check run mapped, and every sentence an
analyst added or rewrote in an edited report. The figure check reads it (below).

The engine checks every quote against its unit's `text` in `sources[]`, comparing words (case,
whitespace, quote marks and other punctuation set aside; `pipeline.quote_match_threshold` below
1.0 allows a fuzzy match). A failure is an engine finding on `icd203.tc.8`, and on `icd206.src.2`
when a key judgment cites the claim, routed to the writer like an unsourced claim. Its `evidence`
starts with `engine check: ` and joins, with `; `, every problem with the rule's claims:

| Text | Meaning |
|---|---|
| `claims without evidence: c4, c9` | the claims cite no unit (unchanged from earlier versions) |
| `quote not found in src2/u14 (c3)` | claim c3 quotes words that unit src2/u14 does not contain |
| `no quote from src1/u2 (c3)` | `required` only: claim c3 cites src1/u2 but quotes nothing from it (units of sources the writer of the draft had as digests are exempt; a check run goes by the sources it digested) |

`claim_ids` lists the claims named, in report order. When the auditor already failed the rule,
its verdict and recommendation stand; quote problems are appended to its evidence after `; `
with the same `engine check: ` prefix (unsourced claims alone add nothing, as before quotes). The renders list every quote in the appendix
"Cited passages" (claim id, source name and locator, the quoted words).

When the run's pack lexicon has `likelihood_alternates`, `unlisted_probability_words` or
`confidence_phrases` (CRL-136), the engine also checks each key judgment's and `judgment` claim's
uncertainty wording and fails `icd203.tc.2` the same way, routed to the writer, with evidence
starting `engine check: ` and problems joined with `; `:

| Text | Meaning |
|---|---|
| `c3 puts a confidence level and a likelihood in one sentence ('high confidence', 'likely')` | one sentence of c3 holds both |
| `key judgment 1 uses probability wording outside the lexicon ('probable', 'perhaps')` | the text uses an alternate-row or unlisted word (named as listed; "probably" is reported as `probable`) |
| `c3 does not use its likelihood term 'likely' in its text` | the claim's `likelihood_term` is not in its text ("very likely" is a different term) |

`claim_ids` lists the claims named (key judgments have no id and are named in the text). When the
auditor already failed `icd203.tc.2`, its verdict and recommendation stand and these problems are
appended to its evidence after `; `.

## Sources section and source summary

A report's `sources[]` entry is `{source_id, descriptor, reliability_note, date_of_information,
origin, access}` (CRL-96). The last three are present when the run's pack lexicon had a
`source_access` list and the value is not blank; older traces, and runs whose pack or profile
turned them off, have no such keys: read a missing key as empty. The date and origin are the
writer's: it is offered the source's `provenance.date` and `provenance.origin` (hints ingest read
from the file) and confirms, corrects or blanks them, and the engine never fills a blank one back
in. A Coglossa export's `reliability_note` starts with `Coglossa reliability tier <A|B|C>.` (the
lowest tier among its scored spans) unless the note already names it.

What the analyst states about a source (CRL-138: set at upload, with `PATCH
/api/projects/{id}/sources/{sid}` or `corelata source set`) is snapshot when the run is queued and
recorded on the run's source as `stated`: `{descriptor, reliability_note, date_of_information,
origin, access}`, only the fields stated. The engine writes each stated value verbatim into the
source's entry after every writer and conveyor reply (the date, origin and access only when the
pack has source details), so the report carries the analyst's value and any other value of the
entry is the model's: the trace summary's `sources[].stated` and the review screen's Sources tab
label each value "stated by analyst" or "inferred by model". When a reply gave a stated field a
different value, blank included, that stage's `output` has `stated_overrides`: one `{source_id,
field, model_value, stated_value}` per value the engine wrote over; a drafting or conveying
output without it changed nothing. A check run states nothing over the report it checks, so its
sources have no `stated`; a check of an edited report (`derived_from_run_id`) records those of
the run that delivered it (CRL-278). Sources with nothing stated, and every older trace, have
neither key.

CRL-319: a source also has `uploaded_by`, the signed-in user who added it to the project, and
`stated_by`, the one who last changed what is stated about it, as the run was queued. Each is
absent when nobody was signed in, and `stated_by` when nothing is stated. No model is sent these
names or `started_by`, and no rendered report or findings file carries them.

CRL-278: `stated` may also carry `processing`, the tool that transcribed, translated or read the
source outside Corelata, in the analyst's words (at most 500 characters). It is no field of the
source's entry, no model is asked for it or sent it, and no reply can change it: the renders write
it on the source's line.

CRL-169: `stated` may also carry `handling_marking`, the source's handling marking from the pack's
`handling_markings`. When the run's pack declares its markings ordered
(`lexicon.handling_markings_order: least_to_most_restrictive` in `pack_snapshot`), the writer and
the conveyor are not asked for the report's `handling_marking`: after every writer and conveyor
reply the engine sets it, and that stage's `output` has `marking`: `{marking, source_id, rule,
sources, prior_reports, prior_report_id, returned_report_id, returned_report_marking}`. `marking`
is the most restrictive marking (latest in the list) among every source of the run, cited or not,
every earlier accepted report the writer read (below) and, on a rerun made by a return with
disputed claims (`reviewer_findings`, above), the returned report, whose disputed claims the
rerun's writer reads verbatim; `sources` holds each source's stated marking and `prior_reports`
each such report's marking by run id (absent when the run read none); `returned_report_id` (the
parent run, `parent_run_id`) and `returned_report_marking` (its report's banner, read from the
parent run when the rerun starts) are present only on such a rerun. `source_id` is the first
source in run order with the marking (the deciding source); when no source has it, `source_id` is
null and `prior_report_id` names the first earlier report, newest first, that has it (absent
otherwise); when neither a source nor an earlier report has it, both are absent or null and the
returned report decided it. `rule` is the rule applied: `most restrictive stated marking among
all the run's sources`, `... among all the run's sources and the earlier reports the writer
read` when it read some, `... among all the run's sources and the returned report this run
revises` on such a rerun, and `... among all the run's sources, the earlier reports the writer
read and the returned report this run revises` when both apply. The delivered report's
`metadata.marking` holds the same object for the delivered draft. A run whose sources do not all
state a marking, under an ordered pack or when another of its sources states one, fails at
`ingesting` before any model call, its error naming each such source; so does a run under an
ordered pack given an earlier report whose marking is not on the list, and a return's rerun
whose returned report's marking is not on the list or no longer recorded (its error starts
`returned report <run id>`, or `returned report (deleted)` when the parent run is gone). Runs under a pack
without an order, and every older trace, have no `marking` key and the model chose the marking.

`report.source_summary` (CRL-96) is present when the pack's template listed `source_summary`:
`{strengths_and_weaknesses, key_sources, corroboration, conflicting_sources}`, the two lists
being source ids. It is absent otherwise, and in every older trace.

`report.assumptions` and `report.indicators` (CRL-147) are present when the pack's template
listed `assumptions` or `indicators` and the writer gave entries: each assumption
`{claim_id, if_wrong, affects_key_judgments}` and each indicator `{text, moves, ref}`, where
`moves` is `judgment` or `alternative` and `affects_key_judgments` and `ref` number the key
judgments or alternatives from 1. They are absent otherwise, and in every older trace. Every
run from this release records `writer` version 8 and `conveyor` version 4 in `prompt_versions`,
with the sections or without them.

`report.main_judgment_evidence` and each `report.alternatives[]`'s `consistent`, `inconsistent`
and `no_discriminating_evidence` (CRL-149) are the hypotheses matrix, present when the pack's
template listed `hypotheses_matrix`: `main_judgment_evidence` is `{consistent, inconsistent}`,
two lists of claim ids weighed against the main judgment (the first key judgment), and each
alternative's two lists are claim ids weighed against it, with `no_discriminating_evidence: true`
when the writer found no claim inconsistent with it. An empty list, an unset flag and a missing
`main_judgment_evidence` are left out, so they are absent otherwise, and in every older trace; a
reader takes an absent one as empty. Every run from that release records `writer` version 9 and
`conveyor` version 5 in `prompt_versions`, with the section or without it.

A run from the CRL-206 release on records `writer` version 10 and `auditor` version 7 in
`prompt_versions`: the writer's system prompt no longer names the iteration (the payload's
`iteration` key still does), and the auditor's payload, in `llm_calls[].request`, lists `rules`,
`lexicon`, `value_statement` and `prior_reports` before `draft` and `cited_units`. The keys are the
same; only their order and the prompt text differ from an older trace's.

A run from the CRL-247 release on records `conveyor` version 6 in `prompt_versions`: the
conveyor's prompt reads the same on every pass, and its payload lists `template`, `rules` and
`tone` before `draft`, `findings` and `iteration`. Under `structured_output` `json_object` or
`none`, every request's spelled-out schema ("Respond with one JSON object that matches this JSON
Schema: ...") is at the end of the user message, after `INPUT_JSON`, where an older trace has it at
the end of the system message.

Renders number the sources in `sources[]` order and cite them by that number in superscript after
each paragraph or item whose claims cite their units.

## Earlier accepted reports

A queued run reads the key judgments of its project's most recently accepted reports
(`pipeline.prior_judgments`, CRL-97). `prior_reports` lists what it was given, newest accept
first: each `{run_id, title, accepted_at, key_judgments: [{text, confidence}], cut,
handling_marking}`, where `cut: true` marks a report `budget_tokens` left out (the oldest go
first); the writer and the auditor read only the others. `handling_marking` (CRL-169) is the
earlier report's banner, absent in older traces. The key is absent when the run was given none: `max_reports: 0`
(the default), a project with no accepted report, a run outside a project (`corelata run`
without `--project`, the bench), and every older trace. Read a missing key as empty.

When the run read some, the writer's drafts and the report may carry
`changes_from_previous`: one `{prior_run_id, prior_judgment, change, explanation, claim_ids}` per
earlier judgment the report addresses, `change` `consistent` or `changed`, `prior_run_id` one of
the run ids read. The report's `metadata.prior_reports` lists the reports read (`{run_id, title,
accepted_at}`) so the renders' "Changes from previous analysis" section, after the key
judgments, can name each by its title and date. Both keys are absent when empty.

`pack_snapshot` keeps a rule's `with_prior_reports` block as the pack has it. A run that read
earlier reports sent that rule with the block's `checkability` and `evidence_required`; a run
whose project had none recorded the rule `not_applicable` with the evidence `initial coverage:
this project has no earlier accepted report whose judgments this report could be consistent with
or change`, whatever the auditor answered.

## Check of new sources

A run started with **Start an update** after a check of new sources ("What does this change?",
CRL-317) keeps that check in `change_check`, so the reason for the update can be read from its
trace alone. No stage of the run reads it, and its model calls are not in the run's `llm_calls` or
`usage`. The key is absent in every other run and every older trace.

- `check_id`, `checked_at`, and `sources`: the new sources, `{id, source_id, name}`. `id` is the
  check's own `src<n>`, which can differ from the run's number for the same source.
- `reports`: the accepted reports it was given, newest accept first: `{run_id, title, accepted_at,
  key_judgments, assumptions, indicators, cut}`, `cut: true` for one `budget_tokens` left out,
  which was not checked.
- `findings`: one `{run_id, judgment, judgment_text, confidence, effect, indicator, passages,
  reason}` per key judgment (by number from 1), effect and indicator: `supports`, `contradicts` or
  `indicator_observed`. Each passage is copied, `{ref, source_name, locator, text, suspect}`, with
  `ref` in the check's own numbering. An empty list means that nothing was found.
- `llm_calls`: the check's model calls, in the form of the run's `llm_calls`.

The trace view's summary carries the same without `llm_calls`, the Process tab shows it under "New
sources checked before this update", and `corelata trace` prints it.

## Likelihood probe

With `pipeline.likelihood_probe.samples` above 0 (CRL-146; default 0, off), a report run ends
its loop with one more stage, `likelihood_probe` (its `iteration` the last audited one), between
the last `auditing` and `rendering`. Its `output` is `{model, samples, judgments}`: the model the
calls went to (the auditor's) and the calls per key judgment, and for each key judgment probed
`{key_judgment, writer_term, masked_text, samples, errors, flagged}`: its number (from 1), the
writer's likelihood term, the text each call read with every estimative word replaced by `___`,
the term each completed call picked (one of the lexicon's `likelihood` terms, in call order),
the error of each failed call (absent when none failed) and `flagged`: true when the writer's
term and the samples lie more than one row of the likelihood table apart. The writer's term is
the first likelihood term in the key judgment's text, else the `likelihood_term` of the first
`judgment` claim it rests on (whose text is then the one masked); a key judgment with neither,
or whose claims cite no unit, is not listed. Each call is an `llm_calls` entry with the role and
prompt `likelihood_probe`, and `prompt_versions` lists that prompt. The probe is advisory: it
adds no finding, no degradation and no revision, and a failed call leaves the run as it was.
A cancel that cuts the probe (a streamed backend, CRL-148) records the stage with `ok: false`,
no `output` and the error `cancelled while it ran`, and the run has no probe result. Without it the stage, the calls and the prompt are absent and the run is the one made before.

## Counter-cases

With `roles.challenger` set (CRL-280; unset by default), a report run has one more stage,
`challenge` (its `iteration` the last audited one), after the last `auditing` (and the likelihood
probe) and before `rendering`. Its `output` is `{model, judgments}`: the model the calls went to,
and one entry per key judgment of the delivered report, in report order:

| Key | Meaning |
|---|---|
| `key_judgment` | the key judgment's number, from 1 |
| `judgment` | its text |
| `counter_case` | the model's argument against it, on one line; empty when the model found none or the call failed |
| `quotes` | `[{ref, text}]`: the words the counter-case rests on, each found in its unit by the engine's quote check (`pipeline.quote_match_threshold`), whatever `pipeline.evidence_quotes` says; never the words a `suspect` unit was flagged for |
| `error` | why the call failed; absent when it did not |

Each call is an `llm_calls` entry with the role and prompt `challenger`, and `prompt_versions`
lists that prompt. The counter-cases are advisory: they add no finding, no degradation and no
revision, `report` is what it would be without them, the units the challenger read do not count
as `read` in the source coverage, and a failed call leaves the run as it was. A cancel that cuts
the stage records it with `ok: false`, no `output` and the error `cancelled while it ran`, and the
run has no counter-cases. A check run, of an edited report included, has no `challenge` stage, so
its renders have no annex. Without the role the stage, the calls and the prompt are absent and
the run is the one made before.

## Derived views

`corelata trace RUN_DIR` prints a `TraceSummary` (`schema/trace-summary.schema.json`):
sources with unit counts, digest flags, the number of pages and pictures OCR read (`ocr_pages`,
`ocr_pictures`), a Coglossa
export's `reliability_tier` (CRL-96) and the units marked hidden and suspect (`hidden_units`,
`suspect_units`, CRL-137), what the analyst stated about each (`stated`, CRL-138, absent when
nothing; `corelata trace` prints each value with "(stated by analyst)"), who uploaded it and last
changed what is stated (`uploaded_by`, `stated_by`, CRL-319), the parts of its digest the run
read from an earlier run or suggestion (`reused`, CRL-338, absent when none; `corelata trace` prints
one line for each and the review screen's Process tab lists them), how the engine says its
text was made (`processing`, CRL-278, from `provenance` and the format alone: OCR, a Coglossa
translation or its guide, or a transcript; absent for a source read as it was written), the gate
verdict, a stage timeline with durations, failed and
open rule ids per iteration, findings open at delivery, usage by role, and the earlier accepted
reports the run was given (`prior_reports`, absent when none; the review screen's Process tab
lists them), the check of new sources the run came from (`change_check`, CRL-317, absent when none),
and the likelihood probe (`likelihood_probe`, CRL-146, absent when the run did not
probe; `corelata trace` prints each key judgment's writer term, the terms re-estimated and
`FLAGGED`, and the review screen's Process tab shows them under "Likelihood stability"), and the
counter-cases (`challenge`, CRL-280, absent when the run had no challenger; `corelata trace` prints
each with its quotes, and the Process tab shows them under "Counter-cases to the key judgments").
`corelata trace RUN_DIR --claim c1` prints a `ClaimProvenance`
(`schema/claim-provenance.schema.json`): the claim, its evidence units with source name and
locator, and where in the report it is cited; the claim carries its `quotes`, which the review
screen's Claims tab marks inside each evidence passage (the whole passage shows when the browser
cannot find a quote the engine matched fuzzily).

## Claim verification

With `roles.verifier` set (CRL-145), each iteration has a `verifying` stage after `conveying`
that asks the verifier about every claim that cites a unit. Its `output` is `{"verdicts": [...]}`,
one entry per claim in claim order:

| Key | Meaning |
|---|---|
| `claim_id` | the claim judged |
| `verdict` | `supported`, `partly` or `not_supported` |
| `reason` | the verifier's reason, one line of at most 300 characters |
| `cited_units` | the refs the verifier read, as the claim cites them |
| `iteration` | the iteration whose draft was judged |
| `prompt_id`, `prompt_version` | the prompt used (`verifier`, 1) |
| `model` | the model id sent to the server |

The delivered report's `metadata.verifications` lists the same entries for the delivered draft;
it is absent when the run had no verifier or the last verification did not complete. Each call is
in `llm_calls[]` with `role` `verifier`, and `prompt_versions` lists `verifier`. A
`not_supported` verdict fails `icd203.tc.8` as an engine check (routed to the writer), with
`verifier: c3 not supported by src1/u2: <reason>` among its problems and the claim in
`claim_ids`; when the auditor already failed the rule the problem is appended to its evidence,
as quote problems are. A verifying stage that still fails after its retry leaves a failed stage
row with the error, and `metadata.degradations` gets `verification incomplete after N attempts:
<error>`. A run without a verifier has no `verifying` stage, no verifier entry in
`prompt_versions` and no `verifications` key.

## Figures in claims

The engine checks every figure and date of each claim against its evidence (CRL-212,
`corelata.figures`, `docs/operator-guide.md`). The delivered report's `metadata.figures` lists
each claim that states one its evidence does not give, in claim order:

| Key | Meaning |
|---|---|
| `claim_id` | the claim |
| `unmatched_values` | every figure or date found nowhere in the claim's evidence, as the claim writes it, in order |
| `derived_values` | those of `unmatched_values` the claim works out from two figures of its evidence (worded softly; never a failure): only on a claim whose `derived` is `true`, and only when the arithmetic checks out at the precision written; on a claim without `derived`, when its wording says so ("fewer", "rose", "total", "percent" and the like), as before CRL-232; never on a claim whose `derived` is `false` |
| `unquoted_values` | those of `unmatched_values`, none of them derived, that the full text of a passage the claim cites gives, outside the words the claim quotes from it (CRL-326); absent when there are none |
| `judgment` | the claim is a `judgment`: all its values are estimates (worded softly; never a failure) |
| `assumption` | the claim is an `assumption`: all its values are its own premise (worded softly; never a failure; CRL-221); absent unless true |

A check run (CRL-94, CRL-168) records the same. The key is absent when no claim has such a
figure, as in every report made before the check. With the profile's `figure_check: fail` (in the
pack snapshot, absent while `flag`) each claim with a value that is neither soft nor derived fails
`icd203.tc.8` as an engine check routed to the writer, with `figure not in cited evidence:
14,800 (c3)` among its problems, or `figure outside the quoted words: 8 million (c3)` for one in
`unquoted_values`, and the claim in `claim_ids`; when the auditor already failed the
rule the problem is appended to its evidence, as quote and verifier problems are. It fails on a
degraded audit too.

## Ranking

With `roles.ranker` set (CRL-171), a report run has a `ranking` stage between `ingesting` and
`gating` (`iteration` 0), recorded once: every unit of the run's sources (hidden units excepted)
scored against the value statement by the ranker's embeddings or rerank model. Its `output` is
`{model, kind, method, units, error}`: the model id sent to the server, its kind (`embeddings` or
`rerank`), `method` (`ranker` when the scores are the ranker's; `lexical` when the ranker failed
after the retry policy and the units were scored by a BM25-style weighting of the statement's
words instead), the number of units scored, and `error`, present only on `lexical`. A `lexical`
row has `ok: false` and the same `error`, and the delivered report's `metadata.degradations` gets
`ranker unavailable, passages chosen by lexical weighting: <error>`; the run goes on either way.
A cancel that cuts the stage (a streamed backend, CRL-148) records it with `ok: false`, no
`output` and the error `cancelled while it ran`, never a `lexical` row: the run ends cancelled and
its summary has no `ranking`.

The units chosen by those scores are recorded with the stage that read them, as `ranked_units`:
`[{ref, score, rank}]`, `score` the unit's score (rounded to six decimals) and `rank` its place
from 1 among the units it was chosen from.

| Stage output | `ranked_units` |
|---|---|
| `gating` | the units the gate read in full, in the order read: the highest scored first, document order breaking a tie, cut at `pipeline.gate_unit_budget_tokens` as before |
| `drafting` | the units of digested sources the writer read in full beside their digests, the highest scored first until the next would overrun `pipeline.ranking.writer_budget_tokens` (on `lexical`, only units sharing a word with the statement); the writer's input lists them after its other units, in document order |

The writer's input carries those units like any other (`ref`, `text`, `locator`, `source`). With
`evidence_quotes: required` a claim that cites one must quote it, as it must quote any unit the
writer read in full (units of digested sources the writer knew only from their digests stay
exempt). The trace summary's `ranking` (`corelata trace`, the review screen's Process tab under
"Passages chosen by <model>") holds the `ranking` output with `gate_units` and `writer_units`,
the last completed gating and drafting stages' `ranked_units`, each with `first_line` (CRL-233):
the unit's first non-blank line, whitespace collapsed, cut at 160 characters with an ellipsis,
absent when the unit is not found or blank. Only the summary has it, never a stage's output. A
run without a ranker, a check run and a discovery have no `ranking` stage, no `ranked_units` key
and no `ranking` in the summary; their units are chosen by lexical overlap exactly as before.

## Source overlap

A report run with two sources or more (CRL-277) has an `overlap` stage after `ingesting` (and
after `ranking` when there is one), `iteration` 0, recorded once: the engine compares the
sources' passages, with no model call, to find sources that repeat each other (`corelata.overlap`,
`docs/operator-guide.md`). A passage is a unit of 8 words or more, hidden units excepted. Its
`output` (`corelata.schema.overlap.SourceOverlap`) is:

| Key | Meaning |
|---|---|
| `passages` | the passages compared |
| `per_source_limit` | present only when the sources had more than 20,000 passages: each source's first this many were compared |
| `groups` | `[{sources}]`: each overlap group, the sources joined by overlapping pairs, directly or through one another, in the run's order |
| `pairs` | `[{a, b, a_passages, b_passages, overlaps}]`: every pair of sources sharing a passage, `a_passages` the passages of `a` that repeat one of `b` and the reverse; `overlaps` is `true` when the shared passages make up at least 30% of the passages compared of the source with fewer |
| `examples` | `[{a, b, containment}]`: up to 20 matched passage pairs (`<source id>/<unit id>`), in document order, `containment` the share of the shorter passage's 4-word sequences found in the other (0 to 1, three decimals) |

The gate (in verify mode), the writer and the auditor read the groups as `source_overlap`
(`[{sources, pairs: [{a, b, a_passages, b_passages}]}]`), only when there is a group; with none,
their input and prompt read as before CRL-277. A key judgment at high confidence whose claims
cite two sources or more, all of one group, fails `icd206.src.1` as an engine check
(`engine check: key judgment 1 is at high confidence but its claims cite only src1, src2, sources
that repeat each other's passages (src1 shares 3 passages with src2, and src2 3 with src1)`),
its `claim_ids` the judgment's claims; with a group of three or more the evidence lists each
overlapping pair. Under the profile's `overlap_check` (the pack snapshot's key, absent at its
default `warn`) the finding is `minor` (`warn`: never open, so the draft is not sent back and
the report can be `clean`), at the rule's severity (`fail`), or not made (`off`). A pack without
the rule gets no finding; under `fail` the delivered report's `metadata.degradations` gets
`source overlap check unenforced: the pack has no rule icd206.src.1 to fail; key judgment 1 rests
only on sources that repeat each other's passages`. A run past the 20,000-passage limit adds
`source overlap check cut short: compared only the first N passages of each source (20,000 at
most in all)`. A cancel that cuts the stage (CRL-148) records it with `ok: false` and the error
`cancelled while it ran`.

The trace summary copies each source's overlaps as `overlaps` (`[{source_id, passages}]`, the
other source and how many of this source's passages repeat it; absent when none), which
`corelata trace` prints under the source as `shares 3 passages with src2 (reprint.txt)` and the
review screen's Sources tab shows in its Notes column. A check run (CRL-94) has no `overlap`
stage and no overlap finding: it audits a report written elsewhere. A check of an edited report
(CRL-168) has no stage of its own either: it checks the edited report's key judgments against the
delivered run's `overlap` output, at the delivered run's `overlap_check`, once and on the whole
edited report, never on the analyst's sentences alone, and a delivered failure of `icd206.src.1`
made by this check alone is not carried over but checked again. Runs with one
source, and runs before CRL-277, have no `overlap` stage.

## Pattern checks cut short

A pack rule's `pattern` engine check (CRL-217) reads at most the first 5,000 characters of each
sentence (`MAX_SENTENCE`, CRL-256), so one long run of text without a sentence break cannot slow
the audit. A match that reaches the last two characters read does not count, since `$` and `\b`
there would test the cut rather than the sentence. At delivery, every run (report, check and
edited-report check) adds one line to `metadata.degradations` for each such rule that read only
part of a sentence of the delivered draft and found nothing in it, after the stages' own lines
and before any prompt-cut line below, cut to 200 characters with "…":

`pattern check cut short: rule <rule id> read only the first 5000 characters of a sentence in <where>, ...`

`<where>` names each place once, as findings do ("the scope note", "key judgment 2"). A sentence
the check failed is named in the rule's finding instead. The report is then `findings_open`, as
for any degradation.

## Prompts cut by the model server

A model server whose context length is below the configured `context_window` (Ollama's default,
a llama.cpp `-c` lower than configured) can read only part of a long prompt without an error and
report the tokens it read (CRL-239). At delivery, every run (report, check and edited-report
check) compares the UTF-8 size of each prompt its models answered with the prompt token count the
server reported, per model and backend. A model is flagged on a plateau: two or more of its calls
whose prompts are estimated at 2048 tokens or more (at 4 bytes a token) and whose counts sit
within 5% of the model's largest count and under half their estimate (R-CRL239-1,
`docs/m12-followups.md`). A count the server did not report, or reported as zero, is left out.
Each flagged model adds one line at the end of `metadata.degradations`, cut to 200 characters
with "…":

`prompt cut by the model server: <model> counted ~<largest count> tokens on <n> prompts of <smallest estimate>+ tokens; raise the server's context length`

The report is then `findings_open`, the line is listed under "Stages incomplete at delivery",
and `corelata run` exits 3, as for any degradation. The prompt sizes are kept in the run's
in-memory call log only (R-CRL239-2): `llm_calls[]` is unchanged, and a run that fails or is
rejected at the gate carries no line. The sizes of the prompts behind reused summaries (CRL-338)
are kept with them and judged too, apart from the run's own and together with them, so a run that
reads summaries a server had cut carries the line even when the server cuts nothing any more.

The line is a backstop, not a window check. Run prompts are sized at 2.5 bytes a token, so the
largest is about 0.625 of the window in 4-byte estimates; a count under half of that needs a
server window under about 0.31 of the configured one (`context_window` about 3.2 times too large,
more with reply room). It therefore fires only at
a mismatch of roughly 3.5x or more, and `corelata doctor`'s `model <key> context window` line is
the check for a window about 2x too small. Four bytes a token over-estimates text in scripts that
take more bytes a token (Cyrillic, Arabic, CJK): sources that are mostly in such a script can
raise the line on a server that cut nothing, since digest chunks filled to one budget can count
alike; `corelata doctor` settles it.

## Reused summaries

With `pipeline.reuse_digests` (the default), the parts of a long source's digest are kept in the
database and read by later runs in the project instead of being requested again (CRL-338). A
`digests[]` entry with such parts has `reused`, one entry for each, in order:

| Field | Meaning |
| --- | --- |
| `part`, `of` | which part of the source's digest, and how many it has |
| `made_by` | `run` (a report or a check), `suggestion` (Suggest value) or `change_check` (a check of what new sources change) |
| `made_by_id` | that run's or discovery's id; the run's own id when an earlier attempt of it, stopped by its worker's end, made the summary |
| `made_at` | when the summary was stored |
| `model`, `backend` | the model and the backend that wrote it |

`reused` is absent when the run's own calls made every part, and from every trace before CRL-338.
`sections` reads the same either way. A stage tried again after a failure reads the answers its
first try got; those are the run's own calls, so they are not listed.

## Source coverage

A report run that delivered a report (CRL-213) records, in its `rendering` stage's `output`
beside `status`, `coverage`: one entry per source, in source order, computed at delivery with no
model call.

| Key | Meaning |
|---|---|
| `source_id` | the source |
| `cited` | the refs of its units any claim of the delivered report cites, in document order |
| `read` | `[{ref, score}]`: units a model read in full that no claim cites |
| `not_read` | `[{ref, score, why}]`: units no model read in full; `why` is `summarised` (the writer of the delivered draft had the source's digest and knew the unit only from it) or `withheld` (that writer had the source in full and its `pipeline.writer_unit_budget_tokens` left the unit out). A source digested only after that draft was written (an overflow later in the run halves the budgets and digests again) keeps `withheld`: that writer never had its digest (CRL-220) |
| `hidden` | units with `meta.hidden` (CRL-137), counted, never listed |
| `suspect_uncited` | units with `meta.suspect` that no claim cites, counted, never listed (a cited suspect unit is in `cited`) |
| `ordered_by` | `ranker` or `lexical` (the run's `ranking` method): `read` and `not_read` go highest `score` first, document order breaking a tie, `score` rounded to six decimals; a unit the ranking did not score has no `score` key and goes after the scored ones (CRL-220; before it, such a unit read `0`); `document`: no ranker, document order, no `score` key |

Each unit is in exactly one place, in this precedence: hidden, cited, suspect and not cited, read,
not read. "Read" means read in full by the gate, the writer (any iteration), the auditor or the
verifier, and only from a request the model answered: a request refused for its length (the
halving ladder, spec §7.5) or that failed reads nothing, so a unit only it carried is `not_read`.
The digester is not counted as reading: a digested source's units are `summarised` unless one of
those roles read them in full (the gate reads a source digested only for the writer's budget; the
writer reads the units the ranker chose; the auditor and the verifier read the units a draft
cites). A unit cited by an earlier draft only is `read`. The likelihood probe (CRL-146) sends only
units the delivered claims cite, so it never changes a place.

The trace summary's `coverage` (`corelata trace`, the review screen's Sources tab) holds the counts
per source: `passages` (cited + read + not read, so M in "N of M passages cited" leaves out hidden
and uncited suspect units), `cited`, `read`, `not_read_summarised`, `not_read_withheld`, `hidden`,
`suspect_uncited` and `ordered_by`; `GET /api/runs/{id}/sources/{source_id}/passages` serves the
lists a page at a time with each unit's text. The database counts the lists for
`GET /api/runs/{id}/trace` and cuts the page for the passages route, and `GET /api/runs/{id}` (the
run's progress and its events) lists the stages without the `coverage` key (CRL-219), so no API
read decodes a whole list; `trace.json` keeps it. A check (its `rendering` output is still only
`{status}`), a run that delivered no report and every trace before CRL-213 have no `coverage` key
and no `coverage` in the summary.

## Invariants (spec §8.4)

1. Every claim in a report delivered `clean` has at least one evidence unit ref.
2. Every rule in the resolved pack has exactly one finding per audit iteration.
3. No judgment uses a likelihood term outside the pack lexicon.
4. The auditor never produces report text; only structured findings flow back to the writer
   and conveyor.
5. Every render is a pure function of `report`, `pack_snapshot`, `sources` and the open
   findings, all of which are in `trace.json`; with `format.production_statement` (CRL-139) also
   of `llm_calls`, `pack_hash`, `iterations` and `review_marks`, which are there too, and with
   `format.likelihood_probe` (CRL-146) of the `likelihood_probe` stage's output, and with
   `format.challenge_annex` (CRL-280) of the `challenge` stage's output. The probe's and the
   challenger's own calls are never listed in the section's models line.

## Compatibility

`schema_version` changes only when a reader of version N could misinterpret a version N+1
record. Adding optional fields does not bump it; renaming or removing a field, or changing a
field's meaning, does.
