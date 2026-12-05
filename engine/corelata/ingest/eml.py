"""EML ingestion (CRL-142) with the standard library's email parser. The subject becomes a heading
(locator `subject`) and the body its paragraphs (`para:N`): the HTML body, read as an HTML file
is, hidden text marked (CRL-137), when it is the only body or an alternative of the plain-text one,
else the plain-text body. Mail clients show the HTML alternative, so a plain-text alternative's
paragraphs that the HTML does not carry are kept as hidden units (`plain:N`, CRL-178): the trace
keeps them and no model reads them. Attachments are named in one unit (`attachments`) and never
read. `Date` and `From` become the source's date
and origin hints (CRL-96). An encrypted message (S/MIME, PGP) is refused."""

import email
import email.policy
import email.utils
import hashlib
import re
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


# How many characters the plain-text alternative's paragraphs may scan of the HTML body's text in
# all, looking for the paragraphs the HTML does not repeat block for block. A paragraph left
# unchecked once it is spent is kept as hidden, which costs nothing but a trace unit.
PLAIN_MATCH_BUDGET_CHARS = 20_000_000


# What a plain-text alternative adds to the HTML's text when a mail client writes it: a link's
# address after its words, quote markers and bullets at the start of a line.
_URL_RE = re.compile(r"[<\[(]?(?:https?|mailto):\S+?[>\])]?(?=\s|$)")
_LINE_MARK_RE = re.compile(r"^[ \t]*(?:>[> \t]*|[*\-\u2022][ \t]+)", re.MULTILINE)


def _flat(text: str) -> str:
    """Text as it is compared across the two parts: links' addresses, quote markers, bullets and
    the differences in whitespace left out."""
    return " ".join(_URL_RE.sub(" ", _LINE_MARK_RE.sub("", text)).split())


def _part_text(part: EmailMessage, path: Path) -> str:
    text = _text(part)
    if _PGP_MESSAGE in text:
        raise IngestError(f"{path.name} is encrypted; decrypt it and retry")
    return text


def _plain_items(text: str) -> list[tuple[BlockKind, str]]:
    return [
        (BlockKind.BREAK if is_scene_break(p) else BlockKind.PARAGRAPH, p)
        for p in split_paragraphs(text)
    ]


def _unshown(plain: list[tuple[BlockKind, str]], shown: list[str]) -> list[Item]:
    """The plain-text paragraphs whose text the HTML body does not carry, whitespace aside, each
    located by its place in the plain text: a paragraph is carried when it is one of the HTML's
    blocks or a run of text within them."""
    blocks = {_flat(t) for t in shown}
    whole = " ".join(_flat(t) for t in shown)
    budget = PLAIN_MATCH_BUDGET_CHARS
    out = []
    for number, (kind, text) in enumerate(plain, start=1):
        flat = _flat(text)
        if not flat:  # nothing but addresses and markers: nothing the HTML can be said to carry
            out.append((kind, text, f"plain:{number}"))
            continue
        if flat in blocks:
            continue
        if budget >= len(whole):
            budget -= len(whole)
            if flat in whole:
                continue
        out.append((kind, text, f"plain:{number}"))
    return out


def _html_alternative(msg: EmailMessage, plain: EmailMessage) -> EmailMessage | None:
    """The HTML version of the plain-text body, if it has one: the HTML in another branch of the
    innermost multipart/alternative that holds the plain part and has one (often inside a
    multipart/related with its images), the last such branch, as a mail client prefers. That is
    what the reader saw in its place."""
    found = None
    for part in msg.walk():
        if part.get_content_type() != "multipart/alternative":
            continue
        branches = list(part.iter_parts())
        if not any(any(p is plain for p in b.walk()) for b in branches):
            continue
        inner = None
        for branch in branches:
            if any(p is plain for p in branch.walk()):
                continue
            html = branch.get_body(preferencelist=("html",))
            if html is not None:
                inner = html
        if inner is not None:  # an inner alternative with HTML wins over an outer one
            found = inner
    return found


def _body(msg: EmailMessage, path: Path) -> tuple[list[Item], set[int]]:
    plain = msg.get_body(preferencelist=("plain",))
    if plain is None:
        html = msg.get_body(preferencelist=("html",))
    else:
        html = _html_alternative(msg, plain)
    if html is None:
        if plain is None:
            return [], set()
        found = _plain_items(_part_text(plain, path))
        return [(kind, text, f"para:{i}") for i, (kind, text) in enumerate(found, start=1)], set()
    doc = html_document(_part_text(html, path).encode("utf-8"), str(path), "")
    items: list[Item] = [(b.kind, b.text, f"para:{i}") for i, b in enumerate(doc.blocks, start=1)]
    hidden = {i for i, b in enumerate(doc.blocks) if b.provenance.hidden}
    if plain is not None:
        extra = _unshown(_plain_items(_part_text(plain, path)), [b.text for b in doc.blocks])
        hidden |= set(range(len(items), len(items) + len(extra)))
        items += extra
    return items, hidden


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
