"""PDF render (CRL-172): the HTML render's page, printed by WeasyPrint as one file that is both
PDF/UA-1 (accessible: tagged headings, lists and links, a title and a language) and PDF/A-2a
(archival: fonts embedded, nothing fetched, an sRGB output intent).

The page is `render_html`'s with two differences (`for_pdf`): each source reference number links
to its entry in the sources list, and `templates/report-print.css` styles it for paper: the
vendored fonts, the handling marking at the top and bottom of every page and "page N of M". The
in-flow markings stay, as the tagged copy a screen reader reads.

Same inputs, same bytes: the file has no creation or modification date, and the fonts are the
vendored ones, subset by HarfBuzz: Noto Serif and Noto Sans (Latin, Greek and Cyrillic), then
subsets of Noto Sans Symbols 2 and Noto Sans Math for arrows, math signs, check marks and
geometric shapes (CRL-209, `scripts/build_symbol_fonts.py`). Pango silently falls back to the
host's fonts for a character the vendored ones lack, so such a report is refused (`RenderError`)
instead; the counter-cases annex (CRL-280), which is no part of the report, never is: it shows
such a character as a box and says so. U+F0B7, the bullet Word's Symbol font leaves in pasted
lists, is drawn as U+2022, and the variation selectors U+FE0E and U+FE0F, which only ask for a
symbol's text or emoji look, are left out (CRL-283): both only in the page and title handed to
WeasyPrint, so every other export keeps the source's characters.

WeasyPrint is imported on the first render, not with this module: a host without Pango loses the
PDF (a `RenderError`) and nothing else. Renders run one at a time (`_LOCK`); the callers run them
in a thread, off the event loop (CRL-118)."""

import importlib
import threading
import unicodedata
import warnings
from dataclasses import replace
from functools import cache
from pathlib import Path

from fontTools.ttLib import TTFont
from lxml import html as lxml_html

from corelata.ingest.base import printable
from corelata.render.docx import RenderError
from corelata.render.html import render_html
from corelata.render.outline import Item
from corelata.schema import Finding, Report, Source
from corelata.schema.challenge import Challenge
from corelata.standards.schema import ResolvedPack

_HERE = Path(__file__).parent
FONTS_DIR = _HERE / "fonts"
FONT_FILES = (
    "NotoSerif-Regular.ttf",
    "NotoSerif-Bold.ttf",
    "NotoSans-Regular.ttf",
    "NotoSans-Bold.ttf",
    "NotoSansSymbols2-Subset.ttf",  # CRL-209: geometric shapes, dingbats, misc. symbols
    "NotoSansMath-Subset.ttf",  # CRL-209: arrows and math operators
)
# CRL-209: Word's Symbol-font bullet, a private-use character, drawn as the bullet it shows.
# CRL-283: the variation selectors, which draw nothing and no vendored font maps, left out.
_PDF_ONLY = str.maketrans({"\uf0b7": "\u2022", "\ufe0e": None, "\ufe0f": None})
PRINT_CSS_PATH = _HERE / "templates" / "report-print.css"
PDF_VARIANT = "pdf/a-2a"  # with pdfuaid:part 1 added to its XMP (render._weasy.Metadata)
BOX = "\u25a1"  # stands for a character the fonts lack, in the counter-cases annex only
BOX_NOTE = (
    f"{BOX} stands for a character this PDF's fonts lack; the Word, HTML and Markdown exports "
    "show it."
)
_LOCK = threading.Lock()
_SHOWN = 10  # missing characters named in the error


@cache
def _covered() -> frozenset[int]:
    """Every code point some vendored font has a glyph for."""
    points: set[int] = set()
    for name in FONT_FILES:
        with TTFont(FONTS_DIR / name, lazy=True) as font:
            points.update(font.getBestCmap())
    return frozenset(points)


def missing_glyphs(text: str) -> list[str]:
    """The characters of `text` no vendored font can draw, in order of first appearance; white
    space and control characters draw nothing and are never missing."""
    covered = _covered()
    out: dict[str, None] = {}
    for ch in text:
        if ord(ch) in covered or ch.isspace() or unicodedata.category(ch) == "Cc":
            continue
        out.setdefault(ch)
    return list(out)


def _describe(chars: list[str]) -> str:
    shown = ", ".join(f"U+{ord(c):04X} {c!r}" for c in chars[:_SHOWN])
    more = f" and {len(chars) - _SHOWN} more" if len(chars) > _SHOWN else ""
    return shown + more


def _annex_items(items: tuple[Item, ...]) -> tuple[Item, ...]:
    """The counter-cases annex as the fonts can draw it (CRL-280): an advisory annex, which may
    quote passages the report does not, never costs the report its PDF."""
    shown = "".join(i.lead + i.text for i in items).translate(_PDF_ONLY)
    missing = missing_glyphs(shown)
    if not missing:
        return items
    boxed = str.maketrans(dict.fromkeys(missing, BOX))
    drawn = [replace(i, lead=i.lead.translate(boxed), text=i.text.translate(boxed)) for i in items]
    return (*drawn, Item(BOX_NOTE))


def _weasy():  # noqa: ANN202 - the module, imported here so a host without Pango keeps the rest
    try:
        with warnings.catch_warnings():
            # WeasyPrint warns at import when HarfBuzz's subsetter is missing; refused below.
            warnings.simplefilter("ignore", DeprecationWarning)
            weasy = importlib.import_module("corelata.render._weasy")
    except (ImportError, OSError) as e:
        raise RenderError(
            f"the PDF export needs WeasyPrint and the Pango libraries, which cannot be loaded: {e}"
        ) from e
    if not weasy.HAS_HARFBUZZ_SUBSET:
        raise RenderError(
            "the PDF export needs HarfBuzz's font subsetter (libharfbuzz-subset0): without it the "
            "same report would not render to the same bytes"
        )
    return weasy


def render_pdf(
    report: Report,
    pack: ResolvedPack,
    sources: list[Source],
    *,
    with_claim_ids: bool = False,
    open_findings: list[Finding] | None = None,
    production: list[str] | None = None,
    challenge: Challenge | None = None,
) -> bytes:
    fmt = pack.format
    page = render_html(
        report,
        pack,
        sources,
        with_claim_ids=with_claim_ids,
        open_findings=open_findings,
        production=production,
        challenge=challenge,
        lang=fmt.language,
        for_pdf=True,
        annex_items=_annex_items,
    ).translate(_PDF_ONLY)
    missing = missing_glyphs(lxml_html.document_fromstring(page).body.text_content())
    if missing:
        raise RenderError(
            "the PDF's fonts (Latin, Greek, Cyrillic and common symbols) have no glyph for "
            f"{_describe(missing)}; export the DOCX or HTML instead"
        )
    with _LOCK:
        wp = _weasy()
        fetcher = wp.Fetcher(frozenset((FONTS_DIR / n).resolve() for n in FONT_FILES))
        fonts = wp.FontConfiguration()
        try:
            css = wp.CSS(
                string=PRINT_CSS_PATH.read_text(encoding="utf-8"),
                base_url=PRINT_CSS_PATH.as_uri(),
                url_fetcher=fetcher,
                font_config=fonts,
            )
            doc = wp.HTML(string=page, url_fetcher=fetcher).render(
                stylesheets=[css], font_config=fonts, pdf_variant=PDF_VARIANT
            )
            doc.metadata = wp.Metadata(
                title=printable(report.title).translate(_PDF_ONLY),
                lang=fmt.language,
                authors=[fmt.author] if fmt.author else None,
                description=fmt.subject or None,
            )
            with warnings.catch_warnings():
                # WeasyPrint 70 opens its sRGB profile for the output intent and never closes
                # it; the file is read whole and dropped at once, so nothing leaks but a warning.
                warnings.simplefilter("ignore", ResourceWarning)
                data = doc.write_pdf(pdf_variant=PDF_VARIANT, finisher=wp.mark_pagination_artifacts)
        except wp.FatalURLFetchingError as e:
            raise RenderError(str(e.__cause__ or e)) from e
    assert isinstance(data, bytes)
    return data
