# CRL-206 follow-ups: cache-friendly prompt order

Part B of CRL-170: new writer and auditor prompt versions whose text is the same at every
iteration of a run, with what changes between a first draft and a revision, or between two audit
passes, after the stable content, so a server's prefix cache reuses it. Spec: the CRL-206
amendment beside CRL-137's.

## Rulings

- **R-CRL206-1 (the stable content is in the payload).** The rules, the lexicon and the sources
  reach the models in the user message's `INPUT_JSON`, after the system prompt. A system prompt
  that differs anywhere therefore ends the shared prefix before all of them, so `writer/v10`
  names no iteration: "Iteration N." leaves its first line, and the revision, reviewer and
  analyst-guidance paragraphs, which `writer/v9` showed or hid by iteration, are always shown (the
  reviewer one on a rerun from a review, the guidance when there is some) and say which iteration
  they are for by `INPUT_JSON.iteration`. The writer's payload already put `prior_draft`,
  `findings` and `iteration` after the stable keys and is unchanged. The blank lines `writer/v9`'s
  iteration conditions left go with them.
- **R-CRL206-2 (the auditor's payload order).** The auditor's prompt names no pass, but its payload
  put `draft` first. It now lists `rules`, `lexicon`, `value_statement` and `prior_reports` first
  and `draft` and `cited_units` last (`stages.audit.auditor_payload`, which `corelata doctor`'s
  auditor probe also sends). The order is the payload's, not the template's, so a `prompts_dir`
  auditor override gets it too; `auditor/v7` is `auditor/v6` with its input sentences in that
  order, so a built-in run's `prompt_versions` tells the two orders apart.
- **R-CRL206-3 (older versions).** Every earlier writer and auditor version renders byte for byte
  as before (`tests/prompts/test_old_versions.py`, digests taken on main before the change). The
  writer stage now passes `reviewer_findings` for the run rather than for iteration 0; every
  earlier version tests `iteration == 0` itself, so their renders do not change.

## Later

- The release measurement (prefix-cache hit rate or revision latency on a vLLM or llama.cpp
  server, before and after) is a release rehearsal step, as for CRL-170: post it on the release
  ticket with the other real-server numbers. — CRL-225
- ~~With `structured_output` `json_object` or `none`, the auditor's by-rule schema is spelled in its
  system prompt and its `UnitRef` and `ClaimId` enums name the draft's cited units and claims, so
  two audit passes differ inside the system prompt and share only its start. Moving the spelled
  schema after the payload would change every role's request in those modes.~~ — CRL-247 (every
  role's spelled schema now follows the input in the user message)
- ~~The conveyor's prompt shows its findings paragraph only when it has findings, and its payload
  puts `draft` first, so its passes share little; it was outside this ticket.~~ — CRL-247
  (`conveyor/v6`, its payload's stable keys first)
