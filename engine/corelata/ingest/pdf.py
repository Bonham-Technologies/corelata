"""PDF ingestion (spec §4.1). Each text box pdfminer finds becomes a paragraph with its page
number, and each row of a table a unit of its own, in the table's place, whose text is in no
paragraph (`corelata.ingest.pdf_tables`, CRL-279). A page that shows an image but has no text is a
scanned page: with `ingest.ocr: auto` Tesseract reads it (`corelata.ingest.ocr`, CRL-95) and each
paragraph it finds becomes a block marked as OCR text with its mean confidence; with OCR off,
ingest stops with needs_ocr. A page number is dropped, told from any other bare number by its
place and by the pages around it (`_is_page_number`, CRL-308); blank pages are skipped."""

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

from pdfminer.layout import LTFigure, LTImage, LTTextContainer
from pdfminer.pdfdocument import PDFPasswordIncorrect

from corelata.ingest.base import (
    MAX_UNITS,
    IngestError,
    UnitCount,
    clean_text_box,
    error_reason,
    file_sha256,
)
from corelata.ingest.injection import instruction_match
from corelata.ingest.ocr import OcrError, OcrSettings, OcrUnavailableError, ocr_pages
from corelata.ingest.pdf_layout import extract_pages
from corelata.ingest.pdf_tables import PageTable, TableSearch, glyphs
from corelata.schema import Block, BlockKind, Provenance, SourceDocument

_BARE_NUMBER = re.compile(r"^\d{1,4}$")
# A page number's middle is in the top or bottom eighth of its page: 35 mm on A4, which takes in
# LaTeX's deep footers, about a ninth of the way up.
_MARGIN = 1 / 8
# How many pages before and after are asked for their numbers: two, since a page may show none
# (a chapter's first page, a full-page picture, every other page of some layouts).
_AROUND = 2
_YEARS = range(1900, 2100)


class NeedsOCRError(IngestError):
    def __init__(self, filename: str, pages: list[int]) -> None:
        self.pages = pages
        super().__init__(
            f"{filename} needs OCR (needs_ocr): page(s) {', '.join(map(str, pages))} have no "
            "text layer; scanned pages are not supported yet, use a PDF with a text layer"
        )


class OcrMissingError(NeedsOCRError):
    """ingest.ocr is auto, but this server has no Tesseract to read the scanned pages."""

    def __init__(self, filename: str, pages: list[int]) -> None:
        self.pages = pages
        IngestError.__init__(
            self,
            f"{filename} needs OCR (needs_ocr): page(s) {', '.join(map(str, pages))} have no "
            "text layer, and the text recognition program (tesseract) is not installed on the "
            "server; ask your administrator to run corelata doctor",
        )


class _Item(NamedTuple):
    """A page's paragraph or table row, in reading order."""

    text: str
    confidence: float | None = None  # OCR's; None for the text layer's own text
    row: str | None = None  # a table row's place on its page
    # a text box's top and bottom, as shares of the height of the page as shown, from the top
    span: tuple[float, float] | None = None
    in_margin: bool = False  # the one bare number in the top or bottom margin of its page
    alone: bool = False  # and nothing else is beside it


def _walk(elements: Any) -> Iterator[Any]:
    for element in elements:
        yield element
        if isinstance(element, LTFigure):
            yield from _walk(element)


def _with_margin_numbers(items: list[_Item]) -> list[_Item]:
    """The page's items, a bare number marked when it is the only one in the top or in the bottom
    margin. A page has one number there; several are a table's or a chart's."""
    margins: dict[bool, list[int]] = {True: [], False: []}
    for i, item in enumerate(items):
        if item.span and _BARE_NUMBER.match(item.text):
            middle = sum(item.span) / 2
            if 0 <= middle <= _MARGIN or 1 - _MARGIN <= middle <= 1:  # not cropped away
                margins[middle < 0.5].append(i)
    items = list(items)
    for found in margins.values():
        if len(found) == 1:
            i = found[0]
            beside = (o.span for n, o in enumerate(items) if n != i and o.span)
            top, bottom = items[i].span or (0.0, 0.0)
            alone = not any(above < bottom and below > top for above, below in beside)
            items[i] = items[i]._replace(in_margin=True, alone=alone)
    return items


def _is_page_number(item: _Item, page: int, numbers: dict[int, list[int]]) -> bool:
    """Whether a bare number in a margin (`_with_margin_numbers`) is its page's number: a page at
    most `_AROUND` away counts on or back to it (`numbers`: each page's bare numbers in its
    margins). Where no page near has one, only a number that is the page's own place in the file
    and stands alone on its line. Four digits that read as a year are one, unless they are the
    page's place."""
    if not item.in_margin:
        return False
    number = int(item.text)
    around = [
        (other, shown)
        for other in range(page - _AROUND, page + _AROUND + 1)
        if other != page
        for shown in numbers.get(other, [])
    ]
    if not around:
        return number == page and item.alone
    follows = any(shown - number == other - page for other, shown in around)
    return follows and (number not in _YEARS or number == page)


def _without_page_numbers(pages: dict[int, list[_Item]]) -> dict[int, list[_Item]]:
    numbers = {
        page: [int(item.text) for item in items if item.in_margin] for page, items in pages.items()
    }
    return {
        page: [item for item in items if not _is_page_number(item, page, numbers)]
        for page, items in pages.items()
    }


def _page_content(page: Any, search: TableSearch) -> tuple[list[_Item], bool]:
    elements = list(_walk(page))
    tables = search.tables(elements, page.height)
    items = _items(elements, tables, page.shown)
    if tables and _hides_an_instruction(elements, items):
        search.put_back(len(tables))
        items = _items(elements, [], page.shown)
    has_image = any(isinstance(element, LTImage) for element in elements)
    return _with_margin_numbers(items), has_image


def _hides_an_instruction(elements: list[Any], items: list[_Item]) -> bool:
    """Whether a text box reads as an instruction to an AI system (CRL-137) and no item with that
    text does: lines drawn between its words would otherwise keep it from being marked."""
    marked = [item.text for item in items if instruction_match(item.text)]
    for element in elements:
        if isinstance(element, LTTextContainer):
            found = instruction_match(clean_text_box(element.get_text()))
            if found and not any(found in text for text in marked):
                return True
    return False


def _items(elements: list[Any], found: list[PageTable], shown: tuple[float, float]) -> list[_Item]:
    items: list[_Item] = []
    bottom, top = shown
    height = top - bottom or 1.0  # a page of no height has no margins either
    tables = dict(enumerate(found, start=1))
    tabled = {glyph: number for number, table in tables.items() for glyph in table.glyphs}
    for element in elements:
        if isinstance(element, LTTextContainer):
            if tabled and any(id(g) in tabled for g in glyphs(element)):
                items += _around_tables(element, tabled, tables)
            elif text := clean_text_box(element.get_text()):
                span = ((top - element.y1) / height, (top - element.y0) / height)
                items.append(_Item(text, span=span))
    return items


def _around_tables(
    element: Any, tabled: dict[int, int], tables: dict[int, PageTable]
) -> Iterator[_Item]:
    """A text box that holds some of a table's text: what it holds besides, as paragraphs, and,
    where the table's text first comes, the table's rows, which leave `tables`."""
    outside: list[str] = []
    for glyph in glyphs(element):
        number = tabled.get(id(glyph))
        if number is None:
            outside.append(glyph.get_text())
            continue
        if text := clean_text_box("".join(outside)):
            yield _Item(text)
        outside = []
        if number in tables:
            for row, text in tables.pop(number).rows:
                yield _Item(text, row=f"table {number} / row {row}")
    if text := clean_text_box("".join(outside)):
        yield _Item(text)


class PdfIngestor:
    format = "pdf"
    extensions = (".pdf",)

    def __init__(self, ocr: OcrSettings | None = None, max_units: int = MAX_UNITS) -> None:
        self.ocr = ocr  # None: ingest.ocr is off
        self.max_units = max_units  # read no further (CRL-279)

    def ingest(self, path: Path) -> SourceDocument:
        pages: dict[int, list[_Item]] = {}
        scanned: list[int] = []
        units = UnitCount(path.name, self.max_units)
        search = TableSearch()
        try:
            for number, page in enumerate(extract_pages(path), start=1):
                items, has_image = _page_content(page, search)
                # a number stamped on a scan is no text layer
                if has_image and all(i.span and _BARE_NUMBER.match(i.text) for i in items):
                    scanned.append(number)
                for item in items:
                    if not item.in_margin:  # no unit; `ingest_file` counts one that stays
                        units.add(BlockKind.PARAGRAPH)
                pages[number] = items
        except PDFPasswordIncorrect as e:
            raise IngestError(
                f"{path.name} is password-protected; remove the password and retry"
            ) from e
        except (OSError, IngestError):
            raise  # the registry reports "cannot be read"; more units than the cap says so itself
        except Exception as e:  # pdfminer raises many unrelated types for damaged files
            raise IngestError(
                f"{path.name} is not a readable PDF file ({type(e).__name__}: {error_reason(e)})"
            ) from e
        if not pages:
            raise IngestError(f"{path.name} is not a readable PDF file (it has no pages)")
        if scanned:
            pages.update(self._recognise(path, scanned))
        pages = _without_page_numbers(pages)
        blocks: list[Block] = []
        for number, items in pages.items():
            for item in items:
                index = len(blocks)
                blocks.append(
                    Block(
                        id=f"b{index + 1}",
                        kind=BlockKind.TABLE_CELL if item.row else BlockKind.PARAGRAPH,
                        text=item.text,
                        provenance=Provenance(
                            source_path=str(path),
                            index=index,
                            page=number,
                            locator=item.row or f"page {number}",
                            ocr=item.confidence is not None,
                            ocr_confidence=item.confidence,
                        ),
                    )
                )
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=file_sha256(path),
            blocks=blocks,
            notices=search.notices(),
        )

    def _recognise(self, path: Path, scanned: list[int]) -> dict[int, list[_Item]]:
        if self.ocr is None:
            raise NeedsOCRError(path.name, scanned)
        try:
            found = ocr_pages(path, scanned, self.ocr)
        except OcrUnavailableError as e:
            raise OcrMissingError(path.name, scanned) from e
        except OcrError as e:
            raise IngestError(f"{path.name}: text recognition failed on {e}") from e
        return {
            number: _with_margin_numbers(
                [
                    _Item(text, p.confidence, span=p.span)
                    for p in paragraphs
                    if (text := clean_text_box(p.text))
                ]
            )
            for number, paragraphs in found.items()
        }
