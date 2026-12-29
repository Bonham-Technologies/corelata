"""A PDF's pages, laid out by pdfminer (CRL-306). To put a page's text boxes in reading order, one
column after the other, pdfminer joins them two by two, looking at every pair again as it goes: 500
boxes take under a second, 900 over three and a few thousand many minutes, in a file of 100 KB. So
a page with more than `MAX_BOXES` skips that step, and its boxes are read from the top, left to
right, which is the order pdfminer gives with the step turned off."""

from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from pdfminer.converter import PDFPageAggregator
from pdfminer.layout import (
    LAParams,
    LTFigure,
    LTPage,
    LTTextBox,
    LTTextGroup,
    LTTextGroupLRTB,
)
from pdfminer.pdfinterp import PDFPageInterpreter, PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pdfminer.utils import apply_matrix_rect, mult_matrix

# The most text boxes put in reading order: the page's own, and those of its figures together. A box
# is about a paragraph or a table's cell, so a page of print is far below it.
MAX_BOXES = 500


def _from_the_top(boxes: Sequence[LTTextBox]) -> list[LTTextGroup]:
    ordered = sorted(boxes, key=lambda box: (-box.y0, box.x0))
    return [LTTextGroupLRTB([box]) for box in ordered]


class Page(LTPage):
    in_figures = 0  # the boxes its figures have held so far
    # the bottom and top of the part a reader sees, its crop box (CRL-308)
    shown: tuple[float, float]

    def group_textboxes(self, laparams: LAParams, boxes: Sequence[LTTextBox]) -> list[LTTextGroup]:
        if len(boxes) > MAX_BOXES:
            return _from_the_top(boxes)
        return super().group_textboxes(laparams, boxes)


class _Figure(LTFigure):
    def __init__(self, page: Page, name: str, bbox: Any, matrix: Any) -> None:
        super().__init__(name, bbox, matrix)
        self.page = page

    def group_textboxes(self, laparams: LAParams, boxes: Sequence[LTTextBox]) -> list[LTTextGroup]:
        self.page.in_figures += len(boxes)
        if self.page.in_figures > MAX_BOXES:
            return _from_the_top(boxes)
        return super().group_textboxes(laparams, boxes)


class _Layout(PDFPageAggregator):
    """pdfminer's own, with the page and figures above in place of its classes."""

    def begin_page(self, page: PDFPage, ctm: Any) -> None:
        super().begin_page(page, ctm)
        self.page = Page(self.pageno, self.cur_item.bbox)
        _, bottom, _, top = apply_matrix_rect(ctm, page.cropbox)
        bottom, top = max(bottom, 0.0), min(top, self.page.height)
        # a crop box that shows nothing of the page is ignored
        self.page.shown = (bottom, top) if bottom < top else (0.0, self.page.height)
        self.cur_item = self.page

    def begin_figure(self, name: str, bbox: Any, matrix: Any) -> None:
        super().begin_figure(name, bbox, matrix)
        self.cur_item = _Figure(self.page, name, bbox, mult_matrix(matrix, self.ctm))


def extract_pages(path: Path) -> Iterator[Page]:
    """Each page's layout, as `pdfminer.high_level.extract_pages` gives it, the text inside figures
    included."""
    with path.open("rb") as file:
        resources = PDFResourceManager()
        device = _Layout(resources, laparams=LAParams(all_texts=True))
        interpreter = PDFPageInterpreter(resources, device)
        for page in PDFPage.get_pages(file):
            interpreter.process_page(page)
            yield device.page
