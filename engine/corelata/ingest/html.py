"""HTML ingestion (spec §4.1), also used for the XHTML chapters of EPUB files. Block-level
elements become blocks in document order: headings, paragraphs, list items, table cells,
footnotes and breaks. Inline markup is flattened to its text; the head, scripts, styles,
comments and note-reference markers are skipped. Text the page hides from its reader (the
`hidden` attribute, `aria-hidden="true"`, an inline `display:none` or `visibility:hidden`,
and the inline styles HTML mail hides a preheader with: `font-size:0`, `opacity:0`,
`mso-hide:all`, or `height:0` or `max-height:0` with `overflow:hidden`, CRL-184) becomes blocks
of its own marked hidden (CRL-137): the trace keeps them and no model reads them. Under a
`font-size:0`, text whose own element sets a size again in an absolute unit (`13px`) or keyword
(`medium`), in `font-size`, the `font` shorthand or a `<font size>` attribute, is visible, as in
HTML mail layouts that close the gaps between columns that way.
A style is read as CSS reads it (`corelata.ingest.css`, CRL-210): escapes decoded, the last
`font` or `font-size` declaration deciding the size, `calc()` worked out, and any overflow that
clips counted; a value it cannot work out reads as hiding. So do (CRL-248) a zero
`font-size-adjust`, `content-visibility:hidden`, a `transform`, `scale` or `rotate` that
flattens the element or turns it edge-on (`scale(0)`, a singular `matrix()`, `rotateX(90deg)`),
a `clip-path` that leaves no area of the box (`inset(50%)`, `circle(at 0 0)`, a polygon on one
line; `url()` and `path()`, which are not worked out), and a zero width with an overflow that
clips, on a table cell too, whose used width depends on the table (so the truncated-cell idiom
`max-width:0;overflow:hidden` reads as hidden). CRL-184's reading is kept as a floor: text is
shown only where both readings show it.
Stylesheets and classes are not evaluated, so text hidden only by a stylesheet stays visible.
Units are counted as they are built, and the page is refused as soon as it passes the reader's
`max_units` (CRL-273)."""

import re
from pathlib import Path
from typing import Any

import lxml.html
from lxml import etree

from corelata.ingest import css
from corelata.ingest.base import (
    HIDDEN_FONT_SIZE,
    MAX_UNITS,
    UnitCount,
    file_sha256,
    is_scene_break,
    make_blocks,
    source_meta,
    strip_nul,
)
from corelata.schema import BlockKind, SourceDocument

Item = tuple[BlockKind, str, str | None]

_SKIP = frozenset(
    {
        "head",
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "math",
        "iframe",
        "object",
        "select",
        "textarea",
        "button",
    }
)
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_KIND_OF_TAG = {
    **{h: BlockKind.HEADING for h in _HEADINGS},
    "li": BlockKind.LIST_ITEM,
    "td": BlockKind.TABLE_CELL,
    "th": BlockKind.TABLE_CELL,
}
_BLOCK_TAGS = _HEADINGS | {
    "html",
    "body",
    "p",
    "div",
    "section",
    "article",
    "aside",
    "header",
    "footer",
    "main",
    "nav",
    "blockquote",
    "pre",
    "ul",
    "ol",
    "dl",
    "dt",
    "dd",
    "li",
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "td",
    "th",
    "caption",
    "figure",
    "figcaption",
    "address",
    "details",
    "summary",
    "hgroup",
    "center",
    "form",
    "fieldset",
    "legend",
}
_FOOTNOTE_TYPES = frozenset({"footnote", "endnote", "rearnote", "note"})
_FOOTNOTE_ROLES = frozenset({"doc-footnote", "doc-endnote"})
_NOTEREF_TYPES = frozenset({"noteref"})
_LINE_BREAK = "\ue000"  # private-use char standing for <br> until whitespace is normalized
_WHITESPACE = re.compile(r"\s+")
_XML_DECLARATION = re.compile(r"^\s*<\?xml[^>]*\?>")
_MEDIUM_PX = 16.0  # the initial font size, and the root's when the page sets none
# CRL-184's reading of an inline style, kept as a floor under the CSS reading (CRL-210): text it
# hides stays hidden.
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
# What CSS reads in a style apart from its declarations: a comment (an unclosed one runs to the
# end), a quoted string, whose `/*` starts no comment, or an unquoted `url(...)`, likewise.
# Alternatives that start on different characters and runs that end on one, so linear time.
_STYLE_TOKEN = re.compile(
    r"""/\*.*?(?:\*/|\Z)|"(?:[^"\\\n]|\\.)*"?|'(?:[^'\\\n]|\\.)*'?"""
    r"""|(?<![\w-])url\((?!\s*["'])[^)]*\)?""",
    re.IGNORECASE | re.DOTALL,
)
_HIDING_STYLES = (  # timed in test_injection.py
    _HIDDEN_STYLE,
    _ZERO_HEIGHT,
    _OVERFLOW_HIDDEN,
    _ZERO_FONT,
    _FONT_SIZE,
    _FONT_SHORTHAND,
    _ANY_FONT_SIZE,
    _STYLE_TOKEN,
)


def _tag(el: Any) -> str | None:
    if not isinstance(el.tag, str):
        return None  # a comment or processing instruction
    return el.tag.rsplit("}", 1)[-1].lower()


def _epub_types(el: Any) -> set[str]:
    return set((el.get("epub:type") or "").split())


def _is_footnote(el: Any) -> bool:
    return bool(_epub_types(el) & _FOOTNOTE_TYPES) or el.get("role") in _FOOTNOTE_ROLES


def _is_noteref(el: Any) -> bool:
    return bool(_epub_types(el) & _NOTEREF_TYPES) or el.get("role") == "doc-noteref"


def _is_hidden(el: Any, style: css.Style, font_px: float, root_px: float) -> bool:
    """The element hides its content from the page's reader (CRL-137): by an attribute, by its
    style as CRL-184 read it, or by its style as CSS reads it (CRL-210, `style`, read once by
    the caller), where a zero height in `em` is the element's own font size, `font_px`."""
    if el.get("hidden") is not None:
        return True
    if (el.get("aria-hidden") or "").strip().casefold() == "true":
        return True
    styles = _styles(el)
    if _found(_HIDDEN_STYLE, styles):
        return True
    if _found(_ZERO_HEIGHT, styles) and _found(_OVERFLOW_HIDDEN, styles):
        return True
    return css.hides(style, font_px, root_px)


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


def _zero_font_crl184(el: Any, inherited: bool) -> bool:
    """CRL-184's reading, the floor under `_font_px`: `font-size:0` makes it so; a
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


def _font_px(el: Any, style: css.Style, parent_px: float, root_px: float) -> float:
    """The element's font size in px as CSS computes it from its inline style (CRL-210), or
    zero when its text is hidden by size. The last `font` or `font-size` declaration CSS keeps
    decides (the last `!important` one first), so a relative size under a zero one stays zero;
    with none, a `<font size>` attribute sets a size and otherwise the parent's carries on.
    Fail-closed choices: a declaration whose size is zero whatever its parent's (`font-size:0`,
    `calc(0px)`, `var()`) hides even when a later one sets a size, as in CRL-184; a style CSS
    parsers disagree on (a stray `}`, a nested rule) never shows zero-size text; and text
    CRL-184's reading hides stays hidden."""
    if _zero_font_crl184(el, parent_px <= 0):
        return 0.0
    nominal = parent_px if parent_px > 0 else _MEDIUM_PX
    if any(px <= 0 for px, _ in css.font_sizes(style, nominal, root_px)):
        return 0.0
    px = css.cascade(css.font_sizes(style, parent_px, root_px))
    if px is None:
        if _tag(el) == "font" and _FONT_SIZE_ATTRIBUTE.match(el.get("size") or ""):
            return _MEDIUM_PX
        return parent_px
    return 0.0 if style.ambiguous and parent_px <= 0 else px


def _clean(text: str) -> str:
    return strip_nul(text).replace(_LINE_BREAK, "")


def _normalize(text: str) -> str:
    lines = (_WHITESPACE.sub(" ", line).strip() for line in text.split(_LINE_BREAK))
    return "\n".join(line for line in lines if line)


class _Collector:
    def __init__(
        self,
        locator: str | None,
        kind: BlockKind = BlockKind.PARAGRAPH,
        *,
        hiding: bool = False,
        units: UnitCount | None = None,
    ) -> None:
        self.locator = locator
        self.units = units  # counts each item as it is made, a hidden one too (CRL-273)
        self.items: list[Item] = []
        self.hidden: set[int] = set()  # indexes of the items the page hides (CRL-137)
        self._buffer: list[str] = []
        self._kinds: list[BlockKind] = [kind]
        self._hiding = hiding  # collecting a hidden element's text
        self._pending: list[Item] = []  # hidden inline text, placed after its block
        self._px = _MEDIUM_PX  # the font size of the text being read; zero hides it (CRL-184)
        self._root_px = _MEDIUM_PX  # the root element's, which `rem` is measured in (CRL-210)
        self._zero_buffer: list[str] = []  # a run of such text, kept as one hidden item

    def _append(self, text: str) -> None:
        if self._px <= HIDDEN_FONT_SIZE and not self._hiding:
            self._zero_buffer.append(text)
        else:
            self._close_zero()
            self._buffer.append(text)

    def _close_zero(self) -> None:
        """A run of zero-size text as a hidden item placed after its block, like hidden inline
        text; a line break or space it held still parts the visible text around it."""
        raw = "".join(self._zero_buffer)
        self._zero_buffer.clear()
        text = _normalize(raw)
        if text:
            self._count(self._kinds[-1])
            self._pending.append((self._kinds[-1], text, self.locator))
        if _LINE_BREAK in raw:
            self._buffer.append(_LINE_BREAK)
        elif _WHITESPACE.search(raw):
            self._buffer.append(" ")

    def flush(self) -> None:
        self._close_zero()
        text = _normalize("".join(self._buffer))
        self._buffer.clear()
        if text:
            kind = self._kinds[-1]
            if kind is BlockKind.PARAGRAPH and is_scene_break(text):
                kind = BlockKind.BREAK
            self._count(kind)
            self.items.append((kind, text, self.locator))
        self._add_hidden(self._pending)
        self._pending = []

    def _count(self, kind: BlockKind) -> None:
        if self.units is not None:
            self.units.add(kind)

    def _add_hidden(self, items: list[Item]) -> None:
        """Place hidden items, already counted where they were made."""
        for item in items:
            self.hidden.add(len(self.items))
            self.items.append(item)

    def _hide(self, el: Any, tag: str) -> None:
        """A hidden element's text as blocks of their own, kept out of the visible text around
        it: after the current block for an inline element, in place for a block."""
        items = self._hidden_items(el)
        if _is_footnote(el) or tag in _BLOCK_TAGS:
            self.flush()
            self._add_hidden(items)
        else:
            self._close_zero()
            self._pending.extend(items)

    def _hidden_items(self, el: Any) -> list[Item]:
        inner = _Collector(self.locator, self._kinds[-1], hiding=True, units=self.units)
        inner.walk(el)
        inner.flush()
        return inner.items

    def _pre_text(self, el: Any, px: float) -> str:
        """A `<pre>` element's text, as `text_content()` reads it but without the text of a
        hidden element inside it, which is held for after the block (CRL-137). `px` is the
        element's font size; under a zero-size `<pre>` its children are measured against
        `medium`, since all of its text is hidden anyway."""
        parts = [el.text or ""]
        for child in el:
            if isinstance(child.tag, str):
                style = css.read_style(child.get("style") or "")
                child_px = _font_px(child, style, px if px > 0 else _MEDIUM_PX, self._root_px)
                tiny = child_px <= HIDDEN_FONT_SIZE
                if not self._hiding and (_is_hidden(child, style, child_px, self._root_px) or tiny):
                    self._pending.extend(self._hidden_items(child))
                else:
                    parts.append(self._pre_text(child, child_px))
            parts.append(child.tail or "")
        return "".join(parts)

    def walk(self, el: Any) -> None:
        tag = _tag(el)
        if tag is None or tag in _SKIP or _is_noteref(el):
            return  # the caller keeps the element's tail text
        style = css.read_style(el.get("style") or "")
        px = _font_px(el, style, self._px, self._root_px)
        if el.getparent() is None:
            self._root_px = px
        if not self._hiding and _is_hidden(el, style, px, self._root_px):
            self._hide(el, tag)
            return
        if tag == "br":
            self._append(_LINE_BREAK)
            return
        if tag == "hr":
            self.flush()
            self.items.append((BlockKind.BREAK, "* * *", self.locator))
            return
        footnote = _is_footnote(el)
        block = footnote or tag in _BLOCK_TAGS
        if block:
            self.flush()
            outer = self._kinds[-1]
            if outer is not BlockKind.PARAGRAPH:
                kind = outer  # blocks nested in a heading, item, cell or note keep its kind
            else:
                kind = BlockKind.FOOTNOTE if footnote else _KIND_OF_TAG.get(tag, outer)
            self._kinds.append(kind)
        outer_px = self._px
        self._px = px
        if tag == "pre":
            self._append(_clean(self._pre_text(el, px)).replace("\n", _LINE_BREAK))
        else:
            if el.text:
                self._append(_clean(el.text))
            for child in el:
                self.walk(child)
                if child.tail:
                    self._append(_clean(child.tail))
        if block:
            self.flush()
            self._kinds.pop()
        self._px = outer_px


def parse_html(data: bytes) -> Any | None:
    """The document's root element, or None for an empty document. UTF-8 is assumed; bytes
    that are not valid UTF-8 go to lxml, which honours the document's declared charset."""
    source: str | bytes
    try:
        source = _XML_DECLARATION.sub("", data.decode("utf-8-sig"), count=1)
    except UnicodeDecodeError:
        source = data
    if not source.strip():
        return None
    try:
        return lxml.html.document_fromstring(source)
    except etree.ParserError:  # "Document is empty": only comments or whitespace
        return None


# `<meta>` names and properties that say when a page was issued and who issued it (CRL-96), in
# order of preference: the page's own date and author before its site's name.
_DATE_META = (
    "article:published_time",
    "date",
    "dc.date",
    "dc.date.issued",
    "dcterms.issued",
    "dcterms.date",
    "citation_publication_date",
    "article:modified_time",
)
_ORIGIN_META = (
    "author",
    "dc.creator",
    "dcterms.creator",
    "citation_author",
    "article:author",
    "dc.publisher",
    "dcterms.publisher",
    "publisher",
    "og:site_name",
)


def html_meta(root: Any) -> dict[str, str]:
    """The page's date and origin from its `<meta>` elements, as ingest hints (CRL-96)."""
    found: dict[str, str] = {}
    for el in root.iter("meta"):
        key = (el.get("name") or el.get("property") or "").strip().casefold()
        content = (el.get("content") or "").strip()
        if key and content:
            found.setdefault(key, content)
    date = next((found[k] for k in _DATE_META if k in found), None)
    origin = next((found[k] for k in _ORIGIN_META if k in found), None)
    return source_meta(date, origin)


def _collect(root: Any, locator: str | None, units: UnitCount | None = None) -> _Collector:
    collector = _Collector(locator, units=units)
    collector.walk(root)
    collector.flush()
    return collector


def collect_blocks(root: Any, locator: str | None) -> list[Item]:
    return _collect(root, locator).items


def html_document(
    data: bytes, source_path: str, sha256: str, *, units: UnitCount | None = None
) -> SourceDocument:
    """An HTML document's blocks, hidden text marked (CRL-137), and its `<meta>` hints. `units`
    counts the blocks as they are built and refuses the document past its cap (CRL-273)."""
    root = parse_html(data)
    if root is None:
        return SourceDocument(source_path=source_path, format="html", sha256=sha256, blocks=[])
    found = _collect(root, None, units)
    return SourceDocument(
        source_path=source_path,
        format="html",
        sha256=sha256,
        blocks=make_blocks(source_path, found.items, found.hidden),
        meta=html_meta(root),
    )


class HtmlIngestor:
    format = "html"
    extensions = (".html", ".htm", ".xhtml")

    def __init__(self, max_units: int = MAX_UNITS) -> None:
        self.max_units = max_units  # read no further (CRL-273)

    def ingest(self, path: Path) -> SourceDocument:
        units = UnitCount(path.name, self.max_units)
        return html_document(path.read_bytes(), str(path), file_sha256(path), units=units)
