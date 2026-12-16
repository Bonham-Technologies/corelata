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
(IRM) message is refused, and so is one whose text holds a PGP message."""

import codecs
import email
import hashlib
import io
import struct
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import olefile

from corelata.ingest.base import (
    MAX_UNPACKED_BYTES,
    IngestError,
    error_reason,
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
    _unshown,
    header,
)
from corelata.ingest.html import html_document
from corelata.schema import BlockKind, NoticeCode, SourceDocument, SourceNotice

Item = tuple[BlockKind, str, str | None]

# MAPI property ids (MS-OXPROPS) and the types this reader reads them as.
_SUBJECT = 0x0037
_MESSAGE_CLASS = 0x001A
_BODY = 0x1000
_BODY_HTML = 0x1013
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
_SIGNED_CLASS = "ipm.note.smime.multipartsigned"  # clear-signed: the body is readable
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


class _Ole(olefile.OleFileIO):
    """olefile checks each stream's first sector against a list of every stream seen so far,
    while it reads the directory: quadratic in the entries, so a hostile file of small streams
    holds a worker for hours (1.5 million entries fit in the upload limit). Two entries sharing a
    chain cost nothing here, since each read is checked against the file's size and the shared
    budget (`_Reads`)."""

    def _check_duplicate_stream(self, first_sect: int, minifat: bool = False) -> None:
        return None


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


class _Attachments:
    """The message's attachments, named and never read: an attached file, an attached Outlook
    item, and an inline picture (hidden from the attachment list, or shown from the HTML body by
    its content id), which counts as another part (CRL-182)."""

    def __init__(self) -> None:
        self.names: list[str] = []
        self.attached = 0
        self.other = 0

    def add(self, att: _Object) -> None:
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
        if inline:
            self.other += 1
        else:
            self.attached += 1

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
        if self.other:
            was = "was" if self.other == 1 else "were"
            out.append(
                SourceNotice(
                    code=NoticeCode.PARTS_NOT_READ,
                    count=self.other,
                    text=f"{plural(self.other, 'inline picture')} {was} not read",
                )
            )
        return out

    def unit(self) -> Item | None:
        if not self.names:
            return None
        named = self.names[:MAX_ATTACHMENT_NAMES]
        more = len(self.names) - len(named)
        text = "Attachments (not read): " + "; ".join(named)
        if more:
            text += f"; and {more:,} more"
        return (BlockKind.PARAGRAPH, text, "attachments")


def _refuse_protected(msg: _Object, attachments: list[_Object], name: str) -> None:
    cls = (msg.string(_MESSAGE_CLASS) or "").strip().lower()
    if cls.startswith(_RIGHTS_CLASS) or any(
        (a.string(_ATTACH_LONG_FILENAME) or a.string(_ATTACH_FILENAME) or "").strip().lower()
        == _RIGHTS_ATTACHMENT
        for a in attachments
    ):
        raise IngestError(f"{name} is rights-protected; remove the protection and retry")
    if cls.startswith(_ENCRYPTED_CLASSES) and not cls.startswith(_SIGNED_CLASS):
        raise IngestError(f"{name} is encrypted; decrypt it and retry")


def _body(msg: _Object, name: str) -> tuple[list[Item], set[int]]:
    """The body's units and which of them are hidden: the HTML body's blocks when it has any,
    and the plain-text body's paragraphs it does not carry, hidden; else the plain-text body."""
    plain = msg.string(_BODY) or ""
    html = _html(msg)
    if _is_armoured(plain, False) or (
        html is not None and _is_armoured(html.decode("utf-8", "replace"), True)
    ):
        raise IngestError(f"{name} is encrypted; decrypt it and retry")
    items: list[Item] = []
    hidden: set[int] = set()
    blocks = html_document(html, name, "").blocks if html is not None else []
    if not blocks:
        for n, (kind, text) in enumerate(_plain_items(plain), 1):
            items.append((kind, text, f"para:{n}"))
        return items, hidden
    for n, b in enumerate(blocks, 1):
        if b.provenance.hidden:
            hidden.add(len(items))
        items.append((b.kind, b.text, f"para:{n}"))
    paragraphs = [(k, t, f"plain:{n}") for n, (k, t) in enumerate(_plain_items(plain), 1)]
    if paragraphs:
        extra, _ = _unshown(paragraphs, [t for _, t, _ in items], PLAIN_MATCH_BUDGET_CHARS)
        hidden |= set(range(len(items), len(items) + len(extra)))
        items += extra
    return items, hidden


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

    def ingest(self, path: Path) -> SourceDocument:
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
                _refuse_protected(msg, attachments, path.name)
                items: list[Item] = []
                subject = (msg.string(_SUBJECT) or "").strip()
                if subject:
                    items.append((BlockKind.HEADING, subject, "subject"))
                body, body_hidden = _body(msg, path.name)
                hidden = {i + len(items) for i in body_hidden}
                items += body
                named = _Attachments()
                for att in attachments:
                    named.add(att)
                meta = _hints(msg)
        except OSError as e:  # olefile's own errors (OleFileError) are OSErrors
            raise IngestError(f"{path.name} is not a readable MSG file ({error_reason(e)})") from e
        except RecursionError as e:
            raise IngestError(f"{path.name} is nested too deeply to read") from e
        if not items:  # names of files it does not read are no source's text
            raise IngestError(f"{path.name} contains no usable text")
        unit = named.unit()
        if unit is not None:
            items.append(unit)
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=hashlib.sha256(data).hexdigest(),
            blocks=make_blocks(str(path), items, hidden),
            meta=meta,
            notices=named.notices(),
        )
