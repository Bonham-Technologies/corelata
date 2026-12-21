"""An Outlook message's compressed RTF body (`PR_RTF_COMPRESSED`, CRL-258), read when the message
has neither a plain-text nor an HTML body. The stream is decompressed as MS-OXRTFCP says (LZFu,
its CRC checked, or MELA, stored as is), to at most `MAX_RTF_BYTES`. RTF that encapsulates HTML
(`\\fromhtml1`, MS-OXRTFEX) gives back that HTML, for the HTML reader to read with its hidden
text marked; any other RTF (`\\fromtext`, or RTF written as RTF) gives its paragraphs, read
conservatively: text in RTF-only destinations (the font and colour tables, pictures, objects,
headers, footers, footnotes, field instructions, and any `\\*` destination it does not know) is
left out, hidden text (`\\v`, or a font size of zero) is kept apart and marked hidden, and the
characters are decoded in the current font's code page (its `\\cpg`, else its `\\fcharset`, from
the font table, CRL-293), else in the RTF's own (`\\ansicpg`) or the message's; bytes that code
page cannot read are counted, for CRL-229's notice. Reading stops
where the document's own group closes, as an RTF reader stops (CRL-275); what follows is only
looked at for text, which is then reported as not read. Nothing here recurses: groups are a
stack, at most `MAX_GROUP_DEPTH` deep."""

import re
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field

from corelata.ingest.base import UnitCount, is_scene_break
from corelata.schema import BlockKind

# The most bytes a body decompresses to. LZFu writes at most 17 bytes for every 2 it reads, so
# the output is also bounded by 8.5 times the compressed stream, itself bounded by the reader's
# stream budget; this bounds the time the pure-Python decompressor and tokenizer take on a
# hostile file to a few seconds (the units read from it then cost what any reader's do).
MAX_RTF_BYTES = 4 * 1024 * 1024
# The deepest groups nest: Word nests a few dozen deep; each level costs a saved state.
MAX_GROUP_DEPTH = 512

# MS-OXRTFCP 2.1.3.1.1: what the dictionary holds before the first byte is decompressed.
_PREBUF = (
    b"{\\rtf1\\ansi\\mac\\deff0\\deftab720{\\fonttbl;}{\\f0\\fnil \\froman \\fswiss "
    b"\\fmodern \\fscript \\fdecor MS Sans SerifSymbolArialTimes New RomanCourier"
    b"{\\colortbl\\red0\\green0\\blue0\r\n\\par \\pard\\plain\\f0\\fs20\\b\\i\\u\\tab\\tx"
)
_LZFU, _MELA = b"LZFu", b"MELA"


class RtfError(ValueError):
    """The body cannot be read; the message says why."""


def decompress(data: bytes, limit: int = MAX_RTF_BYTES) -> bytes:
    """The RTF an MS-OXRTFCP stream holds. Refused: a header that is cut off, a compression type
    it does not know, a body that does not match its CRC, and one that says it holds more than
    `limit` bytes; the output is never longer than its header says."""
    if len(data) < 16:
        raise RtfError("its header is cut off")
    comp_size, raw_size, kind, crc = struct.unpack_from("<II4sI", data)
    if raw_size > limit:
        raise RtfError(f"it decompresses to more than {limit // (1024 * 1024)} MB")
    if kind == _MELA:  # stored uncompressed
        body = data[16 : 16 + raw_size]
        if len(body) < raw_size:
            raise RtfError("it is cut off")
        return body
    if kind != _LZFU:
        raise RtfError("its compression is of a kind Outlook does not write")
    body = data[16 : 4 + comp_size]
    if comp_size < 12 or len(body) != comp_size - 12:
        raise RtfError("it is cut off")
    if zlib.crc32(body, 0xFFFFFFFF) ^ 0xFFFFFFFF != crc:  # no inversion before or after
        raise RtfError("it does not match its checksum")
    ring = bytearray(_PREBUF.ljust(4096, b"\0"))
    write = len(_PREBUF)
    out = bytearray()
    at, end = 0, len(body)
    while at < end and len(out) < raw_size:
        flags = body[at]
        at += 1
        if not flags and at + 8 <= end and len(out) + 8 <= raw_size:  # eight literal bytes
            chunk = body[at : at + 8]
            at += 8
            out += chunk
            write = _put(ring, write, chunk)
            continue
        for bit in range(8):
            if at >= end or len(out) >= raw_size:
                break
            if not flags >> bit & 1:  # a literal byte
                chunk = body[at : at + 1]
                at += 1
            else:  # a reference to what the dictionary holds
                if at + 1 >= end:
                    raise RtfError("it is cut off")
                ref = body[at] << 8 | body[at + 1]
                at += 2
                offset, length = ref >> 4, min((ref & 0xF) + 2, raw_size - len(out))
                if offset == write:  # the end of the stream
                    return bytes(out)
                chunk = _copied(ring, offset, write, length)
            out += chunk
            write = _put(ring, write, chunk)
    return bytes(out)


def _put(ring: bytearray, write: int, chunk: bytes) -> int:
    """Write `chunk` into the dictionary at `write`, wrapping at its end; gives the next."""
    first = min(len(chunk), 4096 - write)
    ring[write : write + first] = chunk[:first]
    ring[: len(chunk) - first] = chunk[first:]
    return (write + len(chunk)) & 0xFFF


def _copied(ring: bytearray, offset: int, write: int, length: int) -> bytes:
    """The `length` bytes a reference to `offset` copies: a slice when it neither wraps nor
    reads what the copy itself writes, else byte by byte as MS-OXRTFCP copies them."""
    dest_end = write + length
    overlaps = (write < offset + length and offset < dest_end) or offset < dest_end - 4096
    if offset + length <= 4096 and not overlaps:
        return bytes(ring[offset : offset + length])
    copied = bytearray()
    for _ in range(length):
        copied.append(ring[offset])
        ring[write] = ring[offset]
        offset = (offset + 1) & 0xFFF
        write = (write + 1) & 0xFFF
    return bytes(copied)


# A control word and its parameter, a hex byte, a control symbol, a brace, a line end (which
# RTF ignores, so it neither ends a `\*` nor counts as a character a `\uN` skips), or a run
# of text.
_TOKEN = re.compile(
    rb"\\([a-zA-Z]{1,32})(-?[0-9]{1,10})? ?|\\'([0-9a-fA-F]{2})|\\(.)|([{}])|([\r\n]+)"
    rb"|([^\\{}\r\n]+)|\\",
    re.DOTALL,
)

# Destinations whose text is RTF's own, or a part this reader does not read.
_SKIPPED = frozenset(
    b"fonttbl colortbl stylesheet info pict object objdata themedata colorschememapping "
    b"datastore latentstyles listtable listoverridetable rsidtbl generator xmlnstbl mmathPr "
    b"pgdsctbl filetbl revtbl fldinst header headerl headerr headerf footer footerl footerr "
    b"footerf footnote annotation atnid atnauthor bkmkstart bkmkend shpinst shppict "
    b"nonshppict private mhtmltag xe tc ftnsep ftnsepc aftnsep aftnsepc ftncn aftncn listtext "
    b"pntext nonesttables shprslt".split()
)
# Control words that end a paragraph (a table's cells and rows each give one), and those that
# stand for a character.
_BREAKS = frozenset(b"par sect page cell row nestcell nestrow".split())
_CHARACTERS = {
    b"line": "\n",
    b"tab": "\t",
    b"emdash": "\u2014",
    b"endash": "\u2013",
    b"emspace": "\u2003",
    b"enspace": "\u2002",
    b"qmspace": "\u2005",
    b"bullet": "\u2022",
    b"lquote": "\u2018",
    b"rquote": "\u2019",
    b"ldblquote": "\u201c",
    b"rdblquote": "\u201d",
}
_SYMBOLS = {b"~": "\u00a0", b"_": "\u2011", b"-": ""}
# Control symbols that stand for a byte of text, which can be a double-byte character's trail
# byte (CRL-293): read as the text around them is, never apart from it.
_ESCAPED = frozenset((b"{", b"}", b"\\"))

# The largest Windows code page number (CRL-293).
_MAX_CODEPAGE = 65535
# A font's `\fcharset` (the Windows character sets) as the Windows code page it is read in
# (CRL-293). ANSI (0), the default (1), the symbol set (2) and any other read in the document's.
_CHARSET_CODEPAGES = {
    128: 932,  # Shift_JIS
    129: 949,  # Hangul
    130: 1361,  # Johab
    134: 936,  # GB2312, read as GBK
    136: 950,  # Big5
    161: 1253,  # Greek
    162: 1254,  # Turkish
    163: 1258,  # Vietnamese
    177: 1255,  # Hebrew
    178: 1256,  # Arabic
    186: 1257,  # Baltic
    204: 1251,  # Cyrillic
    222: 874,  # Thai
    238: 1250,  # Central European
    255: 437,  # OEM
}


@dataclass
class _State:
    """A group's state, which its inner groups inherit and its end restores."""

    skip: bool = False  # in a destination whose text is not read
    hidden: bool = False  # `\v`
    no_size: bool = False  # `\fs0`
    uc: int = 1  # how many characters follow a `\uN` for readers that do not know it
    rtf_only: bool = False  # `\htmlrtf`: RTF the HTML did not hold
    tag: bool = False  # in an `\*\htmltag` destination: the HTML's own markup
    font: int | None = None  # `\fN`; None for the default font, `\deff`
    fonttbl: bool = False  # in the font table, where `\fN` names the font being described

    def copy(self) -> "_State":
        return _State(
            self.skip,
            self.hidden,
            self.no_size,
            self.uc,
            self.rtf_only,
            self.tag,
            self.font,
            self.fonttbl,
        )


@dataclass
class RtfBody:
    """What the RTF holds: the HTML it encapsulates, or its paragraphs, each with whether it is
    hidden; and whether there is text past the document's closing brace, which is not read."""

    html: str | None = None
    paragraphs: list[tuple[str, bool]] = field(default_factory=list)
    past_end: bool = False
    unreadable: int = 0  # characters its code pages could not read (CRL-229, CRL-293)


class _Reader:
    def __init__(
        self, codec_for: Callable[[int | None], str], codepage: int | None, *, document: bool
    ) -> None:
        self.codec_for = codec_for
        self.codec = codec_for(codepage)
        self.document = document  # reading the document's own group, not what follows it
        self.html = False
        self.chunks: list[str] = []  # the HTML, or the open paragraph's text
        self.chunk_hidden: list[bool] = []
        self.paragraphs: list[tuple[str, bool]] = []
        self.pending = bytearray()  # text bytes not yet decoded, all in one state and code page
        self.pending_hidden = False
        self.pending_codec = self.codec
        self.units: UnitCount | None = None
        self.unreadable = 0  # replacement marks decoding put in place of bytes (CRL-229)
        # CRL-293: the font table's code pages, as codecs, by font number: a font's `\cpg`, and
        # its `\fcharset`; the font it describes; the default font (`\deff`); and each code
        # page's codec, looked up once.
        self.cpgs: dict[int, str] = {}
        self.charsets: dict[int, str | None] = {}
        self.defining: int | None = None
        self.deff: int | None = None
        self._codecs: dict[int, str] = {}

    def codec_named(self, codepage: int) -> str:
        codec = self._codecs.get(codepage)
        if codec is None:
            codec = self._codecs[codepage] = self.codec_for(codepage)
        return codec

    def font_codec(self, state: _State) -> str:
        """The codec of the current font's code page; the document's for a font with none."""
        font = self.deff if state.font is None else state.font
        if font is None:
            return self.codec
        return self.cpgs.get(font) or self.charsets.get(font) or self.codec

    def shown(self, state: _State) -> bool:
        if state.skip:
            return False
        return state.tag or not (self.html and state.rtf_only)

    def text(self, state: _State, raw: bytes) -> None:
        if not self.shown(state) or not raw:
            return
        hidden = state.hidden or state.no_size
        codec = self.font_codec(state)
        if self.pending and (hidden != self.pending_hidden or codec != self.pending_codec):
            self.flush()
        self.pending += raw
        self.pending_hidden = hidden
        self.pending_codec = codec

    def char(self, state: _State, text: str) -> None:
        if not self.shown(state):
            return
        self.flush()
        self.chunks.append(text)
        self.chunk_hidden.append(state.hidden or state.no_size)

    def flush(self) -> None:
        if self.pending:
            try:
                text = self.pending.decode(self.pending_codec)
            except UnicodeDecodeError:  # each byte it cannot read gives one replacement mark
                text = self.pending.decode(self.pending_codec, errors="replace")
                self.unreadable += len(text) - len(
                    self.pending.decode(self.pending_codec, errors="ignore")
                )
            self.chunks.append(text)
            self.chunk_hidden.append(self.pending_hidden)
            self.pending.clear()

    def paragraph(self, state: _State) -> None:
        if self.html:
            self.char(state, "\r\n")
            return
        if not self.shown(state):
            return
        self.flush()
        if not self.chunks:  # an empty paragraph: nothing to join
            return
        for hidden in (False, True):
            text = "".join(
                c for c, h in zip(self.chunks, self.chunk_hidden, strict=True) if h == hidden
            )
            text = " ".join(_whole(text).replace("\x00", "").split())
            if text:
                if self.units is not None:  # refused as soon as it passes the cap (CRL-273)
                    self.units.add(BlockKind.BREAK if is_scene_break(text) else BlockKind.PARAGRAPH)
                self.paragraphs.append((text, hidden))
        self.chunks.clear()
        self.chunk_hidden.clear()

    def blank(self) -> bool:
        """No text has been read yet."""
        return not (self.pending or self.chunks or self.paragraphs)

    def to_html(self) -> None:
        """`\\fromhtml1`, in a header that held no text: what follows is the HTML."""
        self.html = True


def _whole(text: str) -> str:
    """Text with each `\\uN` pair of surrogates joined into its character, and a lone one
    replaced."""
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def read_rtf(
    rtf: bytes,
    codec_for: Callable[[int | None], str],
    codepage: int | None,
    units: UnitCount | None = None,
) -> RtfBody:
    """The HTML an RTF body encapsulates, or its paragraphs, read to where the document's own
    group closes; and whether what follows it holds text. `codec_for` names the codec of a
    Windows code page; `codepage` is the message's, for RTF that names none. `units` counts the
    document's paragraphs as they are read (CRL-273), never the tail's; the HTML is counted where
    it is read."""
    reader = _Reader(codec_for, codepage, document=True)
    reader.units = units
    pos = _read(reader, rtf, 0)
    reader.flush()
    if reader.html:
        body = RtfBody(html=_whole("".join(reader.chunks)), unreadable=reader.unreadable)
    else:
        reader.paragraph(_State())
        body = RtfBody(paragraphs=reader.paragraphs, unreadable=reader.unreadable)
    if pos < len(rtf):  # past the closing brace: looked at only for text, never as a header
        tail = _Reader(codec_for, codepage, document=False)
        try:
            _read(tail, rtf, pos)
        except RtfError:  # nested too deep: still not read, and no reason to refuse the body
            body.past_end = True
            return body
        tail.flush()
        tail.paragraph(_State())
        body.past_end = bool(tail.paragraphs)
    return body


def _read(reader: _Reader, rtf: bytes, pos: int) -> int:
    """Read `rtf` from `pos` into `reader`; gives where it stopped: past the brace that closes
    the document's own group, or, past it (`reader.document` false), at the first paragraph
    with text, else at the end."""
    state = _State()
    stack: list[_State] = []
    star = False  # the last token was `\*`: an unknown destination after it is skipped
    skip_chars = 0  # characters still to skip after a `\uN`
    end = len(rtf)
    while pos < end:
        if not reader.document and reader.paragraphs:
            break
        token = _TOKEN.match(rtf, pos)
        assert token is not None  # every byte starts one of the alternatives
        pos = token.end()
        word, param, hexbyte, symbol, brace, line_end, run = token.groups()
        if line_end is not None:
            continue
        raw = run
        if hexbyte is not None:
            raw = bytes.fromhex(hexbyte.decode())
        elif symbol in _ESCAPED:
            raw = symbol
        if raw is not None:
            if skip_chars:  # a hex byte or an escaped symbol is one character, as a byte of text
                taken = min(skip_chars, len(raw))
                raw, skip_chars = raw[taken:], skip_chars - taken
            reader.text(state, raw)
            star = False
            continue
        skip_chars = 0
        if brace == b"{":
            if len(stack) >= MAX_GROUP_DEPTH:
                raise RtfError(f"its groups nest more than {MAX_GROUP_DEPTH} deep")
            stack.append(state)
            state = state.copy()
        elif brace == b"}":
            reader.flush()
            if stack:
                state = stack.pop()
                if not stack and reader.document:  # the document's own group closed
                    return pos
        elif symbol is not None:
            if symbol == b"*":
                star = True
                continue
            if symbol in (b"\r", b"\n"):
                reader.paragraph(state)
            elif symbol in _SYMBOLS:
                reader.char(state, _SYMBOLS[symbol])
        elif word is not None:
            value = None if param is None else int(param)
            if star and not (word == b"htmltag" and reader.html):
                state.skip = True
            star = False
            pos = _word(reader, state, word, value, rtf, pos, len(stack))
            if word == b"u" and value is not None:
                skip_chars = state.uc
        star = False
    return pos


def _word(
    reader: _Reader, state: _State, word: bytes, value: int | None, rtf: bytes, pos: int, depth: int
) -> int:
    """Apply one control word at group depth `depth`; gives where reading goes on (after
    `\\binN`'s data)."""
    if word in _SKIPPED:
        state.skip = True
        if word == b"fonttbl":
            state.fonttbl = True
            reader.defining = None
    elif word == b"f" and value is not None:
        if state.fonttbl:
            reader.defining = value
        else:
            state.font = value
    elif word in (b"fcharset", b"cpg") and value is not None:
        if state.fonttbl and reader.defining is not None:
            if word == b"cpg":
                # a Windows code page is a 16-bit number: no other value is looked up, so a
                # hostile table costs at most that many lookups of code pages Python does not know
                if 0 < value <= _MAX_CODEPAGE:
                    reader.cpgs[reader.defining] = reader.codec_named(value)
            else:
                codepage = _CHARSET_CODEPAGES.get(value)
                codec = None if codepage is None else reader.codec_named(codepage)
                reader.charsets[reader.defining] = codec
    elif word == b"deff" and value is not None:
        reader.deff = value
    elif word == b"bin":
        return pos + max(value or 0, 0)
    elif word == b"htmltag":
        state.tag = True
    elif word == b"fromhtml":
        # Honoured only in the header (MS-OXRTFEX): in the document's own group (the first
        # top-level one, not one past its closing brace), outside any skipped destination,
        # before any text. Anywhere else it would stop `\v` text being marked hidden, or drop
        # the text before it.
        if (
            value == 1
            and depth == 1
            and reader.document
            and not state.skip
            and not reader.html
            and reader.blank()
        ):
            reader.to_html()
    elif word == b"ansicpg" and value is not None:
        reader.flush()
        reader.codec = reader.codec_for(value)
    elif word == b"htmlrtf":
        reader.flush()
        state.rtf_only = value != 0
    elif word == b"v":
        state.hidden = value != 0
    elif word == b"fs":
        state.no_size = value == 0
    elif word == b"plain":
        state.hidden = state.no_size = False
        state.font = None
    elif word == b"uc" and value is not None:
        state.uc = max(value, 0)
    elif word == b"u" and value is not None:
        reader.char(state, chr(value % 65536))  # the caller skips the `\uc` characters after it
    elif word in _BREAKS:
        reader.paragraph(state)
    elif word in _CHARACTERS:
        reader.char(state, _CHARACTERS[word])
    return pos
