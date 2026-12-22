"""Tables in a PDF page's text layer (CRL-279), read one unit per row as "Header: value; Header:
value", as CSV and XLSX rows read. Two kinds are found, with pdfplumber's geometry over the page
pdfminer has already parsed: a grid drawn with ruling lines, and rows of text aligned in columns.
An aligned one counts only when it passes strict checks (`_aligned_table`), so prose, two-column
pages and contents lists stay paragraphs.

A wrong label is worse than none: the first row names the columns only when its style or the
values below it show that it does (`_names_columns`), and a table where a value could go to the
wrong column, or a label be cut short, is not read as one.

A PDF is hostile input, so each step is bounded by its input before it starts: a page past
`MAX_CHARS`, `MAX_LINES`, `MAX_CROSSINGS`, `MAX_POINTS`, `MAX_CORNERS` or `MAX_SCANS` is not
searched, and once a file's search has taken `SEARCH_S` no other step starts. A page that is not
searched, or whose search fails, is read as paragraphs; the file is never refused for its
tables."""

import re
import time
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from pdfminer.layout import LTChar, LTCurve, LTRect, LTTextContainer
from pdfplumber.table import (
    Table,
    cells_to_tables,
    edges_to_intersections,
    intersections_to_cells,
    merge_edges,
)
from pdfplumber.utils import (
    cluster_objects,
    dedupe_chars,
    extract_text,
    extract_words,
    filter_edges,
)

from corelata.ingest.base import clean_text_box, plural
from corelata.schema import NoticeCode, SourceNotice

# The seconds one file's search may take before no other step starts.
SEARCH_S = 60.0
# The most of a page that is searched. A dense page of print holds under 10,000 characters, and a
# grid of 60 rows by 20 columns about 1,300 points where its lines cross and 400,000 pairs.
MAX_CHARS = 20_000
MAX_LINES = 10_000  # the straight edges of its lines, rectangles and curves
MAX_CROSSINGS = 50_000  # horizontal lines times vertical ones, once joined
MAX_POINTS = 2_500  # where they cross
MAX_CORNERS = 500_000  # pairs of those points tried as the corners of a cell
MAX_CELLS = 5_000  # one table's rows times its columns
MAX_SCANS = 2_000_000  # characters looked at to fill a page's cells
MAX_CELL_CHARS = 1_000  # a box holding more is page layout, not a cell
MAX_LABEL_CHARS = 100  # a longer cell is no header label: every row would repeat it

_TOLERANCE = 3  # pdfplumber's own, in points: lines this close are one line
_WORD_GAP = 0.15  # of the font size: a wider gap between characters is a space
_COLUMN_GAP = 1.0  # of the font size: a wider gap between words starts another column
_ROW_GAP = 2.0  # of the row's height: a wider gap between lines ends an aligned table
_MIN_ROWS = 3  # of an aligned table, its header included
_MAX_ALIGNED_CHARS = 60  # an aligned table's longest cell
_PROSE_CHARS = 20  # the mean length of a column's cells from which they may be lines of prose
_SAME_PLACE = 0.1  # of the font size: a character this close to its like is the same, drawn twice

_NUMBER = re.compile(r"[-+−–(]?\s?[$€£¥]?\s?\d[\d.,\s]*(?:%|[kKmMbB]n?|pp)?\s?\)?")
# A cell that starts with a figure, whatever follows it: "1,200 t", "USD 5m", "12/03/2026".
_FIGURE = re.compile(r"\W{0,3}(?:(?:US|[A-Z]{3})\W)?\W{0,3}\d")
_NO_VALUE = re.compile(r"[-–—−.…*\s]+|n\W?a\W?|nil|none|tbc|tbd|unknown", re.IGNORECASE)
_YEAR = re.compile(r"(?:19|20)\d\d")
# A year or a span of years, and any words after it: "2025", "2024/25", "2025 est."
_YEAR_LABEL = re.compile(r"(?:19|20)\d\d(?:[/–-]\d\d(?:\d\d)?)?(?:\s?[^\W\d].*|\s?[(*].*)?")
_PAGE = re.compile(r"\d{1,4}")

Glyph = dict[str, Any]  # one character, as pdfplumber's functions read it


@dataclass
class _Row:
    """A table's row: each column's text, None where the row has no cell of its own (part of a
    merged one, or nothing in an aligned table), and the styles its text is drawn in."""

    cells: list[str | None]
    styles: list[set[Any]]
    title: bool = False  # one cell across the whole table
    merged: bool = False  # a cell of it spans several columns or rows


@dataclass
class PageTable:
    top: float
    left: float
    rows: list[tuple[int, str]]  # each row's number in the table and its text
    glyphs: set[int]  # the `id` of every LTChar its rows were read from


class _TooLargeError(Exception):
    """The page holds more than the search is allowed to work through."""


class _AmbiguousError(Exception):
    """A value of the table could be read as another, or as another cell's."""


def glyphs(element: LTTextContainer[Any]) -> Iterator[Any]:
    """A text box's or line's LTChar and LTAnno items, in the order its text has them."""
    for item in element:
        if isinstance(item, LTTextContainer):
            yield from glyphs(item)
        else:
            yield item


class TableSearch:
    """One file's search, page by page, and what its upload notices count."""

    def __init__(self) -> None:
        self.read = 0
        self.missed = 0
        self.spent = 0.0

    def tables(self, elements: list[Any], height: float) -> list[PageTable]:
        """The page's tables, from the top; `elements` are its layout objects, those inside
        figures included."""
        lines = _ruling_lines(elements, height)
        found = self._step(_ruled_tables, lines, elements, height)
        if found is None:
            self.missed += _hold_a_grid(lines)
            return []
        tables, rejected, rest = found
        aligned = self._step(_aligned_tables, rest) or []
        taken = {g for table in aligned for g in table.glyphs}
        self.missed += sum(grid.isdisjoint(taken) for grid in rejected)
        self.read += len(tables) + len(aligned)
        return sorted([*tables, *aligned], key=lambda t: (t.top, t.left))

    def _step[**P, R](self, step: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R | None:
        """What the step gives, or None when the file's time is spent or the step fails."""
        if self.spent >= SEARCH_S:
            return None
        started = time.monotonic()
        try:
            return step(*args, **kwargs)
        except Exception:  # a damaged or oversized page is read as paragraphs, never refused
            return None
        finally:
            self.spent += time.monotonic() - started

    def put_back(self, count: int) -> None:
        """`count` tables just found are read as paragraphs after all."""
        self.read -= count
        self.missed += count

    def notices(self) -> list[SourceNotice]:
        found = []
        if self.read:
            text = f"{plural(self.read, 'table was', 'tables were')} read, one unit per row"
            found.append(SourceNotice(code=NoticeCode.TABLES_FOUND, count=self.read, text=text))
        if self.missed:
            text = (
                f"{plural(self.missed, 'table was', 'tables were')} not recognised; "
                f"{'its' if self.missed == 1 else 'their'} text was read as paragraphs"
            )
            found.append(
                SourceNotice(code=NoticeCode.TABLES_NOT_RECOGNISED, count=self.missed, text=text)
            )
        return found


def _ruling_lines(elements: list[Any], height: float) -> list[dict[str, Any]]:
    """The horizontal and vertical edges of what the page draws, as pdfplumber's edges, measured
    from the page's top; it stops one past `MAX_LINES`."""
    lines: list[dict[str, Any]] = []
    for curve in elements:
        if not isinstance(curve, LTCurve):
            continue
        points = [*curve.pts, curve.pts[0]] if isinstance(curve, LTRect) else curve.pts
        for (xa, ya), (xb, yb) in pairwise(points):
            width, tall = abs(xa - xb), abs(ya - yb)
            if min(width, tall) >= 1 or max(width, tall) < 1:
                continue  # a slanted edge or a dot
            top = height - max(ya, yb)
            edge = {"x0": min(xa, xb), "x1": max(xa, xb), "top": top, "bottom": top + tall}
            orientation = "h" if width > tall else "v"
            lines.append(edge | {"width": width, "height": tall, "orientation": orientation})
            if len(lines) > MAX_LINES:
                return lines
    return lines


def _hold_a_grid(lines: list[dict[str, Any]]) -> bool:
    """Whether the page has the lines a grid needs, two each way."""
    kinds = Counter(line["orientation"] for line in lines)
    return kinds["h"] >= 2 and kinds["v"] >= 2


def _page_glyphs(elements: list[Any], height: float) -> list[Glyph]:
    found: list[Glyph] = []
    size = 0
    for element in elements:
        if not isinstance(element, LTTextContainer):
            continue
        for char in glyphs(element):
            if not isinstance(char, LTChar):
                continue
            text = char.get_text()
            size += max(len(text), 1)  # a font can map one character to any amount of text
            if size > MAX_CHARS:
                raise _TooLargeError
            top = height - char.y1
            found.append(
                {
                    "x0": char.x0,
                    "x1": char.x1,
                    "top": top,
                    "bottom": height - char.y0,
                    "doctop": top,
                    "text": text,
                    "upright": char.upright,
                    "size": char.size,
                    "fontname": str(char.fontname),
                    "style": (
                        str(char.fontname),
                        round(char.size, 1),
                        repr(char.graphicstate.ncolor),
                    ),
                    "id": id(char),
                }
            )
    return found


def _unreadable(chars: Iterable[Glyph]) -> bool:
    """Text that sorting its characters from left to right would garble: turned on its side, or
    written from right to left."""
    return any(
        not c["upright"] or any(unicodedata.bidirectional(t) in ("R", "AL") for t in c["text"])
        for c in chars
    )


def _once(chars: list[Glyph]) -> list[Glyph]:
    """The characters, one drawn twice, as some bold text is, counted once. The distance is in
    proportion to the text: at a fixed one, small print would lose its double letters."""
    return dedupe_chars(chars, tolerance=_SAME_PLACE * min(c["size"] for c in chars))


def _overprinted(chars: list[Glyph]) -> bool:
    """Whether letters or figures are drawn over others: read from left to right, two texts in
    one place would mix into a value neither holds."""
    solid = [c for c in chars if c["text"].isalnum()]
    return any(
        after["x0"] < (before["x0"] + before["x1"]) / 2
        for line in cluster_objects(solid, "top", _TOLERANCE)
        for before, after in pairwise(sorted(line, key=lambda c: c["x0"]))
    )


def _raw_text(chars: list[Glyph]) -> str:
    """The characters' text, its lines kept."""
    if not chars:
        return ""
    chars = _once(chars)
    if _overprinted(chars):
        raise _AmbiguousError
    return extract_text(chars, x_tolerance_ratio=_WORD_GAP)


def _styles(chars: list[Glyph]) -> set[Any]:
    return {c["style"] for c in chars if c["text"].strip()}


def _is_number(text: str) -> bool:
    return len(text) <= MAX_LABEL_CHARS and bool(_NUMBER.fullmatch(text))


def _is_value(text: str) -> bool:
    """A figure, a date, or a sign that there is none: no column's name. A year may be one."""
    if _YEAR_LABEL.fullmatch(text):
        return False
    return bool(_FIGURE.match(text) or _NO_VALUE.fullmatch(text))


def _may_name(row: _Row) -> bool:
    return all(cell is not None and len(cell) <= MAX_LABEL_CHARS for cell in row.cells) and not any(
        _is_value(cell) for cell in row.cells if cell
    )


def _own_style(row: _Row) -> Any:
    """The one style all the row's text is drawn in, or None."""
    styles = set().union(*row.styles)
    return styles.pop() if len(styles) == 1 else None


def _names_columns(row: _Row, below: list[_Row]) -> bool:
    """Whether the first row names the columns, and is no row of values, as a form's first line
    and a table carried over from the page before are. None of its cells is a value or merged,
    and either its style is not that of the rows below, or a column after the first has a name
    here and only values below. Names and values in turn ("Vessel, Star, Crew, 25") are a form's
    lines as well as a header's, so there only the style tells."""
    if row.merged or not _may_name(row):
        return False
    columns = range(1, len(row.cells))
    values = {i: [r.cells[i] or "" for r in below if r.cells[i] and not r.title] for i in columns}
    if any(
        _YEAR.fullmatch(row.cells[i] or "") and v and all(map(_YEAR.fullmatch, v))
        for i, v in values.items()
    ):
        return False  # the year each row is about
    style = _own_style(row)
    others = [r for r in below if not r.title]
    plain = [bool(others) and not any(style in r.styles[i] for i in columns) for r in others]
    if style is not None and plain and plain[0] and 2 * sum(plain) > len(plain):
        return True
    figures = {i for i, v in values.items() if row.cells[i] and _all_values(v)}
    return bool(figures) and figures != set(range(1, len(row.cells) + 1, 2))


def _all_values(cells: list[str]) -> bool:
    """Whether a column holds only values, one at least a figure."""
    figures = [cell for cell in cells if not _NO_VALUE.fullmatch(cell)]
    return bool(figures) and all(_is_value(cell) or _is_number(cell) for cell in figures)


def _row_texts(rows: list[_Row]) -> list[tuple[int, str]]:
    """Each row's number, counted from 1, and its text, the header row and empty rows left out.
    A row that is one cell across the whole table, and a lone value above the header, is read as
    it is. A header that names a column no row has a value in is a row too, so none of its text
    is lost."""
    header: _Row | None = None
    at = 0  # the header's number, and where its row would go
    labels: list[str] | None = None
    unused: set[int] = set()
    found: list[tuple[int, str]] = []
    for number, row in enumerate(rows, start=1):
        filled = [(i, cell) for i, cell in enumerate(row.cells) if cell]
        if row.title or (labels is None and len(filled) < 2):
            text = "".join(cell for _, cell in filled)
        else:
            if labels is None and _names_columns(row, rows[number:]):
                header, at = row, number
                labels = [cell or "" for cell in row.cells]
                unused = {i for i, _ in filled}
                continue
            if header is not None and _own_style(row) == _own_style(header) is not None:
                if row.cells == header.cells:
                    continue  # the header again
                if len(filled) > 1 and _may_name(_Row([c or "" for c in row.cells], row.styles)):
                    header, labels = None, None  # another header: the first one's labels end here
            labels = labels or [""] * len(row.cells)
            unused -= {i for i, _ in filled} if header else set()
            text = _labelled(filled, labels)
        if text:
            found.append((number, text))
    if unused:
        cells = rows[at - 1].cells
        named = [(i, cell) for i, cell in enumerate(cells) if cell]
        found.append((at, _labelled(named, [""] * len(cells))))
        found.sort()
    return found


def _labelled(cells: list[tuple[int, str]], labels: list[str]) -> str:
    return "; ".join(f"{labels[i] or f'col{i + 1}'}: {cell}" for i, cell in cells)


def _corner_pairs(points: Iterable[tuple[float, float]]) -> int:
    """How many pairs `intersections_to_cells` may try: for each point, those below it, each with
    those to its right, all of them when lines are broken so that no cell closes."""
    below: Counter[float] = Counter()
    right: Counter[float] = Counter()
    pairs = 0
    for x, y in sorted(points, reverse=True):
        pairs += below[x] * (right[y] + 1)
        below[x] += 1
        right[y] += 1
    return pairs


def _ruled_tables(
    lines: list[dict[str, Any]], elements: list[Any], height: float
) -> tuple[list[PageTable], list[set[int]], list[Glyph]]:
    """The page's ruled tables, the characters of each grid that holds a table but is not read
    as one, and the characters left for the aligned search. The steps are those of pdfplumber's
    "lines" strategy, taken one at a time so that each can be bounded first."""
    if len(lines) > MAX_LINES:
        raise _TooLargeError
    chars = _page_glyphs(elements, height)
    joined = filter_edges(merge_edges(lines, *[_TOLERANCE] * 4), min_length=_TOLERANCE)
    across = sum(line["orientation"] == "h" for line in joined)
    if across * (len(joined) - across) > MAX_CROSSINGS:
        raise _TooLargeError
    points = edges_to_intersections(joined, _TOLERANCE, _TOLERANCE)
    if len(points) > MAX_POINTS or _corner_pairs(points) > MAX_CORNERS:
        raise _TooLargeError
    grids = [Table(None, cells) for cells in cells_to_tables(intersections_to_cells(points))]
    if not grids:
        return [], [], chars
    fill, words = _CellFiller(chars), _Words(chars)
    tables: list[PageTable] = []
    rejected: list[set[int]] = []
    taken: set[int] = set()
    for grid in sorted(grids, key=lambda g: -len(g.cells)):  # a frame around a table comes last
        columns, depth = (len({cell[axis] for cell in grid.cells}) for axis in (0, 1))
        if columns < 2 or depth < 2:
            continue  # boxes, not a table
        if columns * depth > MAX_CELLS:
            rejected.append(set())
            continue
        rows = [[fill(cell) if cell else [] for cell in row.cells] for row in grid.rows]
        if sum(sum(any(c["text"].strip() for c in cell) for cell in row) > 1 for row in rows) < 2:
            continue  # no two rows of values: a chart's grid, a form's boxes
        inside = [c for row in rows for cell in row for c in cell]
        ids = {c["id"] for c in inside}
        read: list[_Row] | None = None
        if (
            len(ids) == len(inside)
            and ids.isdisjoint(taken)
            and not _unreadable(inside)
            and not words.cut_by(rows)
        ):
            try:
                read = _ruled_rows(grid, rows)
            except _AmbiguousError:
                taken |= ids  # nor by their alignment
        if read is None:
            rejected.append(ids)
            continue
        left, top, _, _ = grid.bbox
        taken |= ids
        tables.append(PageTable(top, left, _row_texts(read), ids))
    return tables, rejected, [c for c in chars if c["id"] not in taken]


class _CellFiller:
    """The characters whose centre lies in a cell, looked up among those at its height."""

    def __init__(self, chars: list[Glyph]) -> None:
        self.chars = sorted(chars, key=self._middle)
        self.middles = [self._middle(c) for c in self.chars]
        self.scanned = 0

    @staticmethod
    def _middle(char: Glyph) -> float:
        return (char["top"] + char["bottom"]) / 2

    def __call__(self, cell: tuple[float, float, float, float]) -> list[Glyph]:
        x0, top, x1, bottom = cell
        first, last = bisect_left(self.middles, top), bisect_left(self.middles, bottom)
        self.scanned += last - first
        if self.scanned > MAX_SCANS:
            raise _TooLargeError
        return [c for c in self.chars[first:last] if x0 <= (c["x0"] + c["x1"]) / 2 < x1]


class _Words:
    """The page's words, to tell a grid whose lines cut through one: text wider than its cell,
    whose figures would be split between two cells."""

    def __init__(self, chars: list[Glyph]) -> None:
        words = extract_words(chars, return_chars=True, x_tolerance_ratio=_WORD_GAP)
        self.word_of = {c["id"]: i for i, word in enumerate(words) for c in word["chars"]}
        self.sizes = [len(word["chars"]) for word in words]

    def cut_by(self, rows: list[list[list[Glyph]]]) -> bool:
        return any(
            count < self.sizes[word]
            for row in rows
            for cell in row
            for word, count in Counter(
                self.word_of[c["id"]] for c in cell if c["id"] in self.word_of
            ).items()
        )


def _ruled_rows(grid: Table, chars: list[list[list[Glyph]]]) -> list[_Row] | None:
    """The grid's rows, or None when a cell shows they are not the table's own: one longer than a
    cell, or a stack of values, in a table whose rows have no lines between them. Overprinted
    text and, below the first row, a value that several columns or rows share, which is none's
    alone, make the whole table ambiguous."""
    left, _, right, _ = grid.bbox
    lefts = sorted({cell[0] for cell in grid.cells})
    tops = sorted({cell[1] for cell in grid.cells})
    rows: list[_Row] = []
    for boxes, contents in zip((row.cells for row in grid.rows), chars, strict=True):
        row = _Row([], [_styles(cell) for cell in contents])
        row.title = any(box and box[0] == left and box[2] == right for box in boxes)
        for box, cell in zip(boxes, contents, strict=True):
            if len(cell) > MAX_CELL_CHARS:
                return None
            raw = _raw_text(cell)
            if _is_stack(raw.split("\n")):
                return None
            text = clean_text_box(raw)
            if box and (_spans(lefts, box[0], box[2]) or _spans(tops, box[1], box[3])):
                row.merged = True
                if rows and not row.title and _is_value(text):
                    raise _AmbiguousError
            row.cells.append(text if box else None)
        rows.append(row)
    return rows


def _spans(starts: list[float], start: float, end: float) -> bool:
    """Whether a cell from `start` to `end` holds more than one of the columns or rows that
    begin at `starts`."""
    return bisect_left(starts, end) - bisect_left(starts, start) > 1


def _is_stack(lines: list[str]) -> bool:
    values = sum(_is_number(line) or bool(_NO_VALUE.fullmatch(line)) for line in lines)
    return len(lines) > 1 and 2 * values > len(lines)


def _aligned_tables(chars: list[Glyph]) -> list[PageTable]:
    """The tables drawn without a grid: runs of consecutive lines, each of two or more pieces of
    text set apart by a wide gap, that `_aligned_table` accepts."""
    printed = [c for c in chars if c["text"].strip() and c["upright"]]
    pieces = extract_words(printed, return_chars=True, x_tolerance_ratio=_COLUMN_GAP)
    lines: list[list[Glyph]] = cluster_objects(pieces, "top", _TOLERANCE)
    runs: list[list[int]] = [[]]  # the numbers of each run's lines
    for number, line in enumerate(lines):
        if runs[-1]:
            above = max(piece["bottom"] for piece in lines[number - 1])
            if line[0]["top"] - above > _ROW_GAP * line[0]["height"]:
                runs.append([])
        if len(line) > 1:
            runs[-1].append(number)
        else:
            runs.append([])
    tables = []
    for run in runs:
        if len(run) < _MIN_ROWS:
            continue
        first, last = run[0], run[-1]
        around = (
            lines[first - 1] if first else [],
            lines[last + 1] if last + 1 < len(lines) else [],
        )
        with suppress(_AmbiguousError):
            if table := _aligned_table([lines[number] for number in run], *around):
                tables.append(table)
    return tables


def _aligned_table(
    run: list[list[Glyph]], above: list[Glyph], below: list[Glyph]
) -> PageTable | None:
    """The run of `_MIN_ROWS` lines or more as a table. None, or an error, unless it has short
    cells, two thirds of its rows filling every column and none with two pieces in one, a column
    after the first that is mostly numbers and is not a contents list's page numbers, no column of
    prose, no cell that goes on in another line and no value between two columns. `above`,
    `below`: the lines next to the run."""
    pieces = sorted((piece for line in run for piece in line), key=lambda p: p["x0"])
    if any(len(p["text"]) > _MAX_ALIGNED_CHARS for p in pieces):
        return None
    starts: list[float] = []  # the columns' left edges: where no piece of any row reaches across
    reach = float("-inf")
    for piece in pieces:
        if piece["x0"] > reach:
            starts.append(piece["x0"])
        reach = max(reach, piece["x1"])
    placed = [{bisect_right(starts, p["x0"]) - 1: p for p in line} for line in run]
    if any(len(row) < len(line) for row, line in zip(placed, run, strict=True)):
        return None
    if 3 * sum(len(row) == len(starts) for row in placed) < 2 * len(run):
        return None
    chars = [c for piece in pieces for c in piece["chars"]]
    if _unreadable(chars) or _Wrapping(starts, placed).cuts(above, below):
        return None
    rows = []
    for number, line in enumerate(placed):
        row = _Row([], [])
        for i in range(len(starts)):
            cell = line[i]["chars"] if i in line else []
            text = clean_text_box(_raw_text(cell))
            if len(line) < len(starts) and _is_value(text) and _is_adrift(i, line[i], placed[1:]):
                raise _AmbiguousError
            # the corner above the rows' names is often empty: no part of a wider cell
            row.cells.append(text if cell or not (number or i) else None)
            row.styles.append(_styles(cell))
        rows.append(row)
    values = list(zip(*([cell or "" for cell in row.cells] for row in rows[1:]), strict=True))
    numeric = [i for i, v in enumerate(values) if 2 * sum(map(_is_number, v)) > len(v)]
    if not any(numeric) or _is_contents(values, numeric):  # any: one past the first, index 0
        return None
    if any(map(_is_prose, values)):
        return None
    top = min(piece["top"] for piece in run[0])
    return PageTable(top, starts[0], _row_texts(rows), {c["id"] for c in chars})


def _is_adrift(column: int, piece: Glyph, rows: list[dict[int, Glyph]]) -> bool:
    """Whether a piece lines up, at its left, its right or its middle, with no other of its
    column in `rows`, as a value centred under two columns does."""
    near = piece["height"] / 2
    others = [row[column] for row in rows if column in row and row[column] is not piece]
    return not any(
        abs(piece["x0"] - o["x0"]) <= near
        or abs(piece["x1"] - o["x1"]) <= near
        or abs(piece["x0"] + piece["x1"] - o["x0"] - o["x1"]) <= 2 * near
        for o in others
    )


class _Wrapping:
    """Whether a cell of an aligned table goes on in another line, which would cut its text: read
    alone, "Exports excluding" would name the figure of "Exports excluding oil"."""

    def __init__(self, starts: list[float], rows: list[dict[int, Glyph]]) -> None:
        self.ends = [*starts[1:], float("inf")]  # where the next column starts
        self.starts = starts
        self.rows = rows
        full = [len(row) == len(starts) for row in rows]
        steps = [
            self._step(a, b)
            for (a, b), whole in zip(pairwise(rows), pairwise(full), strict=True)
            if all(whole)
        ]
        self.step = min(steps, default=0.0)  # from one row to the next

    @staticmethod
    def _step(upper: dict[int, Glyph], lower: dict[int, Glyph]) -> float:
        return float(min(p["top"] for p in lower.values()) - min(p["top"] for p in upper.values()))

    def _goes_on(self, upper: dict[int, Glyph], lower: dict[int, Glyph], part: set[int]) -> bool:
        """Whether every cell of the columns `part` goes on from `upper` in `lower`: it starts at
        the same place, fits its column and is no value, and the line is closer than a row, begins
        with a small letter or did not fit on the line above."""
        if not part or not all(
            i in upper
            and i in lower
            and abs(upper[i]["x0"] - lower[i]["x0"]) <= _TOLERANCE
            and max(upper[i]["x1"], lower[i]["x1"]) <= self.ends[i]
            and not _is_value(lower[i]["text"])
            for i in part
        ):
            return False
        step = self._step(upper, lower)
        return (
            step < self.step - 1
            or (step <= self.step + 1 or not self.step)
            and (
                all(lower[i]["text"][0].islower() for i in part)
                or all(self._full(upper[i], lower[i], self.ends[i]) for i in part)
            )
        )

    @staticmethod
    def _full(upper: Glyph, lower: Glyph, end: float) -> bool:
        """Whether the first word of `lower` had no room after `upper`."""
        word = lower["text"].split()[0]
        width = (lower["x1"] - lower["x0"]) * len(word) / len(lower["text"])
        return bool(upper["x1"] + width > end)

    def _placed(self, line: list[Glyph]) -> dict[int, Glyph]:
        return {max(bisect_right(self.starts, p["x0"] + _TOLERANCE) - 1, 0): p for p in line}

    def cuts(self, above: list[Glyph], below: list[Glyph]) -> bool:
        for upper, lower in pairwise(self.rows):
            if len(lower) < len(self.starts) and self._goes_on(upper, lower, set(lower)):
                return True
        if below:
            line = self._placed(below)
            if self._goes_on(self.rows[-1], line, set(line)):
                return True
        if not above:
            return False
        line = self._placed(above)
        over = [
            i
            for i, piece in line.items()
            if i and piece["x1"] <= self.ends[i] and piece["x0"] >= self.starts[i] - _TOLERANCE
        ]
        if over and self._step(line, self.rows[0]) <= self.step + 1:
            return True  # the first line of a header's name, or of a value
        return self._goes_on(line, self.rows[0], set(line))


def _is_prose(cells: tuple[str, ...]) -> bool:
    """Whether a column's cells are the lines of a paragraph beside the table."""
    texts = [cell for cell in cells if cell]
    return sum(map(len, texts)) >= _PROSE_CHARS * len(texts) > 0 and 2 * sum(
        text[0].islower() for text in texts
    ) >= len(texts)


def _is_contents(values: list[tuple[str, ...]], numeric: list[int]) -> bool:
    """Titles, perhaps numbered, beside page numbers that never fall."""
    last = len(values) - 1
    pages = [int(v) for v in values[last] if _PAGE.fullmatch(v)]
    return (
        set(numeric) <= {0, last}
        and len(numeric) < len(values)
        and len(pages) == sum(map(_is_number, values[last]))
        and pages == sorted(pages)
    )
