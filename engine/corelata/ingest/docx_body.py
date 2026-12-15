"""The paragraphs, tables and runs of a DOCX body that ingest reads, in document order (CRL-251).
`docx.DocxIngestor` reads them and `notices` counts the body text outside them, so the two always
agree on what was read.

Word shows a reader the text inside these wrappers, so ingest reads through them: block-level
content controls (`w:sdt`, such as a cover page's title) and custom XML around paragraphs and
tables; and, inside a paragraph, hyperlinks, tracked insertions (`w:ins`), moved-here text
(`w:moveTo`), run-level content controls, simple fields (`w:fldSimple`: their runs are the result
Word displays, the field code is an attribute), smart tags, custom XML and bidirectional
wrappers (`w:dir`, `w:bdo`). Deletions (`w:del`) and moved-away text (`w:moveFrom`) are not
shown and stay unread, as does a table of contents in a content control (its text repeats the
headings). A complex field's code (`w:instrText`) is not run text, and its displayed result is in
ordinary runs. Wrappers nested more than `MAX_DEPTH` deep are not read through: what they hold
is reported as not read."""

from collections.abc import Iterator
from typing import Any

from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from lxml import etree

MAX_DEPTH = 32  # wrappers read through around one paragraph, or around one block

_P = qn("w:p")
_TBL = qn("w:tbl")
_R = qn("w:r")
_SDT = qn("w:sdt")
_BLOCK_WRAPPERS = frozenset(qn(t) for t in ("w:sdt", "w:sdtContent", "w:customXml"))
_RUN_WRAPPERS = frozenset(
    qn(t)
    for t in (
        "w:hyperlink",
        "w:ins",
        "w:moveTo",
        "w:sdt",
        "w:sdtContent",
        "w:fldSimple",
        "w:smartTag",
        "w:customXml",
        "w:dir",
        "w:bdo",
    )
)
TOC = etree.XPath(
    "w:sdtPr/w:docPartObj/w:docPartGallery[@w:val='Table of Contents']",
    namespaces={"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"},
)


def _is_toc(element: Any) -> bool:
    return element.tag == _SDT and bool(TOC(element))


def _blocks(container: Any, depth: int = 0) -> Iterator[Any]:
    """The `w:p` and `w:tbl` elements of a body or cell, through block-level wrappers."""
    for child in container:
        if child.tag in (_P, _TBL):
            yield child
        elif child.tag in _BLOCK_WRAPPERS and depth < MAX_DEPTH and not _is_toc(child):
            yield from _blocks(child, depth + 1)


def body_content(document: Any) -> Iterator[Paragraph | Table]:
    """Each paragraph and table of the document's body, in document order, as
    `Document.iter_inner_content` gives them but also inside block-level wrappers."""
    body = document._body
    for element in _blocks(document.element.body):
        yield Paragraph(element, body) if element.tag == _P else Table(element, body)


def cell_paragraphs(cell: _Cell) -> list[Paragraph]:
    """A table cell's paragraphs, also inside block-level wrappers; a nested table's are not
    read."""
    return [Paragraph(e, cell) for e in _blocks(cell._tc) if e.tag == _P]


def _collect(parent: Any, depth: int, out: list[Any]) -> None:
    for child in parent:
        if child.tag == _R:
            out.append(child)
        elif child.tag in _RUN_WRAPPERS and depth < MAX_DEPTH:
            _collect(child, depth + 1, out)


def paragraph_runs(paragraph: Paragraph) -> list[Any]:
    """The paragraph's `w:r` elements that ingest reads, in document order."""
    out: list[Any] = []
    _collect(paragraph._p, 0, out)
    return out
