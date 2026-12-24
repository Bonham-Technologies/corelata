"""Ready-made transcripts (CRL-151): WebVTT (`.vtt`) and SubRip (`.srt`) captions, read offline with
no model call. Each cue with text is one unit, cues never merged, located by its start and end
(`00:01:12–00:01:15`), to the millisecond where two units of the file would otherwise share a
locator (`00:01:12.000–00:01:15.500`, CRL-296). A file is UTF-8, UTF-16 with a byte-order mark, or
else read as Windows-1252, with a notice (CRL-296). Markup is stripped (tags, VTT timestamps
inside a cue, SubRip's `{\\an8}` codes, character references); a VTT voice tag `<v Speaker>`
becomes a `Speaker: ` prefix. A VTT file's header, NOTE, STYLE and REGION blocks are skipped, cue
settings after a timing are ignored, and a line of only spaces ends a cue only where a new cue
follows it. A file with no
WEBVTT line (VTT), a block with no timing or a bad one, a cue that ends before it starts, binary
data and no cues at all are refused, naming the line."""

import codecs
import html
import io
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from corelata.ingest.base import MAX_UNITS, IngestError, capped, file_sha256, make_blocks, plural
from corelata.ingest.eml import unreadable_notice
from corelata.schema import BlockKind, NoticeCode, SourceDocument, SourceNotice

Times = tuple[int, int]  # a cue's start and end, in milliseconds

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


def _clock(ms: int, millis: bool) -> str:
    s = ms // 1000
    clock = f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"
    return f"{clock}.{ms % 1000:03d}" if millis else clock


def _locator(times: Times, millis: bool = False) -> str:
    return "–".join(_clock(ms, millis) for ms in times)


def _locators(cues: list[Times]) -> list[str]:
    """Each unit's place: its cue's start and end to the second, or to the millisecond for the
    units of one file that would otherwise share a locator (CRL-296). Cues with exactly the same
    times share one."""
    shared = Counter(_locator(times) for times in cues)
    return [_locator(times, millis=shared[_locator(times)] > 1) for times in cues]


def _assumed_notice(count: int) -> SourceNotice:
    verb, pronoun = ("was", "it looks") if count == 1 else ("were", "they look")
    return SourceNotice(
        code=NoticeCode.CHARSET_ASSUMED,
        count=count,
        text=f"{plural(count, 'character')} outside plain ASCII {verb} read as Windows-1252, "
        f"because the file is not UTF-8 (if {pronoun} wrong, re-save the file as UTF-8)",
    )


def _read(path: Path) -> tuple[str, list[SourceNotice]]:
    """The file's text, and what its reader should know of how it was decoded (CRL-296): UTF-16
    when it starts with that byte-order mark, else UTF-8. A file that is neither is UTF-8 with bad
    bytes, shown as replacement marks, when more of its characters are UTF-8 than not (an
    accidental pair, such as Windows-1252's `É…`, does not make it so), else Windows-1252."""
    raw = path.read_bytes()
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        try:
            return raw.decode("utf-16"), []
        except UnicodeDecodeError as e:
            raise IngestError(
                f"{path.name} is not valid UTF-16 (byte {e.start}); re-save it as UTF-8 and retry"
            ) from e
    raw = raw.removeprefix(codecs.BOM_UTF8)
    try:
        return raw.decode("utf-8"), []
    except UnicodeDecodeError:
        pass
    text = raw.decode("utf-8", errors="replace")
    # a replacement mark the file itself holds is a character of it, not a bad byte
    bad = text.count("\ufffd") - raw.count("\ufffd".encode())
    if sum(c > "\x7f" for c in text) - bad > bad:
        return text, [unreadable_notice(bad, "the file is UTF-8 with bytes that are not")]
    text = raw.decode("cp1252", errors="replace")
    notices = []
    if bad := text.count("\ufffd"):  # Windows-1252 leaves five bytes unmapped
        reason = "the file is not UTF-8, and Windows-1252 has no character for it"
        notices.append(unreadable_notice(bad, reason))
    if assumed := sum(c > "\x7f" for c in text) - bad:
        notices.append(_assumed_notice(assumed))
    return text, notices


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

    def _cues(self, text: str, name: str) -> Iterator[tuple[Times, str]]:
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
        cue: tuple[Times, list[str]] | None = None  # the open cue's times and text lines
        cues = 0
        for start, lines, soft in blocks:
            at = 0 if "-->" in lines[0] else 1 if len(lines) > 1 and "-->" in lines[1] else -1
            if at < 0 and soft and cue:
                cue[1].extend(lines)
                continue
            if cue and (text := _cue_text(cue[1])):
                yield cue[0], text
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
            cue = ((begin, end), lines[at + 1 :])
        if cue and (text := _cue_text(cue[1])):
            yield cue[0], text
        if not cues:
            raise self._refuse(name, "it holds no cues")

    def ingest(self, path: Path) -> SourceDocument:
        text, notices = _read(path)
        if "\x00" in text:
            raise self._refuse(path.name, "it holds binary data")
        cues = capped(self._cues(text, path.name), self.max_units, path.name)
        locators = _locators([times for times, _ in cues])
        items = [
            (BlockKind.PARAGRAPH, text, locator)
            for (_, text), locator in zip(cues, locators, strict=True)
        ]
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=file_sha256(path),
            blocks=make_blocks(str(path), items),
            notices=notices,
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
