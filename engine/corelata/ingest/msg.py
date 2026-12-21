"""Outlook MSG ingestion (CRL-164) with olefile (BSD-2-Clause), which reads the compound file an
Outlook `.msg` is; the message's properties are read from its streams as MS-OXMSG lays them out.
The rules are the EML ingestor's, and the code it shares is imported from it: the subject becomes
a heading (locator `subject`), the HTML body (`PR_BODY_HTML`), read as an HTML file is, hidden
text marked (CRL-137), the body's paragraphs (`para:N`), and the plain-text body's paragraphs the
HTML does not carry hidden units (`plain:N`, CRL-178); a message with no HTML body is read from its
plain-text body. Attachments are named in one unit (`attachments`) and never read, an attached
Outlook item included; notices count the attached files and the inline pictures apart (CRL-182).
The transport headers' `Date` and `From`, else the submit time and the sender's name and address,
become the source's date and origin hints (CRL-96). An encrypted (S/MIME) or rights-protected
(IRM) message is refused, and so is one whose text holds a PGP message.
CRL-258: a message with neither body is read from its compressed RTF body (`ingest.msg_rtf`); a
signed one (`IPM.Note.SMIME.MultipartSigned`, `IPM.Note.Secure.Sign`) with neither is read from
its signed part, the multipart/signed MIME Outlook keeps as its one attachment, by the EML
reader. A body or a signed part that cannot be read is named in a notice. The directory is read
in a loop, never past an attached item's own streams, and a file whose directory holds more than
`MAX_DIRECTORY_ENTRIES` entries is refused before any of them is loaded. CRL-273: units are
counted as each body is read, and the message is refused as soon as it passes the reader's
`max_units`."""

import codecs
import email
import hashlib
import io
import struct
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import olefile

from corelata.ingest import msg_rtf
from corelata.ingest.base import (
    MAX_UNITS,
    MAX_UNPACKED_BYTES,
    IngestError,
    UnitCount,
    error_reason,
    is_scene_break,
    make_blocks,
    plural,
    source_meta,
)
from corelata.ingest.eml import (
    _POLICY,
    HEADER_MAX_CHARS,
    MAX_ATTACHMENT_NAMES,
    PLAIN_MATCH_BUDGET_CHARS,
    _date,
    _is_armoured,
    _plain_items,
    _Reader,
    _Scope,
    _unshown,
    header,
    unreadable_notice,
)
from corelata.ingest.html import html_document
from corelata.ingest.notices import kinds_notice
from corelata.schema import BlockKind, NoticeCode, SourceDocument, SourceNotice

Item = tuple[BlockKind, str, str | None]

# MAPI property ids (MS-OXPROPS) and the types this reader reads them as.
_SUBJECT = 0x0037
_MESSAGE_CLASS = 0x001A
_BODY = 0x1000
_BODY_HTML = 0x1013
_RTF_COMPRESSED = 0x1009
_TRANSPORT_HEADERS = 0x007D
_CLIENT_SUBMIT_TIME = 0x0039
_DELIVERY_TIME = 0x0E06
_MESSAGE_CODEPAGE = 0x3FFD
_INTERNET_CPID = 0x3FDE
# (name, SMTP address, address) of who the message is from, then of who sent it on their behalf
_FROM = ((0x0042, 0x5D02, 0x0065), (0x0C1A, 0x5D01, 0x0C1F))
_ATTACH_LONG_FILENAME = 0x3707
_ATTACH_FILENAME = 0x3704
_DISPLAY_NAME = 0x3001
_ATTACH_METHOD = 0x3705
_ATTACH_DATA = 0x3701
_ATTACH_MIME_TAG = 0x370E
_ATTACH_CONTENT_ID = 0x3712
_ATTACHMENT_HIDDEN = 0x7FFE
_ATTACH_EMBEDDED_MSG = 5  # an attached Outlook item, in the attachment's 0x3701000D storage

_UNICODE, _STRING8, _BINARY, _OBJECT = 0x001F, 0x001E, 0x0102, 0x000D
_LONG, _BOOLEAN, _SYSTIME = 0x0003, 0x000B, 0x0040

# The fixed-size properties stream's header: 32 bytes on the message, 24 on an attached item,
# 8 on an attachment (MS-OXMSG 2.4.1); each property after it is 16 bytes.
_MESSAGE_HEADER, _EMBEDDED_HEADER, _ATTACHMENT_HEADER = 32, 24, 8
_PROPERTIES = "__properties_version1.0"
_ATTACHMENT_PREFIX = "__attach_version1.0_#"

# A message Outlook cannot show without a key (S/MIME encrypted or opaque-signed; the older
# Exchange security) or without the rights server (IRM): its class, or IRM's one attachment.
_ENCRYPTED_CLASSES = ("ipm.note.smime", "ipm.note.secure")
# Signed, not encrypted: S/MIME clear-signed, and the older Exchange security's signed class.
_SIGNED_CLASSES = ("ipm.note.smime.multipartsigned", "ipm.note.secure.sign")
_SIGNED_MIME = "multipart/signed"
_SIGNED_NAME = "smime.p7m"
_RIGHTS_CLASS = "ipm.note.rpmsg"
_RIGHTS_ATTACHMENT = "message.rpmsg"

# Windows code pages Python names otherwise than `cp<N>`; any other it does not know reads as
# Windows-1252, Outlook's own default.
_CODECS = {65001: "utf-8", 1200: "utf-16-le", 20127: "ascii", 50220: "iso2022-jp", 54936: "gb18030"}


def _codec(codepage: int | None) -> str:
    if codepage is None:
        return "cp1252"
    name = _CODECS.get(codepage)
    if name is None:
        name = f"iso8859-{codepage - 28590}" if 28591 <= codepage <= 28606 else f"cp{codepage}"
    try:
        return codecs.lookup(name).name
    except LookupError:
        return "cp1252"


def _filetime(value: int) -> str | None:
    """A FILETIME (100-nanosecond steps since 1601, UTC) as an ISO 8601 date; None for none."""
    if value <= 0:
        return None
    try:
        return (
            (datetime(1601, 1, 1, tzinfo=UTC) + timedelta(microseconds=value // 10))
            .date()
            .isoformat()
        )
    except OverflowError:  # past the year 9999: no date anyone wrote
        return None


class _Reads:
    """What the reader may still read of the file's streams. olefile reads a stream whole, as
    many sectors as its size says, and only logs a sector chain that loops: a stream that says it
    is larger than the file is refused, else a hostile size of 4 GB would be read into memory to
    the end. Many streams over one looping chain could each read up to the whole file, so all of
    them together may read four times the file, at most `MAX_UNPACKED_BYTES`: a real message's
    streams hold its bytes once, and none is read more than twice."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.left = min(4 * size, MAX_UNPACKED_BYTES)

    def take(self, entry: Any) -> None:
        if entry.size > self.size:
            raise OSError(f"stream {entry.name!r} is larger than the file")
        if entry.size > self.left:
            raise OSError("its streams hold more than the file")
        self.left -= entry.size


# The most entries the directory may hold (CRL-258). olefile keeps an object of about 1.2 KB for
# each entry it loads, so 1.5 million entries, which fit in the upload limit, would take about
# 1.8 GB; this bounds them to about 120 MB, as `_Reads` bounds the streams. A real message holds
# a few dozen entries for itself and each attachment, a few thousand with hundreds of attachments.
MAX_DIRECTORY_ENTRIES = 100_000
# How deep in the storages the directory is loaded: the message (0), an attachment (1), an
# attached Outlook item (2) and the streams of each. The reader never reads deeper, so an
# attached item's own attachments are not loaded, however deep a chain of them nests (CRL-258).
_LOADED_DEPTH = 3


class _Ole(olefile.OleFileIO):
    """olefile checks each stream's first sector against a list of every stream seen so far,
    while it reads the directory: quadratic in the entries, so a hostile file of small streams
    holds a worker for hours (1.5 million entries fit in the upload limit). Two entries sharing a
    chain cost nothing here, since each read is checked against the file's size and the shared
    budget (`_Reads`). The directory is loaded as olefile loads it, with its checks, but bounded
    (`loaddirectory`)."""

    def _check_duplicate_stream(self, first_sect: int, minifat: bool = False) -> None:
        return None

    def loaddirectory(self, sect: int) -> None:
        """olefile's, but a directory of more than `MAX_DIRECTORY_ENTRIES` entries is refused
        from the length of its sector chain, before any entry is loaded, and the tree of
        storages is walked in a loop, to `_LOADED_DEPTH`: olefile walks it recursively, so a
        chain of a few hundred attached messages, a file of a few hundred kilobytes, ran out of
        stack at a depth that depends on the caller's."""
        per_sector = self.sectorsize // 128
        sectors, at = 0, sect
        for _ in range(min(len(self.fat), MAX_DIRECTORY_ENTRIES // per_sector + 1)):
            if at == olefile.ENDOFCHAIN or not 0 <= at < len(self.fat):
                break
            sectors += 1
            at = self.fat[at]
        if sectors * per_sector > MAX_DIRECTORY_ENTRIES:
            raise OSError(f"its directory holds more than {MAX_DIRECTORY_ENTRIES:,} entries")
        self.directory_fp = self._open(sect, force_FAT=True)
        self.direntries = [None] * (self.directory_fp.size // 128)
        self.root = self._load_direntry(0)
        self._build_tree()

    def _build_tree(self) -> None:
        """olefile's `build_storage_tree` from the root, in a loop: each storage's children in
        the order of their red-black tree, each entry once, then each child's own; a storage
        deeper than `_LOADED_DEPTH` keeps no children."""
        tasks: list[tuple[str, Any, Any, int]] = [("storage", self.root, None, 0)]
        while tasks:
            task, entry, child, depth = tasks.pop()
            if task == "storage":
                if entry.sid_child != olefile.NOSTREAM and depth < _LOADED_DEPTH:
                    tasks.append(("sort", entry, None, depth))
                    tasks.append(("kid", entry, entry.sid_child, depth))
            elif task == "sort":
                entry.kids.sort()
            elif task == "append":
                name = child.name.lower()
                if name in entry.kids_dict:
                    self._raise_defect(
                        olefile.DEFECT_INCORRECT, "Duplicate filename in OLE storage"
                    )
                entry.kids.append(child)
                entry.kids_dict[name] = child
            elif child != olefile.NOSTREAM:  # "kid": the tree node `child` of storage `entry`
                if not 0 <= child < len(self.direntries):
                    self._raise_defect(olefile.DEFECT_INCORRECT, "OLE DirEntry index out of range")
                    continue
                kid = self._load_direntry(child)
                if kid.used:
                    self._raise_defect(
                        olefile.DEFECT_INCORRECT, "OLE Entry referenced more than once"
                    )
                    continue
                kid.used = True
                tasks.append(("storage", kid, None, depth + 1))
                tasks.append(("kid", entry, kid.sid_right, depth))
                tasks.append(("append", entry, kid, depth))
                tasks.append(("kid", entry, kid.sid_left, depth))


class _Object:
    """One property object of the file, the message or one of its attachments: its storage's
    streams by name and its fixed-size properties by tag."""

    def __init__(
        self, ole: Any, reads: _Reads, entry: Any, header_size: int, codepage: int | None
    ) -> None:
        self.ole = ole
        self.reads = reads
        kids = entry.kids
        self.streams = {k.name.lower(): k for k in kids if k.entry_type == olefile.STGTY_STREAM}
        self.storages = {k.name.lower(): k for k in kids if k.entry_type == olefile.STGTY_STORAGE}
        self.fixed: dict[int, bytes] = {}
        data = self._read(_PROPERTIES) or b""
        for offset in range(header_size, len(data) - 15, 16):
            (tag,) = struct.unpack_from("<I", data, offset)
            self.fixed[tag] = data[offset + 8 : offset + 16]
        own = self.long(_MESSAGE_CODEPAGE)
        self.codepage = own if own is not None else self.long(_INTERNET_CPID, codepage)

    def _read(self, name: str) -> bytes | None:
        found = self.streams.get(name.lower())
        if found is None:
            return None
        self.reads.take(found)
        # By its entry, not by name: openstream finds the first name that matches without regard
        # to case, which may be another entry than the one checked, and scans the storage for it.
        return self.ole._open(found.isectStart, found.size).read()

    def _stream(self, prop: int, kind: int) -> bytes | None:
        return self._read(f"__substg1.0_{prop:04X}{kind:04X}")

    def string(self, prop: int) -> str | None:
        """A string property, Unicode or in the message's code page; None when it is absent."""
        raw = self._stream(prop, _UNICODE)
        if raw is not None:
            text = raw.decode("utf-16-le", errors="replace")
        else:
            raw = self._stream(prop, _STRING8)
            if raw is None:
                return None
            text = raw.decode(_codec(self.codepage), errors="replace")
        return text.rstrip("\x00")

    def binary(self, prop: int) -> bytes | None:
        return self._stream(prop, _BINARY)

    def long(self, prop: int, default: int | None = None) -> int | None:
        value = self.fixed.get(prop << 16 | _LONG)
        return default if value is None else struct.unpack_from("<i", value)[0]

    def flag(self, prop: int) -> bool:
        value = self.fixed.get(prop << 16 | _BOOLEAN)
        return value is not None and value[:2] != b"\x00\x00"

    def time(self, prop: int) -> str | None:
        value = self.fixed.get(prop << 16 | _SYSTIME)
        return None if value is None else _filetime(struct.unpack_from("<q", value)[0])

    def embedded(self) -> "_Object | None":
        """An attached Outlook item's own message object."""
        name = f"__substg1.0_{0x3701:04X}{_OBJECT:04X}".lower()
        entry = self.storages.get(name)
        if entry is None:
            return None
        return _Object(self.ole, self.reads, entry, _EMBEDDED_HEADER, self.codepage)


def _sender(msg: _Object) -> str | None:
    """Who the message is from, as `Name <address>`: an Exchange address (`/O=...`) is no
    address a reader can use, so only its name is kept."""
    for name_prop, smtp_prop, address_prop in _FROM:
        name = (msg.string(name_prop) or "").strip()
        address = (msg.string(smtp_prop) or msg.string(address_prop) or "").strip()
        if "@" not in address:
            address = ""
        if name and address and name != address:
            return f"{name} <{address}>"
        if name or address:
            return name or address
    return None


def _html(msg: _Object) -> bytes | None:
    """The HTML body as bytes the HTML reader takes: UTF-8 as it is or decoded from the message's
    internet code page, else as stored, for lxml to read by its declared charset."""
    raw = msg.binary(_BODY_HTML)
    if raw is None:
        text = msg.string(_BODY_HTML)
        return None if text is None else text.encode("utf-8")
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        codepage = msg.long(_INTERNET_CPID, msg.codepage)
        if codepage is not None:
            return raw.decode(_codec(codepage), errors="replace").encode("utf-8")
    return raw


# The parts that are not read and are not attached files, in the order a notice names them: an
# inline picture (CRL-182), and (CRL-258) an RTF body or a signed part that could not be read,
# and the pictures and other parts of a signed message that has been read; and (CRL-275) text
# past the RTF body's closing brace.
_PAST_END = "part of the RTF body past its end"
_PART_KINDS = (
    ("inline picture", "inline pictures"),
    ("RTF body", "RTF bodies"),
    (_PAST_END, "parts of the RTF body past its end"),
    ("signed part", "signed parts"),
    ("other part of the signed message", "other parts of the signed message"),
)


class _Attachments:
    """The message's attachments, named and never read: an attached file, an attached Outlook
    item, and an inline picture (hidden from the attachment list, or shown from the HTML body by
    its content id), which counts as another part (CRL-182); a signed part that could not be
    read, and the parts of one that was (CRL-258)."""

    def __init__(self) -> None:
        self.names: list[str] = []
        self.attached = 0
        self.parts: Counter[str] = Counter()
        self.unreadable: list[SourceNotice] = []  # CRL-229's notice for the body that was read

    def add(self, att: _Object, *, signed: bool = False) -> None:
        name = (
            att.string(_ATTACH_LONG_FILENAME)
            or att.string(_ATTACH_FILENAME)
            or att.string(_DISPLAY_NAME)
        )
        if not name and att.long(_ATTACH_METHOD) == _ATTACH_EMBEDDED_MSG:
            item = att.embedded()
            subject = ((item.string(_SUBJECT) if item else None) or "").strip()
            name = f'attached message "{subject}"' if subject else "attached message"
        # cut as an EML's is, whose header parser reads no further (CRL-177)
        self.names.append((name or "(unnamed)")[:HEADER_MAX_CHARS])
        mime = (att.string(_ATTACH_MIME_TAG) or "").strip().lower()
        inline = att.flag(_ATTACHMENT_HIDDEN) or (
            bool(att.string(_ATTACH_CONTENT_ID)) and mime.startswith("image/")
        )
        if signed:
            self.parts["signed part"] += 1
        elif inline:
            self.parts["inline picture"] += 1
        else:
            self.attached += 1

    def signed(self, reader: _Reader) -> None:
        """What the EML reader left unread of the signed part it read: its attached files, its
        other parts, and its characters no charset could read (CRL-229)."""
        self.names += reader.names
        self.attached += reader.attached
        self.parts["other part of the signed message"] += reader.other
        self.unreadable = [
            n for n in reader.notices() if n.code == NoticeCode.UNREADABLE_CHARACTERS
        ]

    def notices(self) -> list[SourceNotice]:
        out = []
        if self.attached:
            was = "was" if self.attached == 1 else "were"
            out.append(
                SourceNotice(
                    code=NoticeCode.ATTACHMENTS_NOT_READ,
                    count=self.attached,
                    text=f"{plural(self.attached, 'attachment')} {was} not read",
                )
            )
        found = [(n, one, many) for one, many in _PART_KINDS if (n := self.parts[one])]
        if len(found) == 1:  # one kind: named alone, as "2 inline pictures were not read"
            n, one, many = found[0]
            was = "was" if n == 1 else "were"
            text = f"{plural(n, one, many)} {was} not read"
            out.append(SourceNotice(code=NoticeCode.PARTS_NOT_READ, count=n, text=text))
        else:
            out += kinds_notice(
                NoticeCode.PARTS_NOT_READ, ("part", "parts"), _PART_KINDS, self.parts
            )
        return out + self.unreadable

    def unit(self) -> Item | None:
        if not self.names:
            return None
        named = self.names[:MAX_ATTACHMENT_NAMES]
        more = len(self.names) - len(named)
        text = "Attachments (not read): " + "; ".join(named)
        if more:
            text += f"; and {more:,} more"
        return (BlockKind.PARAGRAPH, text, "attachments")


def _refuse_protected(cls: str, attachments: list[_Object], name: str) -> None:
    if cls.startswith(_RIGHTS_CLASS) or any(
        (a.string(_ATTACH_LONG_FILENAME) or a.string(_ATTACH_FILENAME) or "").strip().lower()
        == _RIGHTS_ATTACHMENT
        for a in attachments
    ):
        raise IngestError(f"{name} is rights-protected; remove the protection and retry")
    if cls.startswith(_ENCRYPTED_CLASSES) and not cls.startswith(_SIGNED_CLASSES):
        raise IngestError(f"{name} is encrypted; decrypt it and retry")


def _body(msg: _Object, name: str, units: UnitCount) -> tuple[list[Item], set[int]]:
    """The body's units and which of them are hidden: the HTML body's blocks when it has any,
    and the plain-text body's paragraphs it does not carry, hidden; else the plain-text body.
    `units` counts them as they are built (CRL-273)."""
    plain = msg.string(_BODY) or ""
    html = _html(msg)
    if _is_armoured(plain, False) or (
        html is not None and _is_armoured(html.decode("utf-8", "replace"), True)
    ):
        raise IngestError(f"{name} is encrypted; decrypt it and retry")
    items: list[Item] = []
    hidden: set[int] = set()
    blocks = html_document(html, name, "", units=units).blocks if html is not None else []
    if not blocks:
        for n, (kind, text) in enumerate(_plain_items(plain), 1):
            units.add(kind)
            items.append((kind, text, f"para:{n}"))
        return items, hidden
    for n, b in enumerate(blocks, 1):
        if b.provenance.hidden:
            hidden.add(len(items))
        items.append((b.kind, b.text, f"para:{n}"))
    paragraphs = [(k, t, f"plain:{n}") for n, (k, t) in enumerate(_plain_items(plain), 1)]
    if paragraphs:
        extra, _ = _unshown(paragraphs, [t for _, t, _ in items], PLAIN_MATCH_BUDGET_CHARS)
        for kind, _, _ in extra:
            units.add(kind)
        hidden |= set(range(len(items), len(items) + len(extra)))
        items += extra
    return items, hidden


def _rtf_body(
    msg: _Object, name: str, units: UnitCount
) -> tuple[list[Item], set[int], bool, int] | None:
    """The compressed RTF body's units and which of them are hidden (CRL-258): the HTML it
    encapsulates, read as the HTML body is, or its paragraphs; whether there is text past its
    closing brace, which is not read (CRL-275); and how many of its characters could not be read
    (CRL-293). No units when there is no RTF body, and None when there is one that cannot be
    read."""
    raw = msg.binary(_RTF_COMPRESSED)
    if raw is None:
        return [], set(), False, 0
    counted = units.count
    try:
        rtf = msg_rtf.read_rtf(msg_rtf.decompress(raw), _codec, msg.codepage, units)
    except msg_rtf.RtfError:
        units.count = counted  # the paragraphs read before it failed are no units (CRL-273)
        return None
    items: list[Item] = []
    hidden: set[int] = set()
    if rtf.html is not None:
        if _is_armoured(rtf.html, True):
            raise IngestError(f"{name} is encrypted; decrypt it and retry")
        doc = html_document(rtf.html.encode("utf-8"), name, "", units=units)
        for n, b in enumerate(doc.blocks, 1):
            if b.provenance.hidden:
                hidden.add(len(items))
            items.append((b.kind, b.text, f"para:{n}"))
        # the marks the reader sees, not the markup's, as the EML reader counts them (CRL-229)
        unreadable = sum(t.count("\ufffd") for _, t, _ in items) if rtf.unreadable else 0
        return items, hidden, rtf.past_end, unreadable
    if _is_armoured("\n".join(text for text, _ in rtf.paragraphs), False):
        raise IngestError(f"{name} is encrypted; decrypt it and retry")
    for n, (text, is_hidden) in enumerate(rtf.paragraphs, 1):
        if is_hidden:
            hidden.add(len(items))
        kind = BlockKind.BREAK if is_scene_break(text) else BlockKind.PARAGRAPH
        items.append((kind, text, f"para:{n}"))
    return items, hidden, rtf.past_end, rtf.unreadable


def _signed_part(attachments: list[_Object]) -> _Object | None:
    """The attachment a signed message keeps its signed MIME in (MS-OXOSMIME): typed
    multipart/signed, or named smime.p7m."""
    for att in attachments:
        mime = (att.string(_ATTACH_MIME_TAG) or "").strip().lower()
        filename = att.string(_ATTACH_LONG_FILENAME) or att.string(_ATTACH_FILENAME) or ""
        if mime == _SIGNED_MIME or filename.strip().lower() == _SIGNED_NAME:
            return att
    return None


def _read_signed(att: _Object, path: Path, units: UnitCount) -> _Reader | None:
    """The signed part read by the EML reader, as an .eml file of the same MIME would be: the
    signed content as a mail client shows it, and its attached files (a signature sent as an
    attachment among them) named; None when it is no multipart/signed MIME (an opaque
    signature, or no data) or holds nothing to read."""
    data = att.binary(_ATTACH_DATA)
    if not data:
        return None
    mime = email.message_from_bytes(data, policy=_POLICY)
    if mime.get_content_type() != _SIGNED_MIME or not mime.is_multipart():
        return None
    reader = _Reader(path, units)
    reader.message(mime, _Scope("", 0))
    reader.unnamed_attachments(mime)
    return reader if reader.items or reader.names else None


def _read_body(
    msg: _Object,
    cls: str,
    attachments: list[_Object],
    path: Path,
    named: _Attachments,
    units: UnitCount,
) -> tuple[list[Item], set[int], list[str]]:
    """The body's units and which of them are hidden, and what could not be read of it: the
    HTML and plain-text bodies; else, for a signed message, its signed part (CRL-258); else the
    compressed RTF body. Names the attachments in `named`, but not a signed part that was read,
    whose own attachments are named in its place. `units` counts the units as they are built
    (CRL-273): only a body that gave none is passed over for the next."""
    items, hidden = _body(msg, path.name, units)
    unread: list[str] = []
    signed = reader = None
    if not items and cls.startswith(_SIGNED_CLASSES):
        signed = _signed_part(attachments)
        reader = _read_signed(signed, path, units) if signed is not None else None
        if reader is not None:
            items, hidden = reader.items, reader.hidden
            named.signed(reader)
        elif signed is not None:
            unread.append("its signed part")
    for att in attachments:
        if att is not signed or reader is None:
            named.add(att, signed=att is signed)
    if not items:
        rtf = _rtf_body(msg, path.name, units)
        if rtf is None:
            named.parts["RTF body"] += 1
            unread.append("its RTF body")
        else:
            items, hidden, past_end, unreadable = rtf
            named.parts[_PAST_END] += past_end
            if unreadable:
                named.unreadable = [unreadable_notice(unreadable)]
    return items, hidden, unread


def _hints(msg: _Object) -> dict[str, str]:
    """`Date` and `From` from the transport headers, as an EML file's; else the submit (or
    delivery) time and the sender's name and address."""
    date = origin = None
    headers = msg.string(_TRANSPORT_HEADERS)
    if headers and headers.strip():
        parsed = email.message_from_string(headers, policy=_POLICY)
        date, origin = _date(header(parsed, "Date")), header(parsed, "From")
    date = date or msg.time(_CLIENT_SUBMIT_TIME) or msg.time(_DELIVERY_TIME)
    return source_meta(date, origin or _sender(msg))


class MsgIngestor:
    format = "msg"
    extensions = (".msg",)

    def __init__(self, max_units: int = MAX_UNITS) -> None:
        self.max_units = max_units  # read no further (CRL-273)

    def ingest(self, path: Path) -> SourceDocument:
        units = UnitCount(path.name, self.max_units)
        data = path.read_bytes()
        if not data.startswith(olefile.MAGIC):
            raise IngestError(f"{path.name} is not an Outlook message (no compound-file header)")
        # olefile takes the header on trust. A sector shift of 65,535 fails it with an unrelated
        # error: MS-CFB allows 512- or 4,096-byte sectors and 64-byte mini sectors. A FAT or DIFAT
        # sector count past what the file holds walks a looping DIFAT chain while the FAT grows
        # without end, and a mini FAT count reads a looping chain to the count. A real file's FAT
        # covers its own sectors and no more.
        bad = f"{path.name} is not a readable MSG file (bad compound-file header)"
        if len(data) < 512 or struct.unpack_from("<HH", data, 30) not in ((9, 6), (12, 6)):
            raise IngestError(bad)
        sector = 1 << struct.unpack_from("<H", data, 30)[0]
        sectors = len(data) // sector
        fat, mini_fat, difat = (struct.unpack_from("<I", data, at)[0] for at in (44, 64, 72))
        if fat > sectors // (sector // 4) + 1 or mini_fat > sectors or difat > sectors:
            raise IngestError(bad)
        try:
            with _Ole(io.BytesIO(data)) as ole:
                reads = _Reads(len(data))
                reads.take(ole.root)  # the mini stream, which olefile reads whole
                msg = _Object(ole, reads, ole.root, _MESSAGE_HEADER, None)
                attachments = [
                    _Object(ole, reads, entry, _ATTACHMENT_HEADER, msg.codepage)
                    for key, entry in sorted(msg.storages.items())
                    if key.startswith(_ATTACHMENT_PREFIX)
                ]
                cls = (msg.string(_MESSAGE_CLASS) or "").strip().lower()
                _refuse_protected(cls, attachments, path.name)
                items: list[Item] = []
                subject = (msg.string(_SUBJECT) or "").strip()
                if subject:
                    units.add(BlockKind.HEADING)
                    items.append((BlockKind.HEADING, subject, "subject"))
                named = _Attachments()
                body, body_hidden, unread = _read_body(msg, cls, attachments, path, named, units)
                hidden = {i + len(items) for i in body_hidden}
                items += body
                meta = _hints(msg)
        except OSError as e:  # olefile's own errors (OleFileError) are OSErrors
            raise IngestError(f"{path.name} is not a readable MSG file ({error_reason(e)})") from e
        except RecursionError as e:
            raise IngestError(f"{path.name} is nested too deeply to read") from e
        if not items:  # names of files it does not read are no source's text
            reason = f": {' and '.join(unread)} could not be read" if unread else ""
            raise IngestError(f"{path.name} contains no usable text{reason}")
        unit = named.unit()
        if unit is not None:
            units.add(unit[0])
            items.append(unit)
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=hashlib.sha256(data).hexdigest(),
            blocks=make_blocks(str(path), items, hidden),
            meta=meta,
            notices=named.notices(),
        )
