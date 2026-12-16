# Roadmap

What we're working on, what's next, and what shipped recently. Plans change; the
[changelog](CHANGELOG.md) is the record of what actually shipped.

## Now

- A figure check: every number and date in a claim is compared with the passages it
  cites, and a claim whose figures the evidence doesn't contain is flagged for review.
- The review screen shows which source passages the report did not use, so a reviewer
  can see what the writer left out.
- Catching model servers that silently cut a long prompt to a smaller context window,
  instead of letting the run go on with part of its sources missing.

## Next

- Release 0.1.10, with everything under "Recently shipped".
- Access per project, using the groups your sign-in proxy already sends.
- An audit log of who opened, downloaded and decided on each report, for a site's
  security officer.
- Exact checks a standards owner can add to a pack: word lists, required text and
  patterns.
- Installing on Red Hat hosts with Podman, without Docker.
- Re-checking a heavily edited report quickly, and cancelling the check if it runs long.
- Spreadsheet numbers reach the model as the sheet shows them, without scientific
  notation or float noise.
- Model calls: a streamed reply that ends before its first chunk is retried, and the
  verifier and likelihood probe make their calls in parallel.
- Emails whose bytes don't match their declared character set are read correctly or
  flagged.
- Review screen: the ranked passages table shows each passage's text, the PDF download
  is offered only when the PDF export succeeded, and table headers are announced
  correctly by screen readers.
- A prompt order that lets model servers reuse their cache across a run's calls.
- PDF export renders arrows, comparison signs and check marks.
- Later: audio and image sources described by your own models, and a second standards
  pack for UK-style assessments.
- Docs: what Corelata reads and writes in the README, how changelog fragments work in
  CONTRIBUTING, and the system libraries the test suite needs.
- corelata.tech: a link to the public release, an up-to-date list of source formats, and
  install and how-to pages.

## Recently shipped

These are on `main` and go out in the next release.

- PDF export that is both accessible (PDF/UA-1) and archival (PDF/A-2a), with the
  handling marking on every page.
- An optional verifier that checks, claim by claim, whether the cited passages support
  each claim, shown on the review screen.
- An optional ranker on your own embeddings or rerank server, so the gate finds the
  passage that matters even when it uses other words.
- Streaming replies from model servers, so a long reasoning reply no longer times out.
- Re-checking a report the analyst edited outside Corelata against the run it came from.
- Handling markings taken from the sources and checked against the pack.
- Long sources are digested in parallel.
- Optional template sections: key assumptions and indicators, and a
  hypotheses-by-evidence matrix.
- An optional likelihood probe that re-estimates each key judgment's likelihood term.
- Excel, PowerPoint and saved-email sources, with limits on file size and passage count,
  hidden text kept from the models, and older Office formats refused with the format to
  save as.
- Uploads say how many passages a file gave, how many are hidden and what was not read.
- Outlook `.msg` sources, read like saved emails.
- Faster report re-render after each review mark.
- The operator guide covers every release file and how to verify its attestation.
