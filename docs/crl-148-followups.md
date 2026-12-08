# CRL-148 follow-ups: streamed replies

Rulings made while building CRL-148, and what was left for later. The owner chose option A:
streaming is opt-in per backend, `timeout_s` becomes an idle timeout between chunks with a
separate total timeout, and a cancel closes the connection.

## Rulings

- **R-CRL148-1 (no output setting).** `backends.<name>.stream` and `total_timeout_s` leave the
  config dump when unset and are left out of `config_hash`, as `store_reasoning` is (CRL-140): a
  streamed run's `trace.json` equals the whole-reply run's, hash included. The client assembles
  the deltas of the first choice (`content`, and `reasoning` or `reasoning_content` as the
  whole-reply path reads them), so stages never see whether a reply streamed.
- **R-CRL148-2 (the timeouts).** httpx's read timeout is already a wait for the next bytes, so
  `timeout_s` is passed as before and becomes the idle timeout of a streamed reply (the wait for
  the first chunk included). `total_timeout_s` defaults to unset, no limit: a reply that keeps
  coming is bounded by `max_output_tokens`, and a limit an operator did not choose would cut long
  reasoning, the case streaming is for. Setting it without `stream: true` is a configuration
  error, since a whole reply has only `timeout_s`. Both timeouts are transient errors, retried as
  a timeout always was.
- **R-CRL148-3 (usage).** A streamed request asks `stream_options: {include_usage: true}`; a
  server that sends no usage leaves `tokens_in` and `tokens_out` empty, as a whole reply without
  `usage` does. `stream_options` joins `stream` among the keys `request_extra` may not set.
  An error a server sends inside the stream after its 200 is a context overflow when it says so,
  otherwise transient (a server-side failure, as a 5xx is). A stream that closes without
  `[DONE]` or a finish reason is transient; `[DONE]` without a finish reason is accepted.
- **R-CRL148-4 (cancel).** The pipeline asks its observer every `CANCEL_POLL_S` (0.5 s) while a
  stage runs, and only when some backend of the run's config streams; otherwise a cancel waits
  for the stage to end, so a run without streaming polls and records exactly as before. A cancel
  cancels the stage's task: httpx closes the connection of the call in flight (the synthetic
  server counts the hang-up), the stage is recorded with `ok: false` and the error
  `cancelled while it ran`, and the cut call is not recorded (it has no reply or usage). The
  cut applies to every model call in the stage, streamed or not, since a stage is cancelled as
  a whole. The likelihood probe (CRL-146), which runs outside the stage ladder, is watched
  the same way and its cut row has `ok: false` and the same error; so is the re-digest an
  oversize reply sets off inside a stage, recorded as a second failed row of that stage. Every
  model call a run makes is inside one of these.
- **R-CRL148-6 (a failed poll).** A poll that raises while a stage runs reads as not cancelled
  and is logged at warning, so a brief database outage never cuts a stage (and the worker's
  retry of a database error never wipes a run for it). The check before each stage and the
  recording of each stage's result still raise, so a lasting outage surfaces as before.
- **R-CRL148-5 (the synthetic model).** `corelata fake-openai` answers a request with
  `stream: true` as vLLM does (a role chunk, the reasoning and the content in pieces of
  `--chunk-chars`, a finish chunk, usage when asked, `[DONE]`), derived from the whole reply it
  would send, and `--chunk-delay` waits before each chunk to rehearse a slow server.

## Deferred

- **Release step: rehearse streaming against real servers.** Before the release that ships
  CRL-148, run `corelata doctor` and a run with `stream: true` against vLLM and against Ollama:
  check that each accepts `stream_options`, sends usage in its last chunk, sends the reasoning
  deltas Corelata reads (`reasoning` or `reasoning_content`), and stops generating when a
  cancelled run closes the connection (the server's log shows the request aborted). A server
  that refuses `stream_options` cannot stream today; a switch to leave it out would follow.
- Progress events do not carry the tokens received so far for a call in flight; the progress
  stream still moves at each stage and each recorded call.
- The cancel poll reads the run's flag from the database every half second per running stage.
  The run channel's notifications (CRL-22) could wake the stage instead.
