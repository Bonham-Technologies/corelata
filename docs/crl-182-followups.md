# CRL-182 follow-ups: what an upload read and left out

The upload's answer (`SourceView`) gains `units`, `hidden_units` and `notices`, and the new
report page shows them on the file's chip and in the source list.

## Rulings

- **R-CRL182-1 (counts).** `units` and `hidden_units` are counted in the database from the stored
  `source_unit` rows (`meta.hidden`), as `records.unit_counts` counts a run's, so a source stored
  before CRL-182 has exact counts too. `units` includes the hidden ones.
- **R-CRL182-2 (notices).** The notices are worked out once, at upload, by the parse that already
  runs off the event loop (`units.read_source`); `make_source` drops them, so the CLI, the bench
  and the profiler are unchanged and a `Source` never carries them. They are stored in the source
  row's provenance under `store.runs.NOTICES_KEY`, written on every upload (an empty list when
  nothing was left out, so "nothing" and "not recorded" stay apart), and `load_source` and
  `SourceView` take the key out: a run, its trace and the writer's payload are byte-identical to
  before. No migration. Rolling back to a version without this change would let the key reach the
  writer's `provenance`.
- **R-CRL182-3 (EML).** A named part is an attachment when it has an attachment disposition, or a
  file name and is not a picture; pictures, forwarded messages too deep to read and other parts
  with nothing to read are `parts_not_read`. The `attachments` unit's text is unchanged.
- **R-CRL182-4 (types).** `NoticeCode` and `SourceNotice` live in `corelata.schema.document` beside
  `SourceDocument`, which carries them (the source module imports the document module, so the
  other way round would be an import cycle), and are exported from `corelata.schema`.
- **R-CRL182-5 (XLSX).** A formula cell counts when its saved `<v>` is missing or empty, except a
  string formula's (`t="str"`) empty `<v>`: Excel and LibreOffice save a formula that gives `""`
  that way, so it is a saved value, the empty string, and resaving the workbook would not change it.

- **R-CRL208-1 (DOCX and PPTX notices, codes and counts).** Three codes, one notice per code,
  built in `ingest/notices.py` from the trees python-docx and python-pptx already hold:
  `objects_not_read` (DOCX and PPTX: pictures, charts, SmartArt diagrams, embedded objects, video,
  audio clips, DOCX equations, and other objects, such as a PPTX shape saved in
  `mc:AlternateContent`, which python-pptx skips), `text_parts_not_read` (DOCX: headers, footers,
  footnotes, endnotes, text boxes, and body text outside the runs ingest reads, named by its nearest
  wrapper: content control, tracked insertion or move, nested table, or "other paragraph") and
  `comments_not_read` (DOCX `w:comment`, PPTX legacy `p:cm`, modern `cm` and `reply`: each reply
  is a comment). A notice's `count` is the sum of the kinds its text names, in a fixed order, at
  most five kinds and "and N more" counting the rest's items. Body text is counted by complement:
  every non-blank `w:t` whose run ingest does not read, once per paragraph and kind, or once per
  nested table. Objects are counted in the DOCX body (a header's logo is not one) and on slides
  (hidden ones and groups included). A picture in a group or a text box counts once; an embedded
  object's preview picture is the object. Footnotes and endnotes of type `separator`,
  `continuationSeparator` and `continuationNotice` are not counted. The DOCX footnotes and
  endnotes parts and the PPTX comment parts, which the libraries keep as bytes, are parsed with
  entities and the network off; DOCX comments are found through the package, never
  `Document.comments`, which would add a comments part. Each kind is counted inside a guard that
  catches any exception: a part that cannot be counted gives no notice for its kind, and the file
  is read as before. Rolling back to a version without these codes would fail to validate a
  source row that holds one (`stored_notices`), as R-CRL182-2's rollback note says of the key.
- **R-CRL208-2 (what is not counted).** `mc:Fallback` copies (Word saves a text box, and
  PowerPoint a newer chart, twice), moved-away text (`w:moveFrom`) and deletions, a table of
  contents (`w:docPartGallery` "Table of Contents": its text repeats the headings), slide layouts,
  masters and notes slides (template text and logos, never the deck's content) are not counted. A
  header or footer counts only when a letter or digit is left outside its field results (runs
  between a `w:fldChar` `separate` and its `end`, and `w:fldSimple`), so a page number alone gives
  no notice and a marking banner does; "Page 1 of 3" still counts through its literal words, known
  noise left as it is.
- **R-CRL208-3 (speaker notes).** PPTX speaker notes are read (`slide:N/notes`, CRL-142), so they
  give no notice; the ticket's example predates CRL-142.

## Later

- ~~PPTX and DOCX parts not read (charts, SmartArt, pictures, embedded objects) are not yet
  reported on upload.~~ — CRL-208
- ~~DOCX body text that Word shows but ingest does not read (tracked insertions and moves, content
  controls such as a cover page's title, smart tags, `w:fldSimple` results, `w:dir`/`w:bdo`
  runs, nested tables, rows or cells wrapped in a content control) is now reported, not read.
  Reading it is a separate fix.~~ — CRL-251 reads it (`ingest/docx_body.py`), except nested
  tables, table rows or cells wrapped in a content control, and wrappers nested more than 32 deep,
  which are still reported; the "tracked insertion" kind is gone from the notice.
