"""EML ingestion (CRL-142) with the standard library's email parser. The subject becomes a heading
(locator `subject`) and the body its paragraphs (`para:N`): the plain-text body when the message
has one, else the HTML body, read as an HTML file is, hidden text marked (CRL-137). Attachments
are named in one unit (`attachments`) and never read. `Date` and `From` become the source's date
and origin hints (CRL-96). An encrypted message (S/MIME, PGP) is refused."""

import email
import email.policy
import email.utils
import hashlib
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from corelata.ingest.base import (
    IngestError,
    is_scene_break,
    make_blocks,
    source_meta,
    split_paragraphs,
)
from corelata.ingest.html import html_document
from corelata.schema import BlockKind, SourceDocument

Item = tuple[BlockKind, str, str | None]

_ENCRYPTED_TYPES = frozenset(
    {"multipart/encrypted", "application/pkcs7-mime", "application/x-pkcs7-mime"}
)
_PGP_MESSAGE = "-----BEGIN PGP MESSAGE-----"

# The most of one header the structured parser reads: it parses some address headers in
# quadratic time, so a hostile 100 KB `From` would hold a worker for most of a minute. A hint is
# cut to `HINT_MAX_CHARS` anyway, and no real Content-Type or Content-Disposition comes near it.
HEADER_MAX_CHARS = 4096


class _BoundedPolicy(email.policy.EmailPolicy):
    def header_fetch_parse(self, name: str, value: str) -> Any:
        if len(value) > HEADER_MAX_CHARS:
            value = value[:HEADER_MAX_CHARS]
        return super().header_fetch_parse(name, value)


_POLICY = _BoundedPolicy()

# The most attachments the `attachments` unit names (CRL-177); it counts the rest. A message of
# 100,000 parts would otherwise give one unit of 700,000 characters of file names.
MAX_ATTACHMENT_NAMES = 50


def header(msg: Any, name: str) -> str | None:
    """One header, decoded, or None: the parser fails on some malformed values, and a hint is
    never worth refusing the file over."""
    try:
        value = msg.get(name)
    except Exception:  # the header parser raises several unrelated types for bad values
        return None
    return None if value is None else str(value)


def _date(raw: str | None) -> str | None:
    """The message's date as ISO 8601 in its own time zone, or the header as written."""
    if not raw:
        return None
    try:
        return email.utils.parsedate_to_datetime(raw).date().isoformat()
    except (TypeError, ValueError):
        return raw


def _text(part: EmailMessage) -> str:
    try:
        return part.get_content()
    except LookupError:  # a charset Python does not know: read it as UTF-8
        payload = part.get_payload(decode=True)
        return payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else ""


def _body(msg: EmailMessage, path: Path) -> tuple[list[Item], set[int]]:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return [], set()
    text = _text(part)
    if _PGP_MESSAGE in text:
        raise IngestError(f"{path.name} is encrypted; decrypt it and retry")
    if part.get_content_subtype() == "html":
        doc = html_document(text.encode("utf-8"), str(path), "")
        found = [(b.kind, b.text) for b in doc.blocks]
        hidden = {i for i, b in enumerate(doc.blocks) if b.provenance.hidden}
    else:
        paragraphs = split_paragraphs(text)
        found = [
            (BlockKind.BREAK if is_scene_break(p) else BlockKind.PARAGRAPH, p) for p in paragraphs
        ]
        hidden = set()
    return [(kind, text, f"para:{i}") for i, (kind, text) in enumerate(found, start=1)], hidden


class EmlIngestor:
    format = "eml"
    extensions = (".eml",)

    def ingest(self, path: Path) -> SourceDocument:
        data = path.read_bytes()
        try:
            msg = email.message_from_bytes(data, policy=_POLICY)
            if msg.get_content_type() in _ENCRYPTED_TYPES:
                raise IngestError(f"{path.name} is encrypted; decrypt it and retry")
            body, body_hidden = _body(msg, path)
            attachments = [
                part.get_filename() or "(unnamed)" for part in msg.walk() if part.is_attachment()
            ]
        except RecursionError as e:
            raise IngestError(f"{path.name} is nested too deeply to read") from e
        items: list[Item] = []
        subject = (header(msg, "Subject") or "").strip()
        if subject:
            items.append((BlockKind.HEADING, subject, "subject"))
        hidden = {len(items) + i for i in body_hidden}
        items += body
        if not items:  # names of files it does not read are no source's text
            raise IngestError(f"{path.name} contains no usable text")
        if attachments:
            named = attachments[:MAX_ATTACHMENT_NAMES]
            more = len(attachments) - len(named)
            text = "Attachments (not read): " + "; ".join(named)
            if more:
                text += f"; and {more:,} more"
            items.append((BlockKind.PARAGRAPH, text, "attachments"))
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=hashlib.sha256(data).hexdigest(),
            blocks=make_blocks(str(path), items, hidden),
            meta=source_meta(_date(header(msg, "Date")), header(msg, "From")),
        )
