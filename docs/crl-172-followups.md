# CRL-172 follow-ups: the PDF export

Rulings made while building the PDF export (spec §9, CRL-172 amendment), and what was left for
later. The owner chose option A: PDF/UA-1 and PDF/A-2a from the HTML render, with WeasyPrint.

## Rulings

- **R-CRL172-1 (one file, two claims).** WeasyPrint 70 writes PDF/A-2a (PDF 1.7, tagged);
  `render._weasy.Metadata` adds `pdfuaid:part="1"` to the same XMP description, with the PDF/A
  extension schema that declares the property (PDF/A-2 6.6.2.3; veraPDF fails the file without
  it). PDF/UA-2 needs PDF 2.0, which PDF/A-2 cannot be, so the pair is PDF/UA-1 and PDF/A-2a.
- **R-CRL172-2 (margin boxes).** The marking at the top and bottom of every page and "page N of
  M" are CSS margin boxes. WeasyPrint 70 tags their text but leaves its structure elements out of
  the tree (an artifact in the tree is PDF 2.0 only); veraPDF does not flag that, but PDF/UA-1
  wants running heads and feet to be pagination artifacts. A `write_pdf` finisher
  (`mark_pagination_artifacts`) turns every marked-content sequence the tree does not reach into
  `/Artifact <</Type /Pagination>>` and nulls its parent-tree entry; the test checks that every
  MCID in the content is reachable from the tree. The in-flow `p.marking` blocks stay as the
  tagged copy.
- **R-CRL172-3 (opacity).** `report.css` greys the claim ids and the run footer with `opacity`,
  which puts them in a transparency group whose marked content WeasyPrint 70 cannot tie to the
  tree (veraPDF ua1 7.1-3). The print stylesheet sets `opacity: 1` and a grey colour instead.
  WeasyPrint applies the print stylesheet as a user stylesheet, so every override there is
  `!important`.
- **R-CRL172-4 (fonts and glyphs).** Every font family is overridden to the vendored Noto Serif
  and Noto Sans (regular and bold, Latin/Greek/Cyrillic, 1.8 MB, OFL) under family names no host
  font has. Pango falls back to the host's fonts for a character they lack, so `render_pdf` first
  checks the page's text against the fonts' character maps and refuses with a `RenderError` that
  names the characters. — wider scripts: CRL-209
- **R-CRL172-5 (reproducible bytes).** No creation or modification date is written, and fonts
  are subset by HarfBuzz: WeasyPrint's fontTools fallback stamps each subset with the time, so a
  host without `libharfbuzz-subset0` gets a `RenderError` instead of a PDF that differs on every
  render. Bytes are the same for the same record on the same image; a different Pango or HarfBuzz
  (another base image) may lay text out differently.
- **R-CRL172-6 (nothing fetched).** The URL fetcher serves the four font files and refuses every
  other URL; with `fail_on_errors` a refusal stops the render (a `RenderError`) instead of
  leaving the resource out.
- **R-CRL172-7 (per-format export errors).** `export_error` stays one text column (no migration):
  a line per failed format, `DOCX export failed: ...` or `PDF export failed: ...`
  (`exports.export_failure`). The report route refuses a format only when its own line is there
  (`exports.format_failure`), so a failed PDF never blocks the DOCX. A run from before CRL-172
  has no stored PDF and no PDF line: its PDF is rendered from the stored record on the first
  request and cached under `pdf-plain`.
- **R-CRL172-8 (CLI).** `write_outputs` renders the DOCX and the PDF each on its own; when
  either fails, every other file is written and `ExportError` names each failure. A DOCX failure
  still makes `corelata run`, `check` and `export` exit 1, as before (it comes from the
  operator's own reference document). A PDF failure alone does not: it depends on the report's
  characters (glyphs the vendored fonts lack) and on the host (no Pango, no
  `libharfbuzz-subset0`), so the command prints `the PDF export failed: <reason>; every other
  file was written` on stderr and keeps its exit code (0, 3 with findings open, 4 gate rejected),
  which scripts read (`ExportError.fatal`). `corelata report --format pdf` needs `--out`.
- **R-CRL172-9 (claim ids).** As for the DOCX: never in a run directory's or the worker's stored
  PDF, only on an explicit request (`with_claim_ids`, `--claim-ids`). `render_outputs`'
  `docx_claim_ids` became `document_claim_ids`.
- **R-CRL172-10 (profile).** `format.language` (BCP 47, default `en`), `format.author` and
  `format.subject` (default empty) are left out of the dump at their defaults, so pack hashes do
  not move. The DOCX always sets its core properties from them (python-docx's own author is
  never left in); it replaces the styles' default run language only for a language other than
  `en`, so a reference's `en-GB` stays.
- **R-CRL172-11 (page).** US Letter, 22 mm by 20 mm margins.

## Later

- Wider character coverage — CRL-209. First step: vendor a symbols and math subset (Noto Sans
  Symbols 2 and Noto Sans Math, or a subset of them) covering arrows (→ ←), comparison signs
  (≤ ≥ ≠ ≈), geometric bullets (■ ● ◆), check marks (✓ ✗) and the private-use bullet U+F0B7
  that Word lists leave in pasted text, since those will be the commonest refusals. Then scripts
  beyond Latin, Greek and Cyrillic (CJK, Arabic, Hebrew, Indic) and emoji: vendor more Noto
  fonts, mind the image size, and right-to-left layout.
- The page size as a profile setting (A4 for customers outside the US).
- The pin `weasyprint>=70,<71` guards three uses of WeasyPrint internals (`render/_weasy.py`):
  the XMP generator, the finisher's reading of the tag map and the stream operators, and the URL
  fetcher. A WeasyPrint upgrade re-runs `tests/render/test_pdf.py` and `make pdf-validate`.
- WeasyPrint 70 never closes the sRGB profile it reads for the output intent; `render_pdf`
  silences that ResourceWarning around `write_pdf`.
