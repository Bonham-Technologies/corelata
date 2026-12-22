"""CRL-279: tables in a PDF's text layer are read one unit per row, within bounds."""

from types import SimpleNamespace

import pytest

from corelata.ingest import pdf, pdf_tables
from corelata.ingest.base import IngestError
from corelata.ingest.ocr import OcrSettings
from corelata.ingest.pdf import PdfIngestor
from corelata.ingest.registry import ingest_file
from corelata.ingest.units import read_source
from corelata.schema import BlockKind
from corelata.testing.pdf import Drawing, Table, make_pdf, table_stream

PORTS = (
    ("Port", "Tonnes", "Change"),
    ("Varna", "1,200", "5%"),
    ("Burgas", "900", "-2%"),
    ("Constanta", "14,800", "11%"),
)
PORT_ROWS = [
    ("page 1 / table 1 / row 2", "Port: Varna; Tonnes: 1,200; Change: 5%"),
    ("page 1 / table 1 / row 3", "Port: Burgas; Tonnes: 900; Change: -2%"),
    ("page 1 / table 1 / row 4", "Port: Constanta; Tonnes: 14,800; Change: 11%"),
]
ONE_READ = [("tables_found", 1, "1 table was read, one unit per row")]
ONE_MISSED = [
    (
        "tables_not_recognised",
        1,
        "1 table was not recognised; its text was read as paragraphs",
    )
]


def _read(tmp_path, *pages, **kwargs):
    """The units of a PDF of `pages`, and its notices."""
    path = tmp_path / "doc.pdf"
    path.write_bytes(make_pdf(list(pages)))
    source, notices = read_source("src1", path, **kwargs)
    return source.units, [(n.code.value, n.count, n.text) for n in notices]


def _rows(units):
    return [(u.locator, u.text) for u in units if u.kind is BlockKind.TABLE_CELL]


def _paragraphs(units):
    return [u.text for u in units if u.kind is BlockKind.PARAGRAPH]


@pytest.mark.parametrize("ruled", [True, False])
def test_each_row_of_a_table_is_a_unit_in_the_tables_place(tmp_path, ruled):
    page = ["Arrivals rose.", Table(PORTS, ruled=ruled), "Rail did not."]
    units, notices = _read(tmp_path, page)
    assert _rows(units) == PORT_ROWS
    assert [u.text for u in units] == [
        "Arrivals rose.",
        *(text for _, text in PORT_ROWS),  # and in no paragraph
        "Rail did not.",
    ]
    assert notices == ONE_READ


def test_tables_are_numbered_down_each_page(tmp_path):
    page = [Table(PORTS), "Between.", Table(PORTS[:3])]
    units, notices = _read(tmp_path, page, ["Prose."], page)
    assert [locator for locator, _ in _rows(units)] == [
        f"page {page} / table {table} / row {row}"
        for page in (1, 3)
        for table, last in ((1, 4), (2, 3))
        for row in range(2, last + 1)
    ]
    assert notices == [("tables_found", 4, "4 tables were read, one unit per row")]


def test_text_in_the_same_box_as_a_table_stays_a_paragraph(tmp_path):
    drawn = table_stream(Table(PORTS), 700)[0]
    # 14 points from the table's text above and below: pdfminer puts them in the first column's box
    drawn += b" BT /F1 12 Tf 76 714 Td (Table 1.) Tj 0 -82 Td (45) Tj ET"
    units, _ = _read(tmp_path, Drawing(drawn))
    assert [u.text for u in units] == ["Table 1.", *(text for _, text in PORT_ROWS), "45"]


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        # a table carried over from the page before has no header: its first row is values
        (
            (("Varna", "Bulgaria", "1,200"), ("Odesa", "Ukraine", "900")),
            ["col1: Varna; col2: Bulgaria; col3: 1,200", "col1: Odesa; col2: Ukraine; col3: 900"],
        ),
        ((("Port", "2025", "2026"), ("Varna", "5", "6")), ["Port: Varna; 2025: 5; 2026: 6"]),
        ((("", "Q1", "Q2"), ("Varna", "", "6")), ["col1: Varna; Q2: 6"]),
        ((("Traffic", "", ""), PORTS[0], PORTS[1]), ["Traffic", PORT_ROWS[0][1]]),
        ((("Port", "Ships"), ("Port of\nVar-\nna", "6")), ["Port: Port of Varna; Ships: 6"]),
        ((PORTS[0], ("", "", ""), PORTS[1]), [PORT_ROWS[0][1]]),
        ((("P" * 101, "Ships"), ("Varna", "6")), [f"col1: {'P' * 101}; col2: Ships", None]),
    ],
)
def test_ruled_rows_are_labelled_by_the_header(tmp_path, rows, expected):
    width = 1000 if len(rows[0][0]) > 100 else 120
    page = Drawing(table_stream(Table(rows, width=width), 700)[0], mediabox=(0, 0, 2100, 792))
    units, _ = _read(tmp_path, page)
    found = [text for _, text in _rows(units)]
    assert found == [text or "col1: Varna; col2: 6" for text in expected]


def test_a_cell_across_the_whole_table_is_read_as_it_is(tmp_path):
    boxes = [
        (72, 700, 100, "Port"),
        (172, 700, 100, "Ships"),
        (72, 680, 200, "Romania"),
        (72, 660, 100, "Constanta"),
        (172, 660, 100, "7"),
    ]
    drawn = b"\n".join(
        b"%d %d %d 20 re S BT /F1 12 Tf %d %d Td (%s) Tj ET" % (x, y, w, x + 4, y + 5, t.encode())
        for x, y, w, t in boxes
    )
    units, _ = _read(tmp_path, Drawing(drawn))
    assert [text for _, text in _rows(units)] == ["Romania", "Port: Constanta; Ships: 7"]


def test_text_drawn_twice_for_bold_is_read_once(tmp_path):
    drawn = table_stream(Table(PORTS), 700)[0]
    units, _ = _read(tmp_path, Drawing(drawn + b" 1 0 0 1 0.3 0 cm " + drawn))
    assert _rows(units) == PORT_ROWS
    assert _paragraphs(units) == []


def test_a_turned_page_with_its_origin_off_zero(tmp_path):
    """The page is stored lying on its side, its corner at (100, 50), and shown upright."""
    drawn = b"0 1 -1 0 892 50 cm " + table_stream(Table(PORTS), 700)[0]
    drawn += b" BT /F1 12 Tf 76 400 Td (After.) Tj ET"
    units, notices = _read(tmp_path, Drawing(drawn, mediabox=(100, 50, 892, 662), rotate=90))
    assert _rows(units) == PORT_ROWS
    assert _paragraphs(units) == ["After."]
    assert notices == ONE_READ


def test_rows_without_lines_between_them_are_read_by_their_alignment(tmp_path):
    """Only the header is ruled off: the grid's second row holds every value of a column."""
    stacked = Table((PORTS[0], tuple("\n".join(r[i] for r in PORTS[1:]) for i in range(3))))
    units, notices = _read(tmp_path, [stacked])
    assert _rows(units) == PORT_ROWS
    assert notices == ONE_READ


def test_a_page_with_a_picture_and_only_a_table_is_not_a_scan(tmp_path):
    logo = b" q 50 0 0 50 500 730 cm /Im1 Do Q"
    page = Drawing(table_stream(Table(PORTS), 700)[0] + logo)
    for ocr in (None, OcrSettings()):
        units, _ = _read(tmp_path, page, ocr=ocr)
        assert _rows(units) == PORT_ROWS


# ------------------------------------------------------------ what is not a table


def _lines(*lines, gap=300):
    """Lines of text drawn piece by piece, `gap` points apart."""
    return Table(tuple(lines), ruled=False, width=gap)


@pytest.mark.parametrize(
    "table",
    [
        _lines(("Introduction", "3"), ("Ports", "5"), ("Rail", "5"), ("Annex", "12")),
        _lines(("1", "Introduction", "3"), ("2", "Ports", "5"), ("3", "Rail", "9"), gap=150),
        _lines(
            ("The terminal handled more ships", "Rail traffic fell in the"),
            ("than in any year since 2014, and", "same months, by 11%, and the"),
            ("the operator expects 1,200 more", "operator blames the weather"),
            ("in the next quarter.", "and a strike."),
        ),
        _lines(("Varna", "1,200"), ("Burgas", "900")),  # two rows are no table without lines
        _lines(("Port", "Tonnes"), ("Varna", "5"), ("V" * 61, "4"), gap=500),
        _lines(("Port", "Ships", "Tonnes"), ("Varna", "9"), ("Burgas", "8"), ("Ruse", "7"), gap=99),
        _lines(("Varna", "Bulgaria"), ("Odesa", "Ukraine"), ("Constanta", "Romania")),
        _lines(("A wide first line across", "9", "8"), ("Varna", "7"), ("Ruse", "6"), gap=160),
    ],
    ids=["contents", "numbered", "columns", "short", "long", "uneven", "words", "ragged"],
)
def test_text_that_only_looks_aligned_stays_paragraphs(tmp_path, monkeypatch, table):
    page = Drawing(table_stream(table, 700)[0])
    units, notices = _read(tmp_path, page, ["Prose, with 1,200 in it."])
    assert _rows(units) == [] and notices == []
    monkeypatch.setattr(pdf_tables.TableSearch, "tables", lambda *a: [])  # as read before
    assert _read(tmp_path, page, ["Prose, with 1,200 in it."])[0] == units


def test_two_pieces_in_one_column_are_no_row(tmp_path):
    pieces = [
        (72, "A heading that reaches a long way"),
        (350, "1"),
        (72, "a"),
        (200, "b"),
        (350, "2"),
    ]
    pieces += [(72, "c"), (350, "3")]
    drawn = b"BT /F1 12 Tf "
    y = 714
    for x, text in pieces:
        y -= 14 * (x == 72)
        drawn += b"1 0 0 1 %d %d Tm (%s) Tj " % (x, y, text.encode())
    units, notices = _read(tmp_path, Drawing(drawn + b"ET"))
    assert _rows(units) == [] and notices == []


def test_a_wide_gap_or_a_single_piece_ends_an_aligned_table(tmp_path):
    first = table_stream(Table(PORTS, ruled=False), 700)[0]
    note = b" BT /F1 12 Tf 76 628 Td (Provisional.) Tj ET "
    second = table_stream(Table(PORTS[1:], ruled=False), 610)[0]
    third = table_stream(Table(PORTS, ruled=False), 500)[0]
    units, notices = _read(tmp_path, Drawing(first + note + second + third))
    assert [locator for locator, _ in _rows(units)] == [
        f"page 1 / table {t} / row {r}"
        for t, rows in ((1, 4), (2, 3), (3, 4))
        for r in range(1 if t == 2 else 2, rows + 1)
    ]
    assert _paragraphs(units) == ["Provisional."]
    assert notices[0][1] == 3


def test_boxes_and_a_charts_grid_are_no_table(tmp_path):
    box = b"60 600 400 100 re S 60 500 400 100 re S 60 400 20 1 re f 0 0 m 50 60 l S "
    chart = b" ".join(
        b"%d %d 40 40 re S" % (60 + 40 * i, 100 + 40 * j) for i in range(5) for j in range(5)
    )
    text = b" BT /F1 12 Tf 70 650 Td (A note in a box.) Tj 0 -535 Td (10) Tj 0 40 Td (20) Tj ET"
    units, notices = _read(tmp_path, Drawing(box + chart + text))
    assert _rows(units) == [] and notices == []
    assert "A note in a box." in _paragraphs(units)


# ------------------------------------------------------------ ruled tables not recognised


def _segments(*lines):
    return b" ".join(b"%d %d m %d %d l S" % line for line in lines)


def _overlapping():
    """A first column whose cells share their lower right corner, each holding the next one's
    text."""
    lines = [(x, 600 - x, x, 100) for x in (100, 150, 200)]
    lines += [(x, 600 - x, 600, 600 - x) for x in (100, 150, 200)]
    lines += [(100, 100, 600, 100), (500, 100, 500, 500), (600, 100, 600, 500)]
    text = b" BT /F1 12 Tf 210 120 Td (Inner.) Tj 300 0 Td (3) Tj 0 300 Td (2) Tj 0 50 Td (1) Tj ET"
    return _segments(*lines) + text


def _sideways(table):
    return b"0 1 -1 0 700 0 cm " + table_stream(table, 600)[0]


@pytest.mark.parametrize(
    "drawn",
    [
        _sideways(Table(PORTS)),
        table_stream(
            Table((("Port", "Note"), ("Varna", "\n".join(["x" * 60] * 17))), width=400), 700
        )[0],
        table_stream(Table((("Port", "Ships"), ("Varna", "1,200,000")), width=40), 700)[0],
        table_stream(Table((("Port", "Ships"), ("Varna", "5\n6"))), 700)[0],
        _overlapping(),
    ],
    ids=["sideways", "long", "cut", "stacked", "overlapping"],
)
def test_a_ruled_table_not_recognised_is_read_as_paragraphs_and_counted(tmp_path, drawn):
    units, notices = _read(tmp_path, Drawing(drawn))
    assert _rows(units) == [] and _paragraphs(units)
    assert notices == ONE_MISSED


@pytest.mark.parametrize("ruled", [True, False])
def test_right_to_left_text_is_left_to_the_paragraphs(tmp_path, monkeypatch, ruled):
    """Its characters sorted from left to right would read backwards."""
    real = pdf_tables.LTChar.get_text
    monkeypatch.setattr(
        pdf_tables.LTChar,
        "get_text",
        lambda self: real(self).replace("V", "\u0645"),
    )
    units, notices = _read(tmp_path, [Table(PORTS, ruled=ruled)])
    assert _rows(units) == []
    assert notices == (ONE_MISSED if ruled else [])


def test_a_table_inside_a_ruled_table_is_read_and_its_frame_is_counted(tmp_path):
    frame = b"60 600 300 150 re S 360 600 150 150 re S 60 500 300 100 re S 360 500 150 100 re S "
    text = b" BT /F1 12 Tf 400 720 Td (Beside.) Tj -330 -170 Td (Below.) Tj 330 0 Td (End.) Tj ET"
    inner = Table(tuple(row[:2] for row in PORTS))
    units, notices = _read(tmp_path, Drawing(frame + table_stream(inner, 730)[0] + text))
    assert [text for _, text in _rows(units)] == [
        "Port: Varna; Tonnes: 1,200",
        "Port: Burgas; Tonnes: 900",
        "Port: Constanta; Tonnes: 14,800",
    ]
    assert sorted(_paragraphs(units)) == ["Below.", "Beside.", "End."]
    assert notices == ONE_READ + ONE_MISSED


# ------------------------------------------------------------ bounds and failures


def _grid(columns, rows, step=20):
    """A grid's lines, each drawn from side to side."""
    wide, tall = columns * step, rows * step
    down = [(x * step, 0, x * step, tall) for x in range(columns + 1)]
    return _segments(*down, *[(0, y * step, wide, y * step) for y in range(rows + 1)])


def _broken(columns, rows):
    """Lines down, and across them short ones that close no cell."""
    down = [(100 * x + 50, 0, 100 * x + 50, 20 * rows) for x in range(columns)]
    across = [
        (100 * x + 30, 20 * y, 100 * x + 70, 20 * y) for x in range(columns) for y in range(rows)
    ]
    return _segments(*down, *across)


def _spy(monkeypatch, name, size):
    """Records the size of what each call to a pdfplumber function is given."""
    sizes = []
    real = getattr(pdf_tables, name)

    def spied(*args, **kwargs):
        sizes.append(size(*args))
        return real(*args, **kwargs)

    monkeypatch.setattr(pdf_tables, name, spied)
    return sizes


def _crossings(lines, *_):
    across = sum(line["orientation"] == "h" for line in lines)
    return across * (len(lines) - across)


@pytest.mark.parametrize(
    ("drawn", "searched"),
    [
        (_grid(20, 60), True),  # a large table's grid
        (_grid(20, 60) + b" 0 0 m 1 1 2 2 3 3 c S" * 5000, True),  # and curves that rule nothing
        (_segments(*[(9, 9, 9, 99)] * 5001, *[(9, 9, 99, 9)] * 5001), False),  # lines
        (b" ".join([b"9 9 90 90 re S"] * 2501), False),  # rectangles, four lines each
        (b"0 0 m " + b"0 9 l 9 9 l 9 0 l 0 0 l " * 2501 + b"S", False),  # one long path
        (_grid(250, 250), False),  # crossings
        (_grid(200, 200), False),  # points
        (_broken(10, 200), False),  # corners: 2,000 points, but a million pairs to try
        (_grid(2, 2) + b" BT /F1 1 Tf " + b"(1234567890) Tj " * 2001 + b"ET", False),  # characters
    ],
    ids=[
        "table",
        "curves",
        "lines",
        "rectangles",
        "path",
        "crossings",
        "points",
        "corners",
        "characters",
    ],
)
def test_a_hostile_page_never_reaches_a_costly_step(tmp_path, monkeypatch, drawn, searched):
    """pdfplumber's cost is the product of what a page holds, so it is bounded by its input: a
    page past a cap is refused before the step it would make costly, and read as paragraphs."""
    crossings = _spy(monkeypatch, "edges_to_intersections", _crossings)
    points = _spy(monkeypatch, "intersections_to_cells", len)
    pairs = _spy(monkeypatch, "intersections_to_cells", pdf_tables._corner_pairs)
    note = Drawing(b"BT /F1 12 Tf 10 5 Td (Note.) Tj ET " + drawn, mediabox=(0, 0, 14400, 14400))
    units, notices = _read(tmp_path, note)
    assert "Note." in " ".join(_paragraphs(units))
    assert bool(points) is searched
    assert notices == ([] if searched else ONE_MISSED)
    assert max(crossings, default=0) <= pdf_tables.MAX_CROSSINGS
    assert max(points, default=0) <= pdf_tables.MAX_POINTS
    assert max(pairs, default=0) <= pdf_tables.MAX_CORNERS


def test_text_mapped_to_more_text_counts_in_full(tmp_path, monkeypatch):
    """A font can map one character to any amount of text."""
    monkeypatch.setattr(pdf_tables.LTChar, "get_text", lambda self: "x" * 3000)
    assert _read(tmp_path, [Table(PORTS)])[1] == ONE_MISSED


def _staircase(steps):
    """Boxes that meet only at their corners: few cells, but many rows times columns."""
    boxes = b" ".join(b"%d %d 20 20 re S" % (20 * i, 20 * i) for i in range(steps))
    words = b" ".join(b"1 0 0 1 %d %d Tm (7) Tj" % (20 * i + 5, 20 * i + 5) for i in range(steps))
    return boxes + b" BT /F1 9 Tf " + words + b" ET"


def test_a_table_with_too_many_cells_is_counted_and_read_as_paragraphs(tmp_path):
    page = Drawing(_staircase(75), mediabox=(0, 0, 2000, 2000))
    units, notices = _read(tmp_path, page, ["Prose."])
    assert _rows(units) == [] and notices == ONE_MISSED


def test_filling_the_cells_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_tables, "MAX_SCANS", 20)
    units, notices = _read(tmp_path, [Table(PORTS)])
    assert _rows(units) == [] and notices == ONE_MISSED


def _clock(monkeypatch, *times):
    ticks = iter(times)
    monkeypatch.setattr(pdf_tables, "time", SimpleNamespace(monotonic=lambda: next(ticks)))


def test_no_step_starts_once_the_files_time_is_spent(tmp_path, monkeypatch):
    pages = [["Prose."], [Table(PORTS)], [Table(PORTS, ruled=False)], ["Prose."]]
    _clock(monkeypatch, 0, 1, 1, pdf_tables.SEARCH_S)  # both steps of the first page
    units, notices = _read(tmp_path, *pages)
    assert _rows(units) == [] and "1,200" in " ".join(_paragraphs(units))
    assert notices == ONE_MISSED  # only the page with ruling lines is known to hold a table


def test_the_time_is_checked_between_a_pages_steps(tmp_path, monkeypatch):
    _clock(monkeypatch, 0, pdf_tables.SEARCH_S)
    units, notices = _read(tmp_path, [Table(PORTS), Table(PORTS, ruled=False)])
    assert _rows(units) == PORT_ROWS and notices == ONE_READ


@pytest.mark.parametrize("step", ["merge_edges", "extract_words"])
def test_an_error_in_the_search_leaves_the_page_as_paragraphs(tmp_path, monkeypatch, step):
    def broken(*args, **kwargs):
        raise ValueError("bad geometry")

    monkeypatch.setattr(pdf_tables, step, broken)
    units, notices = _read(tmp_path, ["Prose.", Table(PORTS)], [Table(PORTS, ruled=False)])
    assert _rows(units) == [] and "1,200" in " ".join(_paragraphs(units))
    assert notices == ONE_MISSED


def test_rows_and_paragraphs_count_toward_the_unit_cap(tmp_path, monkeypatch):
    path = tmp_path / "doc.pdf"
    path.write_bytes(make_pdf([["Before.", Table(PORTS)], ["After."], ["Never read."]]))
    assert len(ingest_file(path, max_units=6).blocks) == 6
    read = []
    real = pdf._page_content
    monkeypatch.setattr(pdf, "_page_content", lambda *a: read.append(1) or real(*a))
    with pytest.raises(IngestError, match=r"^doc.pdf holds more than 4 units \(paragraphs, rows"):
        PdfIngestor(max_units=4).ingest(path)
    assert len(read) == 2  # the reading stops at the cap
