# Roadmap

What we're working on, what's next, and what shipped recently. Plans change; the
[changelog](CHANGELOG.md) is the record of what actually shipped.

## Now

- Waiting out a model-server outage: a run pauses and carries on when the server comes
  back, instead of failing the report after a few seconds.
- Exports that don't stop on one odd character: a control character in a report's text no
  longer makes the Word and PDF files fail.
- PDF sources: a short figure standing alone on a line is kept, not taken for a page
  number.
- Review screen: the Sources tab fits its pane, and shows what was not read in each source.

## Next

- Checking a new source against a project's accepted judgments, and saying which of them
  may need an update.
- Qualifying your own models role by role, with a dated record and a warning when a role's
  model has changed.
- Recording who started each report and who uploaded each source, in the trace and in the
  lists.
- Reading text in pictures inside Word documents by OCR, each repeated picture once.
- HTML and PowerPoint tables: a cited cell shows its column heading.
- Check runs mark arithmetic the analyst derived, instead of inferring it from cue words.
- A standards pack can name which of its rules carries each built-in engine check.
- Source readers: more WebVTT and SubRip edge cases, and signed Outlook messages named as
  signed, with how to save them so they can be read.
- The figure check says when a figure is in the cited passage but outside the quoted words.
- Every step of a run has a plain name, and the writing page names the one that is running.
- Review screen: a clear message when your groups can't be loaded, and a PDF passage's page
  shown once.
- Operator guide: how changes to a project's groups appear in the access audit log.

## Recently shipped

On `main`, for the next release:

- "Show in context" opens the passages before and after a cited one, in its source.
- `corelata pack test` checks a standards pack's rules on labelled examples, with your own
  auditor model.
- Uploads are read in threads of their own, so large scans no longer hold up the review
  screen.
- Subtitle files saved as UTF-16 or Windows-1252 are read.
- `corelata audit` reads an access audit log of any size, and the operator guide shows how
  to rotate the log.
- Symbols followed by an invisible variation selector are drawn in the PDF.
- The writer can only use likelihood terms that are in the standards pack.

In release 0.1.10:

- PDF export that is both accessible (PDF/UA-1) and archival (PDF/A-2a).
- An optional verifier, ranker and challenger, each on your own model servers.
- A figure check that compares the numbers and dates in a claim with the passages it
  cites.
- Sources that repeat each other's passages are flagged, so an echo isn't counted as
  corroboration.
- Handling markings taken from the sources, and an ICS 206-01 citation layout.
- Excel, PowerPoint, email, Outlook, subtitle and picture sources, and PDF tables read row
  by row.
- Projects limited to groups your sign-in proxy sends, and an access audit log.
- Support for your site's own certificate authority and mutual TLS, for Red Hat hosts with
  Podman, and for OpenSSL's FIPS provider.
- Re-checking a report edited outside Corelata against the run it came from.
- A model bake-off: `corelata bench` scores models on the same reports.
