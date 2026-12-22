"""PDF ingestion (spec §4.1). Each text box pdfminer finds becomes a paragraph with its page
number, and each row of a table a unit of its own, in the table's place, whose text is in no
paragraph (`corelata.ingest.pdf_tables`, CRL-279). A page that shows an image but has no text is a
scanned page: with `ingest.ocr: auto` Tesseract reads it (`corelata.ingest.ocr`, CRL-95) and each
paragraph it finds becomes a block marked as OCR text with its mean confidence; with OCR off,
ingest stops with needs_ocr. Bare page numbers are dropped; blank pages are skipped."""

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

from pdfminer.high_level import extract_pages
from pdfminer.layout import LAParams, LTFigure, LTImage, LTTextContainer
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
from corelata.ingest.pdf_tables import PageTable, TableSearch, glyphs
from corelata.schema import Block, BlockKind, Provenance, SourceDocument

_PAGE_NUMBER = re.compile(r"^\d{1,4}$")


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


def _walk(elements: Any) -> Iterator[Any]:
    for element in elements:
        yield element
        if isinstance(element, LTFigure):
            yield from _walk(element)


def _kept(text: str) -> bool:
    return bool(text) and not _PAGE_NUMBER.match(text)


def _page_content(page: Any, search: TableSearch) -> tuple[list[_Item], bool]:
    elements = list(_walk(page))
    tables = search.tables(elements, page.height)
    items = _items(elements, tables)
    if tables and _hides_an_instruction(elements, items):
        search.put_back(len(tables))
        items = _items(elements, [])
    return items, any(isinstance(element, LTImage) for element in elements)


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


def _items(elements: list[Any], found: list[PageTable]) -> list[_Item]:
    items: list[_Item] = []
    tables = dict(enumerate(found, start=1))
    tabled = {glyph: number for number, table in tables.items() for glyph in table.glyphs}
    for element in elements:
        if isinstance(element, LTTextContainer):
            if tabled and any(id(g) in tabled for g in glyphs(element)):
                items += _around_tables(element, tabled, tables)
            elif _kept(text := clean_text_box(element.get_text())):
                items.append(_Item(text))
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
            for number, page in enumerate(
                extract_pages(path, laparams=LAParams(all_texts=True)), start=1
            ):
                items, has_image = _page_content(page, search)
                if not items and has_image:
                    scanned.append(number)
                for _ in items:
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
            number: [
                _Item(text, p.confidence)
                for p in paragraphs
                if _kept(text := clean_text_box(p.text))
            ]
            for number, paragraphs in found.items()
        }
