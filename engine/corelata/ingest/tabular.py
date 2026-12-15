"""JSON, CSV and XLSX ingestion (spec §5.2): one unit per record or row, readable on its own."""

import csv
import datetime as dt
import io
import json
import math
import re
import threading
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterator
from decimal import MAX_EMAX, MAX_PREC, MIN_EMIN, ROUND_HALF_UP, Decimal, localcontext
from itertools import accumulate
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles.numbers import BUILTIN_FORMATS, BUILTIN_FORMATS_MAX_SIZE
from openpyxl.worksheet._reader import FORMULA_TAG, VALUE_TAG, WorkSheetParser

from corelata.ingest.base import (
    MAX_UNITS,
    MAX_UNPACKED_BYTES,
    IngestError,
    capped,
    check_package,
    error_reason,
    file_sha256,
    make_blocks,
    plural,
    read_utf8,
    strip_nul,
    too_many_units,
)
from corelata.schema import BlockKind, NoticeCode, SourceDocument, SourceNotice

Item = tuple[BlockKind, str, str | None]

_FIELD_LIMIT_LOCK = threading.Lock()


def _allow_fields_up_to(chars: int) -> None:
    """Raise the csv module's field limit (process-wide) to at least `chars`. It is never
    lowered or restored: the API parses uploads in worker threads, and another thread's parse
    may be relying on a limit this one raised (CRL-99)."""
    with _FIELD_LIMIT_LOCK:
        if csv.field_size_limit() < chars:
            csv.field_size_limit(chars)


def _scalar(value: object) -> str:
    if isinstance(value, str):
        return strip_nul(value)
    return json.dumps(value, ensure_ascii=False)


def _record_text(record: object) -> str:
    if isinstance(record, dict):
        return "; ".join(f"{k}: {_scalar(v)}" for k, v in record.items())
    return _scalar(record)


class JsonIngestor:
    format = "json"
    extensions = (".json",)

    def __init__(self, max_units: int = MAX_UNITS) -> None:
        self.max_units = max_units  # read no further (CRL-177)

    def ingest(self, path: Path) -> SourceDocument:
        try:
            data = json.loads(read_utf8(path))
        except json.JSONDecodeError as e:
            raise IngestError(f"{path.name} is not valid JSON (line {e.lineno}: {e.msg})") from e
        except RecursionError as e:
            raise IngestError(f"{path.name} is nested too deeply to read") from e
        found: Iterator[Item]
        if isinstance(data, list):
            found = (
                (BlockKind.TABLE_CELL, _record_text(r), f"record {i}")
                for i, r in enumerate(data, start=1)
            )
        elif isinstance(data, dict):
            found = (
                (BlockKind.TABLE_CELL, f"{k}: {_scalar(v)}", f"key {k}") for k, v in data.items()
            )
        else:
            found = iter([(BlockKind.TABLE_CELL, _scalar(data), "value")])
        items = capped((it for it in found if it[1].strip()), self.max_units, path.name)
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=file_sha256(path),
            blocks=make_blocks(str(path), items),
        )


def _csv_items(rows: Iterator[list[str]]) -> Iterator[Item]:
    """A unit per row with a value, its cells named by the first row's."""
    header: list[str] | None = None
    for number, raw in enumerate(rows, start=1):
        row = [strip_nul(c).strip() for c in raw]
        if header is None:
            header = row
            continue
        pairs = [
            f"{header[i] if i < len(header) else f'col{i + 1}'}: {cell}"
            for i, cell in enumerate(row)
            if cell
        ]
        if pairs:
            yield (BlockKind.TABLE_CELL, "; ".join(pairs), f"row {number}")


class CsvIngestor:
    format = "csv"
    extensions = (".csv",)

    def __init__(self, max_units: int = MAX_UNITS) -> None:
        self.max_units = max_units  # read no further (CRL-177)

    def ingest(self, path: Path) -> SourceDocument:
        text = read_utf8(path)
        # A field may be as long as the file (itself bounded by api.max_upload_mb on uploads).
        _allow_fields_up_to(len(text) + 1)
        reader = csv.reader(io.StringIO(text))
        try:  # rows are read as units are kept, so the cap stops the reading
            items = capped(_csv_items(reader), self.max_units, path.name)
        except csv.Error as e:
            raise IngestError(
                f"{path.name} is not a readable CSV file (row {reader.line_num}: {e})"
            ) from e
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=file_sha256(path),
            blocks=make_blocks(str(path), items),
        )


# The most text one XLSX file may hold (CRL-142), as much as a CSV source can under the default
# upload limit: a sheet can repeat one long shared string in every cell, so the text read can
# outgrow the file's unpacked size.
MAX_TEXT_CHARS = MAX_UNPACKED_BYTES


# What a number format shows as it is rather than as a code: quoted text, a character escaped
# with a backslash, the character after `_` (a space as wide as it) or `*` (a fill), and a
# bracketed colour, condition or locale.
_FORMAT_LITERAL = re.compile(r'"[^"]*"|\\.|[_*].|\[[^\]]*\]')
# The codes of a date format that show a part of a date rather than of a time of day.
_DATE_CODE = re.compile(r"[ydegb]", re.IGNORECASE)
_TIME_CODE = re.compile(r"[hs]", re.IGNORECASE)
# A bracketed condition (`[<0]`, `[>=100]`): a format with one picks its sections by the
# conditions, not by sign, so the second section is not simply the negative one.
_FORMAT_CONDITION = re.compile(r"\[[<>=]")


def _format_sections(code: str) -> list[str]:
    """A number format's sections (positive; negative; zero; text) without their literals."""
    return _FORMAT_LITERAL.sub("", code).split(";")


def _format_section(code: str) -> str:
    """A number format's first section, the one a positive number shows in, without its
    literals."""
    return _format_sections(code)[0]


def _percent_places(code: str, negative: bool = False) -> int | None:
    """The decimal places a number format shows a percentage with, or None when the format's
    first section is not a percentage: a `%` that is quoted or escaped (`0\\%`) shows as text and
    does not scale the number. With `negative`, the places a negative number shows with (CRL-237):
    those of the second section when the format has one that is a percentage too, else the
    first's. A format with a condition (`[<0]`) keeps the first section's places for every
    value."""
    section = _format_section(code)
    if "%" not in section:
        return None
    sections = _format_sections(code)
    if negative and len(sections) > 1 and "%" in sections[1] and not _FORMAT_CONDITION.search(code):
        section = sections[1]
    decimals = re.search(r"\.([0#?]+)", section)
    return len(decimals.group(1)) if decimals else 0


def _time_of_day(code: str) -> bool:
    """Whether a date format shows only a time of day (`h:mm`, `mm:ss`), as it does for a value of
    a day or more too."""
    section = _format_section(code)
    return bool(_TIME_CODE.search(section)) and not _DATE_CODE.search(section)


def _percent(value: float, places: int) -> str:
    """A percentage as the sheet shows it, rounded half away from zero as Excel rounds; never
    with a thousands separator, and never "-0%". A value too large for a float's range (an
    infinity) or not a number reads as stored. The arithmetic is exact at any magnitude."""
    number = Decimal(repr(value))
    if not number.is_finite():
        return str(value)
    with localcontext(prec=MAX_PREC, Emax=MAX_EMAX, Emin=MIN_EMIN):
        shown = (number * 100).quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP)
        return f"{shown + 0:f}%"


def _elapsed(value: dt.timedelta) -> str:
    """An elapsed time as hours:mm:ss, the hours counting on past a day as `[h]:mm:ss` shows
    them, whatever unit the format counts in; a fraction of a second follows the seconds."""
    sign = "-" if value < dt.timedelta(0) else ""
    hours, rest = divmod(abs(value), dt.timedelta(hours=1))
    minutes, rest = divmod(rest, dt.timedelta(minutes=1))
    fraction = f".{rest.microseconds:06}".rstrip("0") if rest.microseconds else ""
    return f"{sign}{hours}:{minutes:02}:{rest.seconds:02}{fraction}"


# The magnitudes a number reads without an exponent (CRL-226).
_PLAIN_FROM = Decimal("1e-9")
_PLAIN_BELOW = Decimal("1e15")


def _number(value: float) -> str:
    """A float as Excel's General format shows it (CRL-226): at most 15 significant digits, so a
    value saved with 17 (0.30000000000000004) reads as 0.3, and no exponent for a magnitude from
    1e-9 up to 1e15 (5e-05 reads as 0.00005). Beyond that range the exponent stays. The rounded
    digits stay decimal, never a float again: near a float's largest value they would round up to
    an infinity."""
    if not math.isfinite(value):
        return str(value)
    text = f"{value:.15g}"
    rounded = Decimal(text)
    if rounded == 0:
        return "0"
    if not _PLAIN_FROM <= abs(rounded) < _PLAIN_BELOW:
        return text
    plain = format(rounded, "f")
    return plain.rstrip("0").rstrip(".") if "." in plain else plain


def _cell_text(
    value: object,
    percent_places: int | None = None,
    time_of_day: bool = False,
    negative_places: int | None = None,
) -> str:
    """A cell's cached value as text, never what a formula would compute. Of its number format
    only these are applied (CRL-183): a percentage shows as the sheet shows it, to the format's
    decimal places (a negative one to its negative section's, `negative_places`, always with a
    minus sign, never parentheses); a date reads as YYYY-MM-DD, a date and time as
    YYYY-MM-DDTHH:MM:SS, a time of day (`time_of_day`: a format showing only a time, whatever
    the cell's whole days) as HH:MM:SS and an elapsed time (`[h]`, `[m]` or `[s]` formats) as
    hours:mm:ss. Any other number reads as its stored value, as Excel's General format shows it
    (`_number`, CRL-226): no thousands separator, currency, fixed decimals or other format text is
    applied."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, dt.datetime):
        if time_of_day:
            return value.time().isoformat()
        return value.date().isoformat() if value.time() == dt.time() else value.isoformat()
    if isinstance(value, dt.timedelta):
        return _elapsed(value)
    if percent_places is not None and isinstance(value, (int, float)):
        if value < 0 and negative_places is not None:
            return _percent(value, negative_places)
        return _percent(value, percent_places)
    if isinstance(value, float):
        return _number(value)
    return strip_nul(str(value)).strip()


def _style_formats(workbook: Any) -> Callable[[int], tuple[int | None, bool, int | None]]:
    """What a cell style's number format applies: the decimal places it shows a percentage with
    (None for a format that is not a percentage), whether it shows only a time of day, and the
    places it shows a negative percentage with (CRL-237); none of them for a style the workbook
    does not have. Each style is looked up once."""
    styles = workbook._cell_styles
    custom = dict(enumerate(workbook._number_formats, BUILTIN_FORMATS_MAX_SIZE))
    shown: dict[int, tuple[int | None, bool, int | None]] = {}

    def lookup(style: int) -> tuple[int | None, bool, int | None]:
        if style not in shown:
            fmt = styles[style].numFmtId if style < len(styles) else 0
            code = custom.get(fmt) or BUILTIN_FORMATS.get(fmt, "")
            shown[style] = (
                _percent_places(code),
                _time_of_day(code),
                _percent_places(code, negative=True),
            )
        return shown[style]

    return lookup


# An XML Schema boolean that is true, as a `hidden` attribute holds one.
_TRUE = ("1", "true")


def _size(size: str | None) -> float | None:
    """A row height or column width, or None when it is missing or unreadable."""
    try:
        return None if size is None else float(size)
    except ValueError:
        return None


def _zero(size: str | None) -> bool:
    """Whether a row height or column width is zero, which hides it in Excel as `hidden` does
    (CRL-165); a missing or unreadable size is not, and a size that is not a number above zero
    (zero, negative or NaN) is."""
    value = _size(size)
    return value is not None and not value > 0


def _column_is_hidden(attrs: dict[str, str]) -> bool:
    return attrs.get("hidden") in _TRUE or _zero(attrs.get("width"))


def _row_is_hidden(attrs: dict[str, str], zero_height: bool) -> bool:
    """Whether a row is hidden (CRL-137, CRL-165): `hidden`, a zero height, or a sheet whose
    rows are hidden by default (`sheetFormatPr zeroHeight`) and a row that sets no non-zero
    custom height of its own."""
    if attrs.get("hidden") in _TRUE or _zero(attrs.get("ht")):
        return True
    if not zero_height or attrs.get("customHeight") not in _TRUE:
        return zero_height
    height = _size(attrs.get("ht"))
    return height is None or not height > 0


def _hidden_columns(dimensions: dict[str, dict[str, str]]) -> Callable[[int], bool]:
    """Whether a column is hidden (CRL-137, CRL-165), from the sheet's `<col min max hidden
    width>` spans, which may overlap: a column is hidden when a span starting at or before it
    reaches it."""
    spans = sorted(
        (int(attrs["min"]), int(attrs.get("max", attrs["min"])))
        for attrs in dimensions.values()
        if _column_is_hidden(attrs)
    )
    starts = [lo for lo, _ in spans]
    reach = list(accumulate((hi for _, hi in spans), max))

    def hidden(column: int) -> bool:
        i = bisect_right(starts, column) - 1
        return i >= 0 and column <= reach[i]

    return hidden


class _Parser(WorkSheetParser):
    """openpyxl's sheet parser, counting the formula cells the file saved no value for
    (CRL-182): a file written by a program that does not compute formulas, and never opened in
    a spreadsheet application since. Their value is not read and never computed. A string
    formula's empty saved value (`t="str"` and an empty `<v>`, as Excel and LibreOffice save
    `=IF(…,"",…)`) is a saved value, the empty string: it has nothing to read and is not counted."""

    uncached = 0

    def parse_cell(self, element: Any) -> dict[str, Any]:
        cell: dict[str, Any] = super().parse_cell(element)
        if cell["value"] is None and element.find(FORMULA_TAG) is not None:
            saved_empty = element.get("t") == "str" and element.find(VALUE_TAG) is not None
            if not saved_empty:
                self.uncached += 1
        return cell


def _sheet_rows(
    workbook: Any, sheet: Any, uncached: Counter[str]
) -> Iterator[tuple[int, bool, dict[int, str], set[int]]]:
    """The rows the sheet's XML holds: the row number, whether the row is hidden, its cells as
    {column: text} without blank ones, and the columns of those that are hidden (CRL-137).
    openpyxl's own row iterator fills every row and column missing between the first and the one
    a row names, so a tiny file naming row 10^12 would never finish; its parser yields only the
    rows that are there (openpyxl 3.1, read-only mode). It reads the `<sheetFormatPr>` and
    `<cols>` elements, which come before the rows, before it yields the first row. Once the rows
    are read, `uncached` counts the sheet's formula cells without a saved value (CRL-182)."""
    with sheet._get_source() as src:
        parser = _Parser(
            src,
            sheet._shared_strings,
            data_only=True,
            epoch=workbook.epoch,
            date_formats=workbook._date_formats,
            timedelta_formats=workbook._timedelta_formats,
        )
        formats = _style_formats(workbook)
        column_hidden: Callable[[int], bool] | None = None
        zero_height = False
        for number, cells in parser.parse():
            if column_hidden is None:
                column_hidden = _hidden_columns(parser.column_dimensions)
                sheet_format = getattr(parser, "sheet_format", None)
                zero_height = bool(sheet_format is not None and sheet_format.zeroHeight)
            texts = {c["column"]: _cell_text(c["value"], *formats(c["style_id"])) for c in cells}
            row = {column: text for column, text in texts.items() if text}
            row_hidden = _row_is_hidden(parser.row_dimensions.get(str(number), {}), zero_height)
            yield number, row_hidden, row, {column for column in row if column_hidden(column)}
        if parser.uncached:
            uncached[sheet.title] += parser.uncached


# The most sheets a formula notice names (CRL-182); it counts the rest.
MAX_NOTICE_SHEETS = 5


def formula_notice(uncached: Counter[str]) -> list[SourceNotice]:
    """The notice for a workbook's formula cells without a saved value (CRL-182), naming the
    sheets they are on; none when there are none."""
    count = sum(uncached.values())
    if not count:
        return []
    sheets = list(uncached)
    named = ", ".join(sheets[:MAX_NOTICE_SHEETS])
    if len(sheets) > MAX_NOTICE_SHEETS:
        named += f" and {len(sheets) - MAX_NOTICE_SHEETS:,} more"
    verbs = "has no saved value and was" if count == 1 else "have no saved value and were"
    where = f"sheet {named}" if len(sheets) == 1 else f"sheets {named}"
    text = f"{plural(count, 'formula cell')} {verbs} not read ({where})"
    return [SourceNotice(code=NoticeCode.FORMULA_WITHOUT_VALUE, count=count, text=text)]


def _row_text(header: dict[int, str], cells: dict[int, str]) -> str:
    return "; ".join(
        f"{header.get(column) or f'col{column}'}: {cell}" for column, cell in sorted(cells.items())
    )


class XlsxIngestor:
    """One unit per row of each worksheet, with the sheet's first row that has a value as its
    header, as the CSV ingestor reads one (CRL-142). Formulas are read as the values the file
    cached, never evaluated; links to other workbooks are dropped; the rows of a hidden sheet,
    hidden rows and the cells of hidden columns are marked hidden (CRL-137), as are rows and
    columns of zero size (CRL-165), and a hidden row is never the header. A formula cell the file
    saved no value for is left out, and a notice counts them (CRL-182). Of a cell's number format,
    only percentages and dates, times and elapsed times are applied (`_cell_text`, CRL-183)."""

    format = "xlsx"
    extensions = (".xlsx",)

    def __init__(self, max_units: int = MAX_UNITS) -> None:
        self.max_units = max_units  # read no further (CRL-177)

    def ingest(self, path: Path) -> SourceDocument:
        check_package(path, "XLSX")
        items: list[Item] = []
        hidden: set[int] = set()
        uncached: Counter[str] = Counter()
        chars = 0
        with path.open("rb") as f:
            try:
                workbook = openpyxl.load_workbook(
                    f, read_only=True, data_only=True, keep_links=False
                )
            except Exception as e:  # openpyxl raises many unrelated types for bad files
                reason = error_reason(e).replace(str(path), path.name)
                raise IngestError(f"{path.name} is not a readable XLSX file ({reason})") from e
            try:
                for sheet in workbook.worksheets:
                    sheet_hidden = sheet.sheet_state != "visible"
                    header: dict[int, str] | None = None
                    for number, row_hidden, row, hidden_columns in _sheet_rows(
                        workbook, sheet, uncached
                    ):
                        if not row:
                            continue
                        if header is None and not row_hidden:  # a hidden row names nothing
                            header = row
                            continue
                        # a hidden row's or sheet's cells are one hidden unit; else the cells of
                        # hidden columns follow the row's other cells as a hidden unit of their own
                        if sheet_hidden or row_hidden:
                            parts = [(row, True)]
                        else:
                            shown = {c: t for c, t in row.items() if c not in hidden_columns}
                            concealed = {c: row[c] for c in hidden_columns}
                            parts = [(shown, False), (concealed, True)]
                        for cells, is_hidden in parts:
                            if not cells:
                                continue
                            text = _row_text(header or {}, cells)
                            chars += len(text)
                            if chars > MAX_TEXT_CHARS:
                                raise IngestError(
                                    f"{path.name} holds more text than "
                                    f"{MAX_TEXT_CHARS // (1024 * 1024)} MB; split it and retry"
                                )
                            if len(items) == self.max_units:
                                raise too_many_units(path.name, self.max_units)
                            if is_hidden:
                                hidden.add(len(items))
                            locator = f"sheet:{sheet.title}/row:{number}"
                            items.append((BlockKind.TABLE_CELL, text, locator))
            finally:
                workbook.close()
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=file_sha256(path),
            blocks=make_blocks(str(path), items, hidden),
            notices=formula_notice(uncached),
        )
