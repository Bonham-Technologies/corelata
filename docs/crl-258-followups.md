# CRL-258 follow-ups: the MSG reader against more real and hostile Outlook files

Follow-up to CRL-164 (`engine/corelata/ingest/msg.py`). The directory is walked in a loop and
bounded, signed messages and compressed RTF bodies are read, and the app image's office smoke test
reads two messages. The ticket's six items are ruled below; the one left open is item 6. The
operator guide's MSG paragraph, stale since CRL-164 ("Outlook `.msg` files are not read"), is
rewritten in a pull request of its own, because corelata.tech's docs are built from the guide and
site text waits for the owner's merge.

## Rulings

- **R-CRL258-1 (attached messages nested deep; item 1).** olefile builds the directory's tree of
  storages recursively, so a chain of a few hundred attached messages (each one attached to the
  one before, 400 KB for 500 of them) ran out of stack and was refused as "nested too deeply to
  read", at a depth that depended on the caller's stack (180 levels under pytest). `_Ole` now loads
  the directory itself, with olefile's checks in olefile's order, in a loop, and loads entries
  only three storages deep: the message, its attachments, an attached item and the streams of
  each, which is all the reader reads. Such a chain is now read, its first attached message named
  as before, as the EML reader names a forward too deep to read rather than refusing the email
  (`test_a_chain_of_attached_messages_is_read_however_deep_it_nests`, which failed before: the
  500-level chain was refused). The `RecursionError` guard stays for the email package's parser,
  which a signed part now reaches (R-CRL258-2), and is tested on a real signed part of 1,200 nested
  multiparts; the test that monkeypatched `_Ole` to raise it is gone.
- **R-CRL258-2 (signed messages; item 2).** `IPM.Note.SMIME.MultipartSigned` and (newly)
  `IPM.Note.Secure.Sign` are signed, not encrypted; the second was refused as encrypted before.
  A signed message is read from its body properties when Outlook kept them, as before. With
  neither body, it is read from its signed part: the attachment typed `multipart/signed` (MIME tag)
  or named `smime.p7m`, whose data (`PR_ATTACH_DATA_BIN`, read under the stream budget) is a
  multipart/signed MIME message. The EML reader reads it as it reads that MIME saved as `.eml`:
  the signed content as a mail client shows it, hidden text and plain-text paragraphs the HTML
  leaves out kept hidden, a PGP message refusing the file; its attached files are named in the
  attachments unit (an `smime.p7s` signature sent as an attachment among them, as in an `.eml`),
  its other parts counted as "other parts of the signed message", and its unreadable characters
  given their CRL-229 notice. The signed part itself is then not named. A signed part with no
  data, with an opaque signature (`application/pkcs7-mime`) or anything but multipart/signed MIME,
  or with nothing in it to read is named by its file name and counted as a "signed part" in the
  parts notice, and a message with no other text is refused as "contains no usable text: its
  signed part could not be read". The signature is never verified: the reader reads text, it does
  not vouch for its sender. The message's own date and origin hints still come from its
  properties, never from the signed MIME's headers.
- **R-CRL258-3 (the directory's memory; item 3).** olefile keeps an object for every directory
  entry it loads, measured with `tracemalloc` at about 1.15 KB each (100,000 entries: 119 MB at
  peak; 300,000: 345 MB), and the upload limit holds 1.5 million. `MAX_DIRECTORY_ENTRIES` is
  100,000: a file whose directory's sector chain, followed through the FAT no further than the
  FAT's own length (as olefile reads it), holds more entries is refused as "not a readable MSG file
  (its directory holds more than 100,000 entries)" before any entry is loaded, which also bounds
  the directory's bytes to 12.8 MB. A real message holds a few dozen entries for itself and each
  attachment. Before, 100,001 empty streams loaded every entry and were refused only as holding no
  text.
- **R-CRL258-4 (compressed RTF bodies; item 4).** A message with neither a plain-text nor an HTML
  body (nor, when signed, a readable signed part) is read from `PR_RTF_COMPRESSED`, decompressed in
  the repository (`ingest/msg_rtf.py`, MS-OXRTFCP: LZFu with its CRC checked, or MELA stored as is;
  no new dependency). The compressed stream is read under the stream budget like any other; the
  output is capped at `MAX_RTF_BYTES`, 4 MB, which on a hostile body of the costliest tokens took
  about 3 seconds here to decompress and tokenize (the units read from it then cost what any
  reader's units do, refused only past the 50,000-unit cap: CRL-273), and is not counted against
  the stream budget, since RTF often compresses better than the budget's four to one. RTF that
  encapsulates HTML (`\fromhtml1` in its header, MS-OXRTFEX: in the document's own group, the
  first top-level one, outside any skipped destination, before any text; anywhere else it is
  ignored, so it cannot stop `\v` text being marked hidden or drop the text before it) gives that HTML, read as the HTML body is, with CRL-137's hidden
  text; `\htmlrtf` text, which only an RTF reader shows, and `\*\mhtmltag` copies are left out.
  Other RTF is read conservatively: the destinations that are RTF's own or not read elsewhere
  either (font, colour and style tables, document info, pictures, objects, headers, footers,
  footnotes, annotations, field instructions, shapes and their results, index and
  table-of-contents entries, list numbers, the copy of a nested table for readers without
  nesting, and
  any unknown `\*` destination, a line end between `\*` and its word included) are left out,
  `\binN` data skipped, each paragraph, table cell and row is a unit (`para:N`), whitespace is
  collapsed, and hidden text (`\v`, or `\fs0`, a zero font size, as HTML's `font-size:0`) is kept
  apart as a hidden unit after its paragraph. Colours are not compared, as HTML's stylesheets are
  not evaluated. Characters are decoded in the current font's code page (CRL-293, under Later),
  else in the RTF's `\ansicpg`, else the message's code page;
  `\uN` (surrogate pairs joined) and `\ucN` are honoured. Reading stops where the document's own
  group closes (R-CRL275-1). Groups nest at most 512 deep. A body that
  cannot be read (cut off, of an unknown compression, failing its CRC, larger than 4 MB, or nested
  deeper) is counted as an "RTF body" in the parts notice, and a message with no other text is
  refused as "contains no usable text: its RTF body could not be read". A PGP message in the RTF
  refuses the file as encrypted. The RTF body is read only when there is no other body, as the
  ticket asks; when there is one, it is not compared with it.
- **R-CRL258-5 (notices).** The parts that are not read and are not attached files share one
  `parts_not_read` notice, one per code as R-CRL208-1 has it: one kind keeps CRL-182's wording
  ("2 inline pictures were not read", "1 RTF body was not read"), and several are counted together
  and named by kind ("4 parts were not read (2 inline pictures, 1 RTF body, 1 signed part)",
  `notices.kinds_notice`). No notice code was added, so the API schema is unchanged.
- **R-CRL258-6 (the office smoke test; item 5).** The test file writer moved from
  `tests/ingest/msgfile.py` into the package as `corelata.testing.msgfile`, beside
  `corelata.testing.pdf`, so the app image, which has no tests directory, can build a message.
  `deploy/tests/office_smoke.py` builds two: one with an HTML body holding a hidden paragraph and an
  attachment, one with only a compressed RTF body holding `\v` text, and checks every unit and its
  hidden mark. It ran against the engine environment in this change (the second message failed
  before it, with no text); the image run (`check-app-image.sh`, from `make airgap-test` in CI's
  `airgap` job) was not run here, for lack of a Docker daemon.
- **R-CRL258-7 (an Outlook-saved fixture; item 6, not done).** No test reads a file Outlook
  saved. Outlook cannot run here, a file this repository's writer builds is not one Outlook saved,
  and sample `.msg` files on the internet carry no clear licence or provenance and may hold real
  people's mail, so none was downloaded. The fixtures stay generated: `corelata.testing.msgfile`
  follows MS-CFB and MS-OXMSG, and the decompressor is checked against MS-OXRTFCP's own two
  examples. See Later (CRL-274).
- **R-CRL275-1 (the document's closing brace; CRL-275).** An RTF reader stops where the
  document's own group, the first top-level one, closes; this reader went on, so
  `{\rtf1\ansi Shown.\par}{After close.\par}` gave both paragraphs, and a second top-level group
  counted as the header for `\fromhtml1`, so `{\rtf1\ansi}{\fromhtml1 B{\v hid}}` was read as the
  HTML `Bhid`. Reading now stops at that brace, and `\fromhtml1` is honoured only inside that
  group. What follows it is read for nothing but whether it holds text, in a fresh state, as
  plain RTF and no further than its first paragraph with text: when it does (hidden text
  included), the parts notice counts a "part of the RTF body past its end" ("1 part of the RTF
  body past its end was not read", or named among the other kinds, R-CRL258-5); when it holds
  none (a line end or NULs Outlook leaves, an RTF-only destination, a stray brace), it is dropped
  with no notice. A message whose only text is past that brace is refused as containing no
  usable text, as one with an empty RTF body is. What follows that brace cannot make the body
  unreadable: groups there nested past the 512 limit count as a part past its end, and the body
  is still read. A body that never closes its group (cut off) is read to its end, as before. No notice code was added, so the API schema is unchanged.
- **R-CRL275-2 (`\fromhtml1` after a leading byte of text; CRL-275).** Not honoured: a
  `\fromhtml1` after any text, one byte of it in the header (`{\rtf1\ansi V\fromhtml1 ...}`) or
  before the document's group (`V{\rtf1\ansi\fromhtml1 ...}`), leaves the RTF read as RTF, its
  `\v` text marked hidden. This follows MS-OXRTFEX 2.2.3.1 (Recognizing RTF Containing
  Encapsulation): a reader concludes the document is pure RTF if any token other than a begin
  group mark or a control word comes before the `FROMHTML` control word, and the document should
  start with `{\rtf1`; 2.1.3.1.2 places `\fromhtml1` after `\rtf1` and before `\fonttbl`. The
  rule fails safe: read as RTF, hidden text stays marked hidden, where read as HTML the `\v` text
  would be shown. The same section's limit of the first 10 tokens (a SHOULD, which Exchange 2019
  sometimes looks past) is not applied: a `\fromhtml1` later in the header, before any text and
  outside a skipped destination, is still honoured. Ruled from the specification's text alone;
  the Outlook-saved fixtures of CRL-274 may revisit both points.

## Later

- Outlook-saved fixtures (item 6, CRL-274, needs-operator): someone with Outlook saves synthetic messages (no real people;
  `example.org` addresses) of each kind the reader handles (plain text, HTML, RTF only, clear-signed
  with no body properties, with an attached file and an attached Outlook item, with an inline
  picture) into `engine/tests/ingest/fixtures/`, with a note of who saved them, with which Outlook
  version, under the repository's licence, and a test reads each. Needs the owner or a person with
  Outlook.
- Opaque-signed S/MIME (`IPM.Note.SMIME` with `application/pkcs7-mime; smime-type=signed-data`) is
  still refused as encrypted: telling it from an encrypted message, and reading it, needs a CMS
  (ASN.1) parser.
- ~~RTF that switches code page by font (`\fcharset` in the font table, such as a Cyrillic or CJK font
  in a Western `\ansicpg`) reads its `\'hh` bytes in the document's code page, not the font's~~:
  CRL-293 reads each font's `\fcharset` and `\cpg` from the font table (a font's `\cpg` wins over
  its `\fcharset`) and decodes text bytes in the current font's code page: `\fN` sets the font,
  `\plain` restores the default one (`\deff`), and a group's end restores the font of the group
  around it. The Windows character sets map to their code pages (204 to 1251, 128 to 932, 129 to
  949, 134 to 936, 136 to 950, and the other national sets); ANSI (0), the default (1), the symbol
  set (2) and a charset not mapped read in `\ansicpg`, as before, and so does a font the table does
  not describe. A double-byte character's lead and trail bytes are decoded together, whether
  written as two `\'hh` escapes, with a line end between them, as an escape and a literal
  character, or with an escaped `\\`, `\{` or `\}` as the trail byte (those three symbols are now
  read as bytes of text, so after a `\uN` each counts as one of the characters it skips). Bytes
  the font's code page cannot read (a lead byte whose group ends, or the body ends, before its
  trail byte) show as replacement marks and are counted in CRL-229's notice ("1 character could
  not be read and shows as a replacement mark ..."), as the EML reader counts them; in RTF that
  encapsulates HTML, only the marks in the text the reader sees count. The font table costs one
  entry for each font it describes and one lookup for each code page it names, so a 4 MB table of
  fonts is read in linear time; a `\cpg` that is no Windows code page number (outside 1 to 65535)
  is ignored, so the font reads in its `\fcharset`'s code page or the document's, and a hostile
  table of distinct `\cpg` numbers costs at most 65,535 lookups (about 1.5 s for 4 MB).
- ~~Units are counted against the 50,000-unit cap only after a reader has built them all, so a
  hostile 4 MB RTF body of 1.39 million paragraphs took 23 seconds and 2.6 GB before it was refused
  (QC's measurement; the MSG, EML and HTML readers share it, as before this change)~~: CRL-273 stops
  each reader as it passes the cap, as `tabular.py` does. The HTML, EML and MSG ingestors take
  `max_units` from `ingest_file`, as the tabular ones do, and count each unit once as they build it
  (`base.UnitCount`; a break is no unit, as `ingest_file` counts): the HTML reader's blocks, hidden
  ones included; the EML and MSG readers' plain-text paragraphs, split one at a time
  (`base.iter_paragraphs`), a forward's subject, sender and date, and an alternative's plain-text
  paragraphs once compared with the HTML; the RTF reader's paragraphs as it closes them; the subject
  and the attachments unit. Past the cap the file is refused with the same `too_many_units` error,
  so a file is refused exactly when it was before, but for one that also fails to read: a
  message, or an RTF body that cannot be parsed, which passes the cap before its error is
  reached is refused for its size, where before it gave that error or (an RTF body, passed
  over) was read without the body. Measured here: that RTF body (1.4 million
  one-character paragraphs) is refused in 0.5 s at 155 MB (20 s and 2.6 GB before), a million HTML
  paragraphs in 0.9 s at 364 MB (lxml's tree of the whole page, which is still parsed first), and
  1.5 million plain-text email paragraphs in 0.8 s at 195 MB (17 s and 2.7 GB before). Still built
  whole, as before: an alternative's plain-text paragraphs, split in full as strings before they are
  compared, and breaks, which count as no unit, so a body of nothing but `<hr>` or `* * *` is not
  stopped by the cap (not tracked).
