"""Tables in a PDF page's text layer (CRL-279), read one unit per row as "Header: value; Header:
value", as CSV and XLSX rows read. Two kinds are found, with pdfplumber's geometry over the page
pdfminer has already parsed: a grid drawn with ruling lines, and rows of text aligned in columns.
An aligned one counts only when it passes strict checks (`_aligned_table`), so prose, two-column
pages and contents lists stay paragraphs.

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

_NUMBER = re.compile(r"[-+−–(]?\s?[$€£¥]?\s?\d[\d.,\s]*(?:%|[kKmMbB]n?|pp)?\s?\)?")
_YEAR = re.compile(r"(?:19|20)\d\d")
_PAGE = re.compile(r"\d{1,4}")

Glyph = dict[str, Any]  # one character, as pdfplumber's functions read it


@dataclass
class PageTable:
    top: float
    left: float
    rows: list[tuple[int, str]]  # each row's number in the table and its text
    glyphs: set[int]  # the `id` of every LTChar its rows were read from


class _TooLargeError(Exception):
    """The page holds more than the search is allowed to work through."""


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


def _raw_text(chars: list[Glyph]) -> str:
    """The characters' text, its lines kept; one drawn twice, as some bold text is, counts once."""
    return extract_text(dedupe_chars(chars), x_tolerance_ratio=_WORD_GAP) if chars else ""


def _is_number(text: str) -> bool:
    return len(text) <= MAX_LABEL_CHARS and bool(_NUMBER.fullmatch(text))


def _is_header(cells: list[str]) -> bool:
    """Whether the first row names the columns: short labels, none a number other than a year. A
    table carried over from the page before starts with a row of values, which names nothing."""
    return all(
        len(c) <= MAX_LABEL_CHARS and (bool(_YEAR.fullmatch(c)) or not _is_number(c)) for c in cells
    )


def _row_texts(rows: list[list[str]], titles: set[int]) -> list[tuple[int, str]]:
    """Each row's number, counted from 1, and its text, the header row and empty rows left out.
    `titles`: the numbers of the rows that are one cell across the whole table; one of those, and
    a lone value above the header, is read as it is."""
    header: list[str] | None = None
    found = []
    for number, cells in enumerate(rows, start=1):
        values = [cell for cell in cells if cell]
        if number in titles or (header is None and len(values) < 2):
            text = "".join(values)
        elif header is None and _is_header(cells):
            header = cells
            continue
        else:
            header = header or [""] * len(cells)
            text = "; ".join(
                f"{header[i] or f'col{i + 1}'}: {cell}" for i, cell in enumerate(cells) if cell
            )
        if text:
            found.append((number, text))
    return found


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
        texts = None
        if (
            len(ids) == len(inside)
            and ids.isdisjoint(taken)
            and not _unreadable(inside)
            and not words.cut_by(rows)
        ):
            texts = _cell_texts(rows)
        if texts is None:
            rejected.append(ids)
            continue
        left, top, right, _ = grid.bbox
        titles = {
            number
            for number, row in enumerate(grid.rows, start=1)
            if any(cell and cell[0] == left and cell[2] == right for cell in row.cells)
        }
        taken |= ids
        tables.append(PageTable(top, left, _row_texts(texts, titles), ids))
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


def _cell_texts(rows: list[list[list[Glyph]]]) -> list[list[str]] | None:
    """Every cell's text, or None when a cell shows the grid is not the table's own rows: one
    longer than a cell, or a stack of numbers, in a table whose rows have no lines between them."""
    texts = []
    for row in rows:
        texts.append([])
        for cell in row:
            if len(cell) > MAX_CELL_CHARS:
                return None
            raw = _raw_text(cell)
            stack = raw.split("\n")
            if len(stack) > 1 and all(map(_is_number, stack)):
                return None
            texts[-1].append(clean_text_box(raw))
    return texts


def _aligned_tables(chars: list[Glyph]) -> list[PageTable]:
    """The tables drawn without a grid: runs of consecutive lines, each of two or more pieces of
    text set apart by a wide gap, that `_aligned_table` accepts."""
    printed = [c for c in chars if c["text"].strip() and c["upright"]]
    pieces = extract_words(printed, return_chars=True, x_tolerance_ratio=_COLUMN_GAP)
    runs: list[list[list[Glyph]]] = [[]]
    for line in cluster_objects(pieces, "top", _TOLERANCE):
        if runs[-1]:
            above = max(piece["bottom"] for piece in runs[-1][-1])
            if line[0]["top"] - above > _ROW_GAP * line[0]["height"]:
                runs.append([])
        if len(line) > 1:
            runs[-1].append(line)
        else:
            runs.append([])
    return [table for run in runs if (table := _aligned_table(run)) is not None]


def _aligned_table(run: list[list[Glyph]]) -> PageTable | None:
    """The run as a table, or None unless it has at least `_MIN_ROWS` rows, short cells, two
    thirds of its rows filling every column and none with two pieces in one, and a column after
    the first that is mostly numbers and is not a contents list's page numbers."""
    pieces = sorted((piece for line in run for piece in line), key=lambda p: p["x0"])
    if len(run) < _MIN_ROWS or any(len(p["text"]) > _MAX_ALIGNED_CHARS for p in pieces):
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
    if _unreadable(chars):
        return None
    rows = [
        [clean_text_box(_raw_text(row[i]["chars"])) if i in row else "" for i in range(len(starts))]
        for row in placed
    ]
    values = list(zip(*rows[1:], strict=True))
    numeric = [i for i, v in enumerate(values) if 2 * sum(map(_is_number, v)) > len(v)]
    if not any(numeric) or _is_contents(values, numeric):  # any: one past the first, index 0
        return None
    top = min(piece["top"] for piece in run[0])
    return PageTable(top, starts[0], _row_texts(rows, set()), {c["id"] for c in chars})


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
