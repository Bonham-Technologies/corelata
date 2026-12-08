# CRL-171 follow-ups: the optional ranker role

Rulings made while building the ranker (spec §7.4, CRL-171), and what was left for later. The
owner chose option A: an optional `roles.ranker` on the customer's own embeddings or rerank
server, off by default, with a BM25-style lexical weighting as the fallback. It ranks only the
run's own sources, keeps no index between runs and gives the analyst no search (spec §2.3:
Corelata is not a search engine over the customer's holdings).

## Rulings

- **R-CRL171-1 (config).** `models.<key>.kind` is `chat` (the default, left out of the dump so
  every existing config hashes as before), `embeddings` or `rerank`. `roles.ranker` must name an
  `embeddings` or `rerank` model and every chat role a `chat` one; `validate_config` refuses a
  mix-up. The ranker is not in `RolesConfig.all_roles()`, which lists chat roles. Its settings
  are `pipeline.ranking.writer_budget_tokens` (4000) and `batch_units` (32), left out of the dump
  at their defaults.
- **R-CRL171-2 (endpoints).** Relative to the backend's `base_url`: `POST embeddings` (OpenAI's
  shape, the statement first in `input`, scores the cosine of each unit's vector with the
  statement's) and `POST rerank` (Cohere's shape with `top_n` set to every document: vLLM's
  `/v1/rerank`, and llama.cpp's `/v1/rerank` alias of `/reranking`). The calls go through
  `OpenAICompatBackend`, with its key, `timeout_s`, `max_concurrency` and error classes, under the
  run's retry policy; the model's `request_extra` is merged under Corelata's keys. A backend kind
  without `embeddings`/`rerank` methods cannot serve a ranker, and the run falls back.
- **R-CRL171-3 (when and what is scored).** Once per report run, after `ingesting`, every unit the
  models may read (hidden units are not among them), in batches sent side by side. A unit longer
  than the model's `context_window` (at its `bytes_per_token`) is scored on its beginning. Check
  runs and discoveries do not rank: a discovery has no statement to rank against.
- **R-CRL171-4 (where it is recorded).** No migration and no `RunRecord` field: the `ranking`
  stage row's output holds the model, kind, method and count; the gating and drafting outputs
  hold the units they chose (`ranked_units`). `TraceSummary.ranking` joins them.
- **R-CRL171-5 (the writer's units).** The writer's template is unchanged (no new prompt
  version): the ranked units reach it as ordinary `units`, after the others, in document order,
  and the template already tells it that only a unit known from the digests needs no quote. The
  engine's quote check follows: a ranked unit needs a quote under `required`. Its budget is its
  own, on top of `writer_unit_budget_tokens` in the window check, and halved with the others on
  an oversize retry.
- **R-CRL171-6 (failure).** Any error from any batch, after the retry policy, leaves the whole
  run on the lexical weighting (no mix of the two); the batches still in flight are
  cancelled at once, so a dead server costs one batch's retries, not every batch's; the error
  recorded is that of the first failed batch in document order. The batches run as plain tasks,
  not a task group: on Python 3.12 a task group cancels the run's own task when a batch fails,
  so a cancel of the run (a stopped worker, Ctrl-C) landing beside a batch failure became a
  fallback and the run went on, and every fallback left a cancel request on the run's task that
  turned a later timeout into a cancellation. A cancel of the run is never a fallback: it waits
  for every batch to end, through a second cancel too, then ends the run cancelled. The `ranking`
  row records `ok: false` with the error, the report a degradation line, so its status is
  `findings_open` like any degraded run.
  On the fallback a digested source's unit that shares no statement word is never added for the
  writer; the gate's order is the weighting's, then document order.
- **R-CRL171-7 (doctor).** A non-chat model gets one small scoring call (two passages against the
  probe statement) through the run's own `score_batch`, in place of the test completion; a
  failure fails its line, since every run would degrade.
- **R-CRL171-8 (bench).** Two real scenarios (`paraphrased-evidence`, `long-source-buried-figure`)
  and a new expectation, `cited_units` (the report cites at least these units), measure gate
  verdict and cited-unit recall; `corelata bench --without-ranker` plays a set with the ranker
  unset, and `bench.json`'s `models` names the ranker when it is set. The real set's rule of two
  or three units per source does not hold for these two. The dev stack sets a ranker (the fake
  server answers both endpoints), so the end-to-end journeys and axe scans cover the Process
  tab's section.
- **R-CRL171-9 (with streaming, CRL-148).** The embeddings and rerank calls never stream: they
  go through `_send` as whole replies on a backend with `stream: true` too, with neither `stream`
  nor `stream_options` in the body, and `request_extra` cannot add them (the reserved keys hold for
  every model kind). `timeout_s` bounds each scoring reply as on a backend that does not stream;
  `total_timeout_s` bounds a streamed chat reply only and does not apply to them, so on a
  streamed backend that also serves the ranker, `timeout_s` must cover a whole batch (a separate
  ranker backend, as the operator guide shows, keeps the two apart). The `ranking` stage runs
  through `_watched` like every other stage: with a streamed backend a cancel cuts it, cancels
  its batches, and records the row with `ok: false`, no `output` and `cancelled while it ran`;
  `rank_units` lets the cancel through (`except Exception` does not catch it), so it is never the
  lexical fallback. Doctor's ranker probe is `score_batch`, as a run sends it, and its chat probes
  stream when their backend does.

## Deferred

- Release rehearsal: run `corelata doctor` and `corelata bench --scenarios real --only
  paraphrased-evidence --only long-source-buried-figure` against a real embeddings model and a
  real reranker (vLLM, and llama.cpp with `--reranking`), with and without `--without-ranker`,
  and post the gate verdicts and cited-unit recall on the ticket. The synthetic ranker (five-letter
  stems) cannot show what a real one finds.
- Instruction-style embedding models that want a query prefix (E5's `query: `, BGE's
  instruction) get the statement as it is; a per-model prefix setting would help them.
- `context_window` is at least 2048 for every model kind, so a reranker with a shorter window
  (512-token cross-encoders) cannot have its units clipped to fit; serve it with the server's own
  truncation (vLLM's `truncate_prompt_tokens` through `request_extra`) until the floor depends on
  the kind.
- The discovery's gate ("what could these sources support?") still reads units by document
  order; a ranker could order them by each candidate, at one call per candidate.
- The Help dialog's list of steps does not describe the ranking step, and the writing page does
  not list it (it is quick and not a state).
