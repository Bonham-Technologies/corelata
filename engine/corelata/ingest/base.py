"""Shared ingestion helpers and the Ingestor protocol."""

import hashlib
import re
import zipfile
from collections.abc import Collection, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Protocol

from corelata.schema import Block, BlockKind, Provenance, SourceDocument


class IngestError(ValueError):
    """The file cannot be turned into translatable text; message is user-facing."""


class UnsupportedFormatError(IngestError):
    pass


class Ingestor(Protocol):
    format: str
    extensions: tuple[str, ...]

    def ingest(self, path: Path) -> SourceDocument: ...


_SCENE_BREAK_RE = re.compile(r"^\s*(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,}|~{3,}|#|§)\s*$")
_BLANK_LINES_RE = re.compile(r"\n\s*\n")


def is_scene_break(text: str) -> bool:
    return bool(_SCENE_BREAK_RE.match(text))


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_utf8(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise IngestError(
            f"{path.name} is not valid UTF-8 (byte {e.start}); re-save it as UTF-8 and retry"
        ) from e


def error_reason(e: BaseException) -> str:
    """A library exception's message on one line, for "not a readable … file (…)". A KeyError's
    str() quotes its message; its first argument does not."""
    reason = e.args[0] if isinstance(e, KeyError) and e.args else e
    return " ".join(str(reason).split())


# The most an Office Open XML file (DOCX, PPTX, XLSX) may unpack to (CRL-142, CRL-176): the default
# `api.max_upload_mb`, the most text a CSV source can hold under it. A file that declares more is
# refused before any part of it is parsed, so a small zip cannot unpack to gigabytes.
MAX_UNPACKED_BYTES = 200 * 1024 * 1024

# Text at or below this font size, in any unit, is hidden from its reader: zero, as HTML's
# `font-size:0` (CRL-184) and a PPTX run sized zero (CRL-286). A tiny but non-zero size is read
# as visible text in every format.
HIDDEN_FONT_SIZE = 0.0

# The most units one source may hold (CRL-177), the default of `ingest.max_units_per_source`.
# Measured on make_source in a fresh process: 50,000 CSV rows took 1.4 s and peaked at 203 MB
# (XLSX: 1.2 s, 194 MB), 100,000 took 3.2 s and 328 MB, about 2.4 KB a unit; a 300-page report
# holds a few thousand.
MAX_UNITS = 50_000


def too_many_units(name: str, max_units: int) -> IngestError:
    return IngestError(
        f"{name} holds more than {max_units:,} units (paragraphs, rows or records); "
        "split it into smaller files and retry"
    )


class UnitCount:
    """The units a reader has built so far, refused as soon as there are more than `max_units`
    (CRL-273), so a body of millions of paragraphs is never held as millions of units. A break
    is no unit, as `ingest_file` counts them; a reader counts each unit once, as it builds it."""

    def __init__(self, name: str, max_units: int) -> None:
        self.name = name
        self.max_units = max_units
        self.count = 0

    def add(self, kind: BlockKind) -> None:
        if kind is BlockKind.BREAK:
            return
        self.count += 1
        if self.count > self.max_units:
            raise too_many_units(self.name, self.max_units)


def capped[T](items: Iterable[T], max_units: int, name: str) -> list[T]:
    """The items as a list, refused as soon as there are more than `max_units` (CRL-177), so a
    file of millions of rows is never held as a list of millions."""
    kept: list[T] = []
    for item in items:
        if len(kept) == max_units:
            raise too_many_units(name, max_units)
        kept.append(item)
    return kept


# An encrypted Office file is an OLE compound file holding the encrypted package, as are the
# older binary formats (.xls, .ppt); neither is a zip.
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def check_package(path: Path, kind: str) -> None:
    """Refuse an Office Open XML file before a parser opens it (CRL-142): an encrypted one, one
    that is not a zip, and one whose parts unpack to more than `MAX_UNPACKED_BYTES`. The sizes the
    zip declares bound what is read: Python's zipfile never returns more of a part than it
    declares, and fails its CRC check when the part holds more."""
    with path.open("rb") as f:
        if f.read(len(_OLE_MAGIC)) == _OLE_MAGIC:
            raise IngestError(
                f"{path.name} is password-protected or in the older binary format; remove the "
                f"password or save it as {kind} and retry"
            )
        try:
            with zipfile.ZipFile(f) as archive:
                unpacked = sum(info.file_size for info in archive.infolist())
        except zipfile.BadZipFile as e:
            raise IngestError(
                f"{path.name} is not a readable {kind} file ({error_reason(e)})"
            ) from e
    if unpacked > MAX_UNPACKED_BYTES:
        raise IngestError(
            f"{path.name} unpacks to more than {MAX_UNPACKED_BYTES // (1024 * 1024)} MB; "
            "split it into smaller files and retry"
        )


def plural(n: int, one: str, many: str | None = None) -> str:
    """ "1 cell", "3 cells", "1,200 cells": a count and the word that goes with it."""
    return f"{n:,} {one if n == 1 else many or one + 's'}"


def strip_nul(text: str) -> str:
    """NUL characters carry no text and Postgres cannot store them."""
    return text.replace("\x00", "")


_HYPHENATED = re.compile(r"(\w)-\n(\w)")
_WHITESPACE = re.compile(r"\s+")


def _join_hyphenated(match: re.Match[str]) -> str:
    before, after = match.group(1), match.group(2)
    return before + after if after.islower() else match.group(0)


def clean_text_box(raw: str) -> str:
    """A text box's or OCR paragraph's text: hyphenated line breaks joined, whitespace collapsed."""
    text = _HYPHENATED.sub(_join_hyphenated, strip_nul(raw))
    return _WHITESPACE.sub(" ", text).strip()


def split_paragraphs(text: str) -> list[str]:
    return list(iter_paragraphs(text))


def iter_paragraphs(text: str) -> Iterator[str]:
    """The paragraphs `split_paragraphs` gives, one at a time, so a reader that stops at its
    unit cap splits no further (CRL-273)."""
    normalized = strip_nul(text).replace("\r\n", "\n").replace("\r", "\n")
    start = 0
    for blank in _BLANK_LINES_RE.finditer(normalized):
        paragraph = normalized[start : blank.start()].strip()
        start = blank.end()
        if paragraph:
            yield paragraph
    paragraph = normalized[start:].strip()
    if paragraph:
        yield paragraph


def make_blocks(
    source_path: str,
    items: list[tuple[BlockKind, str, str | None]],
    hidden: Collection[int] = (),
    ocr: Mapping[int, float] | None = None,
) -> list[Block]:
    """`hidden`: the indexes of the items whose text the document hides from its reader
    (CRL-137). `ocr`: the indexes of the items OCR read from a picture, with their confidence
    (CRL-174)."""
    ocr = ocr or {}
    return [
        Block(
            id=f"b{i + 1}",
            kind=kind,
            text=text,
            provenance=Provenance(
                source_path=source_path,
                index=i,
                locator=locator,
                hidden=i in hidden,
                ocr=i in ocr,
                ocr_confidence=ocr.get(i),
            ),
        )
        for i, (kind, text, locator) in enumerate(items)
    ]


_ISO_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[T ][\d:.]+(?:Z|[+-]\d{2}:?\d{2})?)?$")


# The `SourceDocument.meta` keys (CRL-96), which become the source's provenance: what the file
# says about when it was issued and who originated it, offered to the writer as hints.
HINT_KEYS = ("date", "origin")

# A hint comes from the file's own metadata, which anyone can write: past this many characters
# it is not a date or a name, and it would otherwise reach the writer and the report whole.
HINT_MAX_CHARS = 200


# C0 and C1 control characters and DEL, less the ones `str.split` reads as whitespace (tab, line
# feed, vertical tab, form feed, carriage return, the four separators and NEL): they carry no
# text, and python-docx refuses them, so one in a hint would cost the run its DOCX export.
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f]")
# The control characters `str.split` reads as whitespace that no Word or PDF file can hold, with
# NEL: not the tab, line feed and carriage return, which every export takes.
_CONTROL_SPACE = re.compile(r"[\x0b\x0c\x1c-\x1f\x85]")


def printable(text: str) -> str:
    """`text` without control characters (CRL-307): one that stands for white space is a space,
    any other is dropped, and the rest of the text is as it was."""
    return _CONTROL_SPACE.sub(" ", _CONTROL.sub("", text))


def _hint(value: str | None) -> str:
    text = " ".join(_CONTROL.sub("", value or "").split())
    return text if len(text) <= HINT_MAX_CHARS else text[: HINT_MAX_CHARS - 1].rstrip() + "…"


def source_meta(date: str | None, origin: str | None) -> dict[str, str]:
    """The `SourceDocument.meta` hints (CRL-96): blanks left out, an ISO 8601 timestamp cut to
    its date, anything else kept as the file wrote it, whitespace collapsed to single spaces,
    control characters dropped and cut to `HINT_MAX_CHARS`."""
    meta: dict[str, str] = {}
    date = _hint(date)
    if date:
        match = _ISO_DATE.match(date)
        meta["date"] = match.group(1) if match else date
    origin = _hint(origin)
    if origin:
        meta["origin"] = origin
    return meta
