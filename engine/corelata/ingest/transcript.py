"""Ready-made transcripts (CRL-151): WebVTT (`.vtt`) and SubRip (`.srt`) captions, read offline with
no model call. Each cue with text is one unit, cues never merged, located by its start and end
(`00:01:12–00:01:15`). Markup is stripped (tags, VTT timestamps inside a cue, SubRip's `{\\an8}`
codes, character references); a VTT voice tag `<v Speaker>` becomes a `Speaker: ` prefix. A VTT
file's header, NOTE, STYLE and REGION blocks are skipped, cue settings after a timing are
ignored, and a line of only spaces ends a cue only where a new cue follows it. A file with no
WEBVTT line (VTT), a block with no timing or a bad one, a cue that ends before it starts, binary
data and no cues at all are refused, naming the line."""

import html
import io
import re
from collections.abc import Iterator
from pathlib import Path

from corelata.ingest.base import MAX_UNITS, IngestError, capped, file_sha256, make_blocks, read_utf8
from corelata.schema import BlockKind, SourceDocument

Item = tuple[BlockKind, str, str | None]

# Hours are optional (WebVTT) and minutes and seconds below 60; SubRip writes a comma before the
# milliseconds and WebVTT a dot, and either is read in both. Hours have at most 9 digits, so a run
# of digits is a bad timing rather than an integer too long for int().
_TIME = r"(?:(\d{1,9}):)?([0-5]\d):([0-5]\d)[.,](\d{3})"
_TIMING = re.compile(rf"[ \t]*{_TIME}[ \t]*-->[ \t]*{_TIME}(?:[ \t].*)?")
_HEADER = re.compile(r"WEBVTT(?:[ \t].*)?")
_SKIPPED = re.compile(r"(?:NOTE|STYLE|REGION)(?:[ \t].*)?")
# A tag never spans an opening bracket of its own kind: a match tried at one `<` (or `{\`) stops at
# the next, so every pattern below reads a line in linear time, however many unclosed brackets it
# holds (`<[^>]*>` would rescan the rest of the line from each one).
_VOICE = re.compile(r"<v(?:\.[^\s<>]*)?[ \t]([^<>\n]*)>")
_TAG = re.compile(r"<[^<>\n]*>|\{\\[^{}\n]*\}")
# A decimal character reference longer than any code point (U+10FFFF is 7 digits): html.unescape
# would turn its digits into an int, which Python refuses past 4,300 digits. It reads as U+FFFD,
# as html.unescape reads any reference outside Unicode.
_HUGE_REFERENCE = re.compile(r"&#\d{8,};?")


def _ms(hours: str | None, minutes: str, seconds: str, millis: str) -> int:
    return ((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(millis)


def _clock(ms: int) -> str:
    s = ms // 1000
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"


def _blocks(text: str) -> Iterator[tuple[int, list[str], bool]]:
    """Each run of non-blank lines, the number of its first line, and whether only whitespace-only
    lines came before it (no truly empty one). Lines are read one at a time, CRLF and a bare CR
    read as line ends."""
    block: list[str] = []
    start = 0
    soft = empty = False
    for number, line in enumerate(io.StringIO(text, newline=None), start=1):
        line = line.rstrip("\n")
        if line.strip():
            if not block:
                start, soft = number, not empty
            block.append(line)
        else:
            if block:
                yield start, block, soft
                block = []
                empty = False
            empty = empty or not line
    if block:
        yield start, block, soft


def _cue_text(lines: list[str]) -> str:
    """The cue's text as plain text, not markup: tags are dropped and character references then
    decoded, so `&lt;inaudible&gt;` reads `<inaudible>`, as a caption shows it. A bracket left
    unmatched stays as written. Nothing here makes the text safe to embed in HTML; every renderer
    escapes unit text as it does any source's."""

    def voice(match: re.Match[str]) -> str:
        name = match.group(1).strip()
        return f"{name}: " if name else ""

    text = _TAG.sub("", _VOICE.sub(voice, "\n".join(lines)))
    text = html.unescape(_HUGE_REFERENCE.sub("\ufffd", text))
    return "\n".join(" ".join(line.split()) for line in text.split("\n") if line.strip())


class _TranscriptIngestor:
    format: str
    extensions: tuple[str, ...]
    kind: str  # the format's name in a refusal
    webvtt: bool

    def __init__(self, max_units: int = MAX_UNITS) -> None:
        self.max_units = max_units

    def _refuse(self, name: str, reason: str) -> IngestError:
        return IngestError(f"{name} is not a readable {self.kind} file ({reason})")

    def _items(self, text: str, name: str) -> Iterator[Item]:
        blocks = _blocks(text)
        if self.webvtt:
            first = next(blocks, None)
            if first is None or first[0] != 1 or not _HEADER.fullmatch(first[1][0]):
                raise self._refuse(name, "it does not begin with WEBVTT")
            for offset, line in enumerate(first[1]):
                if "-->" in line:
                    raise self._refuse(
                        name,
                        f"line {1 + offset}: a blank line must separate the header from the "
                        "first cue",
                    )
        # WebVTT ends a cue only at an empty line, and YouTube's captions put a line of one space
        # between a cue's timing and its text; a stray space on a line meant as a separator is
        # common too. So a block after whitespace-only lines alone (`soft`) continues the cue
        # before it, unless it starts a cue of its own: a timing on its first line, or on its
        # second after an identifier. Each cue is held until the next block shows where it ends.
        cue: tuple[str, list[str]] | None = None  # the open cue's locator and text lines
        cues = 0
        for start, lines, soft in blocks:
            at = 0 if "-->" in lines[0] else 1 if len(lines) > 1 and "-->" in lines[1] else -1
            if at < 0 and soft and cue:
                cue[1].extend(lines)
                continue
            if cue and (text := _cue_text(cue[1])):
                yield (BlockKind.PARAGRAPH, text, cue[0])
            cue = None
            if self.webvtt and _SKIPPED.fullmatch(lines[0]):
                continue
            if at < 0:
                raise self._refuse(name, f"line {start}: no cue timing")
            timing = _TIMING.fullmatch(lines[at])
            if not timing:
                raise self._refuse(name, f"line {start + at}: bad cue timing")
            begin, end = _ms(*timing.groups()[:4]), _ms(*timing.groups()[4:])
            if end < begin:
                raise self._refuse(name, f"line {start + at}: the cue ends before it starts")
            cues += 1
            cue = (f"{_clock(begin)}–{_clock(end)}", lines[at + 1 :])
        if cue and (text := _cue_text(cue[1])):
            yield (BlockKind.PARAGRAPH, text, cue[0])
        if not cues:
            raise self._refuse(name, "it holds no cues")

    def ingest(self, path: Path) -> SourceDocument:
        text = read_utf8(path)
        if "\x00" in text:
            raise self._refuse(path.name, "it holds binary data")
        items = capped(self._items(text, path.name), self.max_units, path.name)
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=file_sha256(path),
            blocks=make_blocks(str(path), items),
        )


class VttIngestor(_TranscriptIngestor):
    format = "vtt"
    extensions = (".vtt",)
    kind = "WebVTT"
    webvtt = True


class SrtIngestor(_TranscriptIngestor):
    format = "srt"
    extensions = (".srt",)
    kind = "SubRip"
    webvtt = False
