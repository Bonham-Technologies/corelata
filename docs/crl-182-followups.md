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

## Later

- PPTX and DOCX parts not read (charts, SmartArt, pictures, embedded objects) are not yet reported
  on upload. — CRL-208
