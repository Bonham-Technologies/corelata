# CRL-170 follow-ups: parallel digests

The ticket ships in two pull requests: this one (option A) requests digest chunks concurrently
and makes the bench report wall time per stage; the next (option B) adds writer and auditor
prompt versions whose per-iteration values come after the stable content (acceptance criteria 4
and 5). This file records how the open choices of the first were settled and what is left.

## Rulings

- **R-CRL170-1 (one pool for the run's chunks).** Every chunk of every source to digest is
  requested together, not source by source, so a run with several long sources fills the
  server's slots too. The digest stage holds to the writer backend's `max_concurrency` itself, as
  well as the OpenAI-compatible client, so a backend kind from a plugin that does not limit
  itself is still sent at most that many digest requests at once. A chunk holds its slot through
  its retries and its repair turn.
- **R-CRL170-2 (the trace in document order).** Each chunk records its model calls into a log of
  its own; when the stage ends, those records join the run's log in document order (source, then
  chunk, each chunk's attempts in order). The digests, the `llm_calls` order and the usage totals
  are therefore those of one request at a time, whatever order the replies arrive in.
- **R-CRL170-3 (a failure).** A chunk that fails (its repair turn rejected, or its retries spent)
  cancels the outstanding chunks and fails the stage with its own error, as before; when several
  have failed by then, the first in document order is raised. The trace keeps every call that
  finished, including those of chunks after the failed one, which a one-at-a-time run would not
  have made.
- **R-CRL170-4 (a cancel).** Cancelling the run's task cancels every outstanding digest request;
  none is left running, and a cancel that comes while a failed chunk's siblings are being
  stopped is still a cancel, not the chunk's error. The stage waits on the chunks itself rather
  than in a `TaskGroup`, whose Python 3.12 version leaves the run's task marked as cancelling
  after a child fails and drops such a cancel. The analyst's Cancel is still honoured between
  stages (the worker reads the cancel flag there), so it takes effect when the digest stage
  ends; with the requests concurrent, that is sooner than before.

## Later

- The before and after numbers the ticket asks for (`corelata bench --scenarios real` wall time
  per stage, from one local server such as vLLM or llama.cpp and one OpenAI-family provider) are
  a release rehearsal step: the synthetic model answers at once, so CI cannot measure the gain.
  Post them on the ticket before the release. — CRL-170
- ~~Cache-friendly prompt order (option B): new writer and auditor prompt versions with every
  per-iteration value after the rules, lexicon and sources, a test that the draft and revision
  requests share their first bytes, and older versions rendering byte for byte.~~ — CRL-170,
  CRL-206 (`docs/crl-206-followups.md`; the release measurement stays with the item above)
- Honouring a Cancel inside the digest stage, between chunk requests, belongs with streaming
  and when Stop takes effect. — CRL-148
