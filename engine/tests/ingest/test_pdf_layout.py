"""Pages with very many text boxes (CRL-306): pdfminer's reading-order step compares every pair of
boxes over again as it joins them, so a small file could hold a thread for hours."""

import pytest
from pdfminer.high_level import extract_pages as pdfminer_pages
from pdfminer.layout import LAParams, LTLayoutContainer

from corelata.ingest import pdf_layout
from corelata.ingest.pdf import PdfIngestor
from corelata.testing.pdf import Drawing, Table, make_pdf


def _runs(places: list[tuple[int, int, str]]) -> bytes:
    """A content stream showing each text at its place, small enough to be a box of its own."""
    shown = (b"1 0 0 1 %d %d Tm (%s) Tj" % (x, y, text.encode()) for x, y, text in places)
    return b"BT /F1 4 Tf " + b" ".join(shown) + b" ET"


def _grid(columns: int, rows: int, name: str = "r") -> tuple[bytes, list[str]]:
    """`columns` by `rows` separate runs, and their texts from the top, left to right. They are
    drawn from the bottom up, so the order in the file is not the order on the page."""
    places = [
        (10 + 12 * column, 780 - 15 * row, f"{name}{row}.{column}")
        for row in range(rows)
        for column in range(columns)
    ]
    return _runs(places[::-1]), [text for _, _, text in places]


@pytest.fixture
def grouped(monkeypatch):
    """How many boxes each call of pdfminer's reading-order step was given. One that is given more
    than the limit fails at once: the step itself would not finish."""
    counts: list[int] = []
    step = LTLayoutContainer.group_textboxes

    def counted(self, laparams, boxes):
        counts.append(len(boxes))
        assert len(boxes) <= pdf_layout.MAX_BOXES, "grouped a crowded page"
        return step(self, laparams, boxes)

    monkeypatch.setattr(LTLayoutContainer, "group_textboxes", counted)
    return counts


def _read(tmp_path, *pages) -> list[str]:
    path = tmp_path / "page.pdf"
    path.write_bytes(make_pdf(list(pages)))
    return [block.text for block in PdfIngestor().ingest(path).blocks]


def test_a_page_of_thousands_of_boxes_skips_the_reading_order_step(tmp_path, grouped):
    content, texts = _grid(49, 49)
    assert len(texts) == 2_401
    assert _read(tmp_path, Drawing(content)) == texts  # none lost, from the top, left to right
    assert grouped == []


def test_the_limit_is_the_last_count_read_in_columns(tmp_path, monkeypatch, grouped):
    monkeypatch.setattr(pdf_layout, "MAX_BOXES", 4)
    columns = [(72, 700, "a1"), (72, 685, "a2"), (400, 695, "b1"), (400, 680, "b2")]
    assert _read(tmp_path, Drawing(_runs(columns))) == ["a1", "a2", "b1", "b2"]
    assert grouped == [4]
    more = [*columns, (72, 500, "c")]
    assert _read(tmp_path, Drawing(_runs(more))) == ["a1", "b1", "a2", "b2", "c"]
    assert grouped == [4]


def test_one_crowded_page_leaves_the_others_as_they_were(tmp_path, monkeypatch, grouped):
    monkeypatch.setattr(pdf_layout, "MAX_BOXES", 4)
    columns = [(72, 700, "a1"), (72, 685, "a2"), (400, 695, "b1"), (400, 680, "b2")]
    crowded, texts = _grid(5, 5)
    page = Drawing(_runs(columns))
    in_columns = ["a1", "a2", "b1", "b2"]
    assert _read(tmp_path, page, Drawing(crowded), page) == [*in_columns, *texts, *in_columns]


def test_the_figures_of_a_page_share_one_limit(tmp_path, monkeypatch, grouped):
    """A form drawn over and over costs the file a few bytes each time."""
    monkeypatch.setattr(pdf_layout, "MAX_BOXES", 10)
    form, texts = _grid(2, 2, "f")
    body = _runs([(300, 700, "body")])
    page = Drawing(b"/Fm1 Do " * 50 + body, forms=(form,))
    assert sorted(_read(tmp_path, page)) == sorted([*texts * 50, "body"])
    # two forms of four boxes fit in ten; the page's own text has a limit of its own
    assert grouped == [4, 4, 1]


def test_a_page_under_the_limit_is_laid_out_as_pdfminer_lays_it_out(tmp_path):
    path = tmp_path / "pages.pdf"
    grid, _ = _grid(15, 15)
    form, _ = _grid(3, 3, "f")
    path.write_bytes(
        make_pdf(
            [
                ["A paragraph\nof two lines.", Table((("Port", "Tonnes"), ("Varna", "1,200")))],
                "image",
                [],
                Drawing(grid + b" /Fm1 Do", forms=(form,)),
                Drawing(grid, rotate=90),
            ]
        )
    )

    def drawn(element):
        text = element.get_text() if hasattr(element, "get_text") else None
        inside = [drawn(e) for e in element] if hasattr(element, "__iter__") else []
        return element.bbox if hasattr(element, "bbox") else None, text, inside

    ours = [drawn(page) for page in pdf_layout.extract_pages(path)]
    assert ours == [drawn(p) for p in pdfminer_pages(path, laparams=LAParams(all_texts=True))]
