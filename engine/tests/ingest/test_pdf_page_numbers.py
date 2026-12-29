"""CRL-308: a bare number in a PDF is dropped only when it is its page's number: alone in the top or
bottom margin and following the pages around it. Any other is a figure, and stays."""

import pytest

from corelata.ingest.base import IngestError
from corelata.ingest.pdf import NeedsOCRError, PdfIngestor
from corelata.schema import NoticeCode
from corelata.testing.pdf import Drawing, make_pdf

BODY = (72, 500, "Prose of the page.")
FOOT, HEAD = 40, 760


def _page(*texts, extra=b""):
    shown = b"\n".join(b"1 0 0 1 %d %d Tm (%s) Tj" % (x, y, t.encode()) for x, y, t in texts)
    return Drawing(b"BT /F1 12 Tf\n" + shown + b"\nET\n" + extra)


def _read(tmp_path, *pages, max_units=100):
    path = tmp_path / "doc.pdf"
    path.write_bytes(make_pdf(list(pages)))
    doc = PdfIngestor(max_units=max_units).ingest(path)
    return [(b.provenance.page, b.text) for b in doc.blocks], doc.notices


def _numbers(tmp_path, *pages):
    """The bare numbers read, with their pages."""
    return [(page, text) for page, text in _read(tmp_path, *pages)[0] if text.isdigit()]


def test_a_figure_in_the_body_of_a_page_stays(tmp_path):
    pages = [_page(BODY, (300, 400, "900"), (300, FOOT, str(n))) for n in (1, 2)]
    assert _read(tmp_path, *pages)[0] == [
        (1, "Prose of the page."),
        (1, "900"),
        (2, "Prose of the page."),
        (2, "900"),
    ]


def test_a_table_read_as_paragraphs_keeps_its_figures(tmp_path):
    """One figure stands under two columns, so the ruled table is not recognised."""
    cells = [(72, 620, 100, "Port"), (172, 620, 100, "Q1"), (272, 620, 100, "Q2")]
    cells += [(72, 580, 100, "Varna"), (172, 580, 200, "900")]
    cells += [(72, 540, 100, "Ruse"), (172, 540, 100, "5"), (272, 540, 100, "6")]
    lines = b"\n".join(b"%d %d %d 40 re S" % (x, y - 40, w) for x, y, w, _ in cells)
    page = _page(*((x + 4, y - 25, text) for x, y, _, text in cells), extra=lines)
    found, notices = _read(tmp_path, page)
    assert {(1, "900"), (1, "5"), (1, "6")} <= set(found)
    assert [n.code for n in notices] == [NoticeCode.TABLES_NOT_RECOGNISED]


def test_an_aligned_table_too_short_to_be_one_keeps_its_figures(tmp_path):
    page = _page((72, 600, "Varna"), (300, 600, "900"), (72, 560, "Burgas"), (300, 560, "75"))
    assert _numbers(tmp_path, page) == [(1, "900"), (1, "75")]


@pytest.mark.parametrize("y", [HEAD, FOOT, 89])  # 89: where LaTeX's article class puts it
@pytest.mark.parametrize("beside", [(), ((72, 0, "Annual report"),)], ids=["alone", "beside"])
def test_page_numbers_in_headers_and_footers_are_dropped(tmp_path, y, beside):
    running = [(x, y + up, text) for x, up, text in beside]
    pages = [_page(BODY, *running, (500, y, str(n))) for n in (46, 47, 48)]
    assert _numbers(tmp_path, *pages) == []


@pytest.mark.parametrize(
    ("crop", "read"),
    [
        (b"100 150 512 642", ["900", "75"]),  # the number stands at the foot of what is shown
        (b"100 60 512 642", ["900", "75", "n"]),  # and here well above it
        (b"100 200 512 642", ["900", "75", "n"]),  # here it is cropped away
        (b"900 900 999 999", ["900", "75", "n"]),  # a crop box beside the page is ignored
    ],
)
def test_the_margins_are_those_of_the_page_as_cropped(tmp_path, crop, read):
    pages = [
        _page((200, 400, "Prose."), (300, 300, "900"), (300, 250, "75"), (300, 170, str(n)))
        for n in (5, 6, 7)
    ]
    path = tmp_path / "cropped.pdf"
    path.write_bytes(make_pdf(pages).replace(b"/Rotate 0", b"/CropBox [%s] /Rotate 0" % crop))
    found = [b.text for b in PdfIngestor().ingest(path).blocks if b.provenance.page == 2]
    assert found == ["Prose.", *(text.replace("n", "6") for text in read)]


@pytest.mark.parametrize(
    ("rotate", "turn", "foot"),
    [(90, b"0 1 -1 0", (580, 400)), (180, b"-1 0 0 -1", (300, 752)), (270, b"0 -1 1 0", (30, 400))],
)
def test_the_foot_of_a_turned_page_is_where_a_reader_sees_it(tmp_path, rotate, turn, foot):
    def page(n):
        shown = ((300, 300, "Prose."), (300, 500, "900"), (*foot, str(n)))
        text = b"\n".join(b"%s %d %d Tm (%s) Tj" % (turn, x, y, t.encode()) for x, y, t in shown)
        return Drawing(b"BT /F1 12 Tf\n" + text + b"\nET", rotate=rotate)

    assert _numbers(tmp_path, page(5), page(6)) == [(1, "900"), (2, "900")]


def test_page_numbers_that_skip_a_page_or_change_margin_are_dropped(tmp_path):
    """A chapter's first page has its number at the foot, and a page of its own has none."""
    first, bare = _page(BODY, (300, FOOT, "12")), _page(BODY)
    assert _numbers(tmp_path, first, bare, _page(BODY, (500, HEAD, "14"))) == []


def test_numbering_that_starts_again_is_followed_on_both_sides(tmp_path):
    pages = [_page(BODY, (300, FOOT, n)) for n in ("8", "9", "1", "2")]
    assert _numbers(tmp_path, *pages) == []


def test_a_number_in_a_margin_that_follows_no_other_page_stays(tmp_path):
    figure = _page(BODY, (300, FOOT, "900"))
    numbered = [_page(BODY, (300, FOOT, n)) for n in ("1", "2", "3")]
    assert _numbers(tmp_path, figure) == [(1, "900")]
    assert _numbers(tmp_path, numbered[0], numbered[1], figure) == [(3, "900")]


def test_a_page_with_no_numbered_page_near_shows_its_own_place(tmp_path):
    assert _numbers(tmp_path, _page(BODY, (300, FOOT, "1"))) == []
    in_a_row = _page(BODY, (72, FOOT, "Varna"), (300, FOOT, "1"))
    assert _numbers(tmp_path, in_a_row) == [(1, "1")]  # it may be a table's last row


def test_several_numbers_in_one_margin_are_figures(tmp_path):
    """Pages of a sheet with rows in the margins: 5 and 6 stand where a page number would."""
    pages = [_page(BODY, (72, HEAD, a), (300, HEAD, b)) for a, b in (("5", "40"), ("6", "70"))]
    assert _numbers(tmp_path, *pages) == [(1, "5"), (1, "40"), (2, "6"), (2, "70")]


def test_years_that_head_a_run_of_pages_stay(tmp_path):
    pages = [_page(BODY, (72, HEAD, str(year))) for year in (2024, 2025, 2026)]
    assert _numbers(tmp_path, *pages) == [(1, "2024"), (2, "2025"), (3, "2026")]


def test_a_number_stamped_on_a_scan_is_no_text_layer(tmp_path):
    scan = _page((300, FOOT, "7"), extra=b"q 200 0 0 200 100 400 cm /Im1 Do Q")
    with pytest.raises(NeedsOCRError) as e:
        _read(tmp_path, _page(BODY), scan)
    assert e.value.pages == [2]


def test_page_numbers_do_not_count_towards_the_unit_cap(tmp_path):
    pages = [_page(BODY, (300, FOOT, str(n))) for n in (1, 2, 3)]
    assert len(_read(tmp_path, *pages, max_units=3)[0]) == 3
    with pytest.raises(IngestError, match="more than 2"):
        _read(tmp_path, *pages, max_units=2)
