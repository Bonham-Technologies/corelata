"""CRL-210: reading inline styles as CSS does must not show text CRL-184 hid. The functions below
are CRL-184's `_is_hidden` and `_zero_font` from `corelata/ingest/html.py` as they stood on main
before CRL-210, copied verbatim (apart from their names) and frozen here: every style in the
corpus that they hide must still be hidden."""

import itertools
import random
import re
from html import escape
from typing import Any

import lxml.html
import pytest

from corelata.ingest.css import read_style
from corelata.ingest.html import _MEDIUM_PX, _font_px, _is_hidden

# --- CRL-184, frozen ---------------------------------------------------------------------------
_NUMBER = r"(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?"  # an unsigned CSS number, `1e3` included
# A zero length or number, any unit, `0e0` included (CRL-184)
_ZERO = r"[+-]?(?:0+(?:\.0*)?|\.0+)(?:e[+-]?\d+)?(?:%|[a-z]+)?"


def _declaration(property_value: str) -> re.Pattern[str]:
    """One whole declaration in an inline style, `!important` or not. No two neighbouring
    quantifiers can match the same characters, so a hostile style is matched in linear time."""
    return re.compile(
        rf"(?:^|;)\s*(?:{property_value})\s*(?:!\s*important\s*)?(?=;|$)", re.IGNORECASE
    )


# A declaration that hides its element and everything in it: `display:none`, `visibility:hidden`
# (CRL-137), and HTML mail's zero opacity (a negative one is clamped to zero) and Outlook's
# `mso-hide:all` (CRL-184).
_HIDDEN_STYLE = _declaration(
    r"display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)"
    rf"|opacity\s*:\s*(?:{_ZERO}|-{_NUMBER}%?)|mso-hide\s*:\s*all"
)
# A zero height hides its element only with its overflow hidden too (CRL-184).
_ZERO_HEIGHT = _declaration(rf"(?:max-)?height\s*:\s*{_ZERO}")
_OVERFLOW_HIDDEN = _declaration(r"overflow\s*:\s*hidden")
# A zero font size hides the element's text, but not a descendant's that sets a size of its own
# in an absolute unit or keyword, as HTML mail layouts do to close the gaps between columns; a
# size relative to the parent's (`em`, `%`, `smaller`) stays zero (CRL-184).
_ZERO_FONT = _declaration(rf"font-size\s*:\s*{_ZERO}")
_FONT_SIZE = _declaration(
    rf"font-size\s*:\s*(?:\+?{_NUMBER}(?:px|pt|pc|in|cm|mm|q|rem|vw|vh|vmin|vmax)"
    r"|(?:x{1,3}-)?(?:small|large)|medium|initial)"
)
# The `font` shorthand sets a size again too: style, variant, weight and stretch words, then
# the size, an optional `/line-height`, and a family, which the shorthand needs to apply.
_FONT_SHORTHAND = _declaration(
    r"font\s*:\s*(?:[a-z-]+\s+|[1-9]\d{0,3}\s+)*"
    rf"(?:\+?{_NUMBER}(?:px|pt|pc|in|cm|mm|q|rem|vw|vh|vmin|vmax)|(?:x{{1,3}}-)?(?:small|large)"
    r"|medium)(?![\w%-])(?:\s*/\s*[^\s;/]+)?\s+[^;]+"
)
# A `font` or `font-size` declaration of any value: it outranks a `<font size>` attribute.
_ANY_FONT_SIZE = _declaration(r"font(?:-size)?\s*:[^;]*")
_FONT_SIZE_ATTRIBUTE = re.compile(r"\s*[+-]?\d")  # `<font size>`: 1 to 7, or +n or -n from 3
_STYLE_TOKEN = re.compile(
    r"""/\*.*?(?:\*/|\Z)|"(?:[^"\\\n]|\\.)*"?|'(?:[^'\\\n]|\\.)*'?"""
    r"""|(?<![\w-])url\((?!\s*["'])[^)]*\)?""",
    re.IGNORECASE | re.DOTALL,
)


def _tag(el: Any) -> str | None:
    if not isinstance(el.tag, str):
        return None  # a comment or processing instruction
    return el.tag.rsplit("}", 1)[-1].lower()


def _old_is_hidden(el: Any) -> bool:
    """The element hides its content from the page's reader (CRL-137)."""
    if el.get("hidden") is not None:
        return True
    if (el.get("aria-hidden") or "").strip().casefold() == "true":
        return True
    styles = _styles(el)
    if _found(_HIDDEN_STYLE, styles):
        return True
    return _found(_ZERO_HEIGHT, styles) and _found(_OVERFLOW_HIDDEN, styles)


def _blank(token: re.Match[str]) -> str:
    text = token.group()
    if text.startswith("/*"):
        return ""
    if text[0] in "\"'":
        return text[0] * 2
    return "url()"


def _styles(el: Any) -> tuple[str, str]:
    """The element's inline style as written and as CSS reads its declarations: without
    `/* comments */`, and with strings and `url(...)` emptied (CRL-184). A hiding style found in
    either hides, so a stray `/*` or quote can neither hide a declaration nor make one up."""
    style = el.get("style") or ""
    return style, _STYLE_TOKEN.sub(_blank, style)


def _found(pattern: re.Pattern[str], styles: tuple[str, str]) -> bool:
    return any(pattern.search(style) for style in styles)


def _old_zero_font(el: Any, inherited: bool) -> bool:
    """The element's own text is set in a zero font size (CRL-184): `font-size:0` makes it so; a
    size in an absolute unit or keyword, in `font-size` or the `font` shorthand, or a `<font
    size>` attribute undoes it; any other size keeps the parent's. Only the style as CSS reads it
    can undo it, so a size quoted in a string does not."""
    styles = _styles(el)
    if _found(_ZERO_FONT, styles):
        return True
    read = styles[1]
    if _FONT_SIZE.search(read) or _FONT_SHORTHAND.search(read):
        return False
    if _ANY_FONT_SIZE.search(read):
        return inherited
    if _tag(el) == "font" and _FONT_SIZE_ATTRIBUTE.match(el.get("size") or ""):
        return False
    return inherited


# --- the corpus --------------------------------------------------------------------------------

_DECLARATIONS = [
    "font-size:0",
    "font-size:0px",
    "FONT-SIZE : 0 !important",
    "font-size:0.0em",
    "font-size:-0",
    "font-size:13px",
    "font-size:+13px",
    "font-size:1em",
    "font-size:150%",
    "font-size:medium",
    "font-size:xx-small",
    "font-size:xxx-small",
    "font-size:initial",
    "font-size:inherit",
    "font-size:larger",
    "font-size:1rem",
    "font-size:2vw",
    "font-size:13",
    "font-size:13p\\78",
    "font-size:calc(13px)",
    "font-size:calc(0px)",
    "font-size:var(--s)",
    "font-size:13px !important",
    "font-size:1em !important",
    "font:13px a",
    "font:bold 12pt/1.4 serif",
    "font:italic small-caps 700 condensed 1rem/2 'A B'",
    "font:0/0 a",
    "font:0 a",
    "font:1.5em a",
    "font:13px",
    "font:x 13px a",
    "font:13px 0 a",
    "font:caption",
    "font:inherit",
    "font:oblique 10deg 13px a",
    "font:450.5 13px a",
    "font:9999 13px a",
    "font:13px/ a",
    "display:none",
    "display: none !important",
    "displa\\79:none",
    "display:block",
    "visibility:hidden",
    "visibility:collapse",
    "visibility:visible",
    "opacity:0",
    "opacity:0.0",
    "opacity:-1",
    "opacity:0%",
    "opacity:.5",
    "opacity:1e-1",
    "opacity:calc(0)",
    "mso-hide:all",
    "mso-hide:none",
    "height:0",
    "max-height:0px",
    "height:0.5em",
    "height:1em",
    "max-height:10px",
    "line-height:0",
    "min-height:0",
    "overflow:hidden",
    "overflow:visible",
    "overflow:clip",
    "overflow-y:hidden",
    "overflow:hidden visible",
    "width:0",
    "max-width:0",
    "width:1px",
    "overflow-x:clip",
    "font-size-adjust:0",
    "font-size-adjust:none",
    "content-visibility:hidden",
    "content-visibility:auto",
    "transform:scale(0)",
    "transform:scale(0.5)",
    "scale:1 0",
    "clip-path:inset(50%)",
    "clip-path:inset(0)",
    "clip-path:circle(0)",
    "x:(;font-size:13px;)",
    'font-family:";font-size:13px;"',
    "font-family:'/*'",
    "background:url(/*)",
    "/* font-size:0 */",
    "font-size:/**/0",
    "font-size:0 /* open",
    "x{}",
    "}",
    "@x;",
    "--d:none",
    "color:red",
    "",
]
_SEPARATORS = [";", "; ", " ;", ";;"]


def _corpus() -> list[str]:
    styles = set(_DECLARATIONS)
    for first, second in itertools.product(_DECLARATIONS, repeat=2):
        styles.add(f"{first};{second}")
    rng = random.Random(210)
    for _ in range(3000):
        picked = rng.sample(_DECLARATIONS, rng.randint(2, 4))
        styles.add(rng.choice(_SEPARATORS).join(picked))
    return sorted(styles)


def _element(tag: str, style: str) -> Any:
    size = " size='3'" if tag == "font" else ""
    return lxml.html.fragment_fromstring(
        f'<{tag}{size} style="{escape(style, quote=True)}">x</{tag}>'
    )


@pytest.mark.parametrize("tag", ["span", "font"])
def test_nothing_crl_184_hid_becomes_visible(tag):
    """CRL-210 AC5: each style, alone and under a zero-size parent, hides at least what CRL-184's
    reading hid."""
    loosened = []
    for style in _corpus():
        el = _element(tag, style)
        read = read_style(el.get("style") or "")
        if _old_is_hidden(el) and not _is_hidden(el, read, _MEDIUM_PX, _MEDIUM_PX):
            loosened.append(("hidden", style))
        for inherited, parent_px in ((False, _MEDIUM_PX), (True, 0.0)):
            if _old_zero_font(el, inherited) and _font_px(el, read, parent_px, _MEDIUM_PX) > 0:
                loosened.append((f"zero font, inherited={inherited}", style))
    assert loosened == []


def test_the_corpus_covers_both_readings():
    """The corpus is not vacuous: CRL-184 hides some of it, and the CSS reading hides more."""
    corpus = _corpus()
    old = {s for s in corpus if _old_zero_font(_element("span", s), True)}
    new = {s for s in corpus if _font_px(_element("span", s), read_style(s), 0.0, _MEDIUM_PX) <= 0}
    assert len(corpus) > 5000
    assert 0 < len(old) < len(new) < len(corpus)
    assert "font-size:13px;font-size:1em" in new - old


# --- the same floor in PPTX (CRL-286) ----------------------------------------------------------


@pytest.mark.parametrize(("hundredths", "hidden"), [(0, True), (1, False), (100, False)])
def test_a_pptx_run_is_hidden_by_size_exactly_where_html_text_is(tmp_path, hundredths, hidden):
    """A size in PPTX is in hundredths of a point: zero hides a run, as `font-size:0` hides HTML
    text, and a tiny but non-zero size is visible in both."""
    from pptx import Presentation
    from pptx.util import Inches

    from corelata.ingest.registry import ingest_file

    pt = hundredths / 100
    page = tmp_path / "page.html"
    page.write_text(f'<p>Shown. <span style="font-size:{pt}pt">Probe.</span></p>')
    deck = tmp_path / "deck.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    paragraph = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
    paragraph = paragraph.text_frame.paragraphs[0]
    paragraph.add_run().text = "Shown. "
    probe = paragraph.add_run()
    probe.text = "Probe."
    probe._r.get_or_add_rPr().set("sz", str(hundredths))
    prs.save(deck)
    for path in (page, deck):
        blocks = ingest_file(path).blocks
        probe_hidden = [b.provenance.hidden for b in blocks if "Probe." in b.text]
        assert probe_hidden == [hidden], path.name
