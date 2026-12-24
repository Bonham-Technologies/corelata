"""EML ingestion (CRL-142) with the standard library's email parser. The subject becomes a heading
(locator `subject`) and the body its paragraphs (`para:N`): the HTML body, read as an HTML file
is, hidden text marked (CRL-137), when it is the only body or an alternative of the plain-text one,
else the plain-text body. Mail clients show the HTML alternative, so a plain-text alternative's
paragraphs that the HTML does not carry are kept as hidden units (`plain:N`, CRL-178): the trace
keeps them and no model reads them. A message in parts is read part by part as a client shows
it (CRL-179): every inline text part in order, its paragraphs numbered through the body, and an
inline forwarded message with its own subject, sender and date, located under `forwarded:N/`.
Attachments, pictures (inline ones, and those beside a multipart/related's root) and other parts
with nothing to read are named in one unit (`attachments`) and never read; notices count the
attachments and the other parts apart (CRL-182), and the characters no charset could read
(CRL-229). `Date` and `From` become the source's date and origin hints (CRL-96). An encrypted
message (S/MIME, PGP) is refused; a message that only quotes the PGP armour line is read
(CRL-192). Units are counted as they are built, and the message is refused as soon as it passes
the reader's `max_units` (CRL-273)."""

import codecs
import email
import email.policy
import email.utils
import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from email.message import EmailMessage
from html import unescape
from pathlib import Path
from typing import Any

from corelata.ingest.base import (
    MAX_UNITS,
    IngestError,
    UnitCount,
    is_scene_break,
    iter_paragraphs,
    make_blocks,
    plural,
    source_meta,
)
from corelata.ingest.html import html_document
from corelata.schema import BlockKind, NoticeCode, SourceDocument, SourceNotice

Item = tuple[BlockKind, str, str | None]

_ENCRYPTED_TYPES = frozenset(
    {"multipart/encrypted", "application/pkcs7-mime", "application/x-pkcs7-mime"}
)
# A text part is an encrypted message when it is essentially armoured blocks (CRL-192): fewer than
# this many non-whitespace characters (a greeting, a reply's attribution line, a signature) lie
# outside its blocks, or it starts with a block that has no END line. A report that only quotes
# the armour line is read normally. An armour line stands on a line of its own, after any quote
# markers.
PGP_OTHER_TEXT_MAX_CHARS = 200
_PGP_LINE_RE = re.compile(
    r"^[^\S\n]*(?:>[^\S\n]*)*-----(BEGIN|END) PGP MESSAGE-----[^\S\n]*$", re.MULTILINE
)
_TAG_RE = re.compile(r"<[^<>]*>")  # no `<` inside: a run of `<` with no `>` is scanned once
# Characters that show nothing and are not whitespace: a byte-order mark, the zero-width space,
# joiners and word joiner. They are left out before the check, or a body that opens with a
# byte-order mark hides its BEGIN line.
_INVISIBLE = dict.fromkeys(map(ord, "\ufeff\u200b\u200c\u200d\u2060"))
# HTML elements whose text is never shown (the reader skips them too, `corelata.ingest.html`): in
# the check, only the armour lines inside them are kept, so a stylesheet is not other text. An
# element with no end tag runs to the end of the part. The opening tag cannot hold a `<`, and each
# end tag is searched for once from where its element starts, so the scan is linear.
_UNSHOWN_OPEN_RE = re.compile(
    r"<(script|style|title|template|noscript)(?![^\s/>])[^<>]*>", re.IGNORECASE
)
_UNSHOWN_CLOSE_RE = {
    name: re.compile(rf"</{name}(?![^\s/>])[^<>]*>", re.IGNORECASE)
    for name in ("script", "style", "title", "template", "noscript")
}

# What a file must be to be read as a message (CRL-193): the first line is a header (a field name,
# then a colon), after an optional mbox "From " line. The container formats that are not messages
# are named, so the refusal says what the file probably is.
_OLE_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
_ZIP_MAGIC = b"PK\x03\x04"
_UTF16_BOMS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)
# The parser's own test for a header line: no space before the colon, or it reads the whole file as
# the body, headers included.
_HEADER_LINE_RE = re.compile(rb"[\x21-\x39\x3b-\x7e]+:")
_MBOX_LINE_RE = re.compile(rb"From \S[^\r\n]*\r?\n")


def _sniff(path: Path, data: bytes) -> bytes:
    """The message's bytes, or a refusal when the file is not a message (CRL-193). A UTF-16 file
    with a byte-order mark is decoded to UTF-8; a UTF-8 byte-order mark and blank lines or spaces
    before the first header are dropped, or the parser reads the headers as body text; an empty
    file is left for the empty-text refusal."""
    name = path.name
    if data.startswith(_OLE_MAGIC):
        raise IngestError(
            f"{name} looks like an Outlook .msg file, not an email saved as .eml; "
            "save the message as .eml and retry"
        )
    if data.startswith(_ZIP_MAGIC):
        raise IngestError(
            f"{name} looks like a Word, Excel or other zip-based file, not an email saved as "
            ".eml; check the file and retry"
        )
    if data.startswith(_UTF16_BOMS):
        try:
            data = data.decode("utf-16").encode("utf-8")
        except UnicodeDecodeError as e:
            raise IngestError(
                f"{name} is a UTF-16 file that cannot be read; re-save it as UTF-8 and retry"
            ) from e
    data = data.removeprefix(codecs.BOM_UTF8).lstrip(b" \t\r\n")
    head = data
    mbox = _MBOX_LINE_RE.match(head)
    if mbox:
        head = head[mbox.end() :]
    if head.strip() and not _HEADER_LINE_RE.match(head):
        raise IngestError(
            f"{name} does not look like an email message: it does not start with headers such "
            "as From or Subject"
        )
    return data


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


def _latin1_suspect(part: EmailMessage) -> bool:
    """Whether a Latin-1 message could hide under the part's label: none, US-ASCII, UTF-8 or a
    charset Python does not know (CRL-229). A part labelled with any other charset keeps that
    charset's reading, so one stray byte never turns a whole message into Windows-1252."""
    charset = part.get_content_charset()
    if charset is None:
        return True
    try:
        return codecs.lookup(charset).name in {"ascii", "utf-8"}
    except LookupError:
        return True


def _text(part: EmailMessage) -> tuple[str, int]:
    """A text part's text, and how many characters of it could not be read. When the declared
    charset leaves replacement characters, the raw bytes are tried as UTF-8 (CRL-181), then as
    Windows-1252 when every byte maps, the label could hide Latin-1 and no byte sequence in them
    is UTF-8 (CRL-229); a part whose bytes are valid in its declared charset or in UTF-8, a
    literal U+FFFD included, is never re-decoded."""
    raw = part.get_payload(decode=True)  # a text part's decoded payload is always bytes
    try:
        text = part.get_content()
    except LookupError:  # a charset Python does not know: read it as UTF-8
        text = raw.decode("utf-8", errors="replace")
    if "\ufffd" not in text:
        return text, 0
    # every byte read by the declared charset (a literal U+FFFD), else as UTF-8 (CRL-181)
    for charset in dict.fromkeys(c for c in (part.get_content_charset(), "utf-8") if c):
        try:
            return raw.decode(charset), 0
        except (LookupError, UnicodeDecodeError):
            pass
    # a mix of UTF-8's mark and other bytes is not Windows-1252
    if b"\xef\xbf\xbd" not in raw and _latin1_suspect(part):
        as_utf8 = raw.decode("utf-8", errors="replace")
        if any(c > "\x7f" and c != "\ufffd" for c in as_utf8):
            text = as_utf8  # UTF-8 with a bad byte or two: never re-read whole as Windows-1252
        else:
            try:
                return raw.decode("cp1252"), 0
            except UnicodeDecodeError:
                pass
    return text, text.count("\ufffd")


# How many characters the plain-text alternatives' paragraphs may scan of the HTML bodies' text in
# all, through the whole message and every alternative in it (CRL-179): flattening the shown
# version's text for the comparison, and each search through it for a paragraph the HTML does not
# repeat block for block. A paragraph left unchecked once it is spent is kept as hidden, which
# costs nothing but a trace unit.
PLAIN_MATCH_BUDGET_CHARS = 20_000_000


# What a plain-text alternative adds to the HTML's text when a mail client writes it: a link's
# address after its words, quote markers and bullets at the start of a line.
_URL_RE = re.compile(r"[<\[(]?(?:https?|mailto):\S+?[>\])]?(?=\s|$)")
_LINE_MARK_RE = re.compile(r"^[ \t]*(?:>[> \t]*|[*\-\u2022][ \t]+)", re.MULTILINE)


def _flat(text: str) -> str:
    """Text as it is compared across the two parts: links' addresses, quote markers, bullets and
    the differences in whitespace left out."""
    return " ".join(_URL_RE.sub(" ", _LINE_MARK_RE.sub("", text)).split())


def _shown_html(html: str) -> str:
    """The HTML's text as the armour check reads it: each tag a line break, and of the elements
    never shown, only their armour lines."""
    parts: list[str] = []
    pos = 0
    while opening := _UNSHOWN_OPEN_RE.search(html, pos):
        parts.append(html[pos : opening.start()])
        closing = _UNSHOWN_CLOSE_RE[opening[1].lower()].search(html, opening.end())
        end = closing.start() if closing else len(html)
        hidden = unescape(_TAG_RE.sub("\n", html[opening.end() : end])).translate(_INVISIBLE)
        parts.extend(
            f"\n-----{line[1]} PGP MESSAGE-----\n" for line in _PGP_LINE_RE.finditer(hidden)
        )
        pos = closing.end() if closing else len(html)
    parts.append(html[pos:])
    return unescape(_TAG_RE.sub("\n", "\n".join(parts)))


def _is_armoured(text: str, html: bool) -> bool:
    """Whether a text part is essentially PGP-armoured blocks (CRL-192). An HTML part is judged
    on the text it shows, with each tag taken as a line break; characters that show nothing are
    left out."""
    if html:
        text = _shown_html(text)
    text = text.translate(_INVISIBLE)
    blocks = other = pos = 0  # blocks closed, other text's characters, where other text resumes
    begin = None  # where the open block started
    for line in _PGP_LINE_RE.finditer(text):  # one pass: a run of BEGIN lines is not quadratic
        if line[1] == "BEGIN" and begin is None:
            other += len("".join(text[pos : line.start()].split()))
            begin = line.start()
        elif line[1] == "END" and begin is not None:
            blocks, pos, begin = blocks + 1, line.end(), None
    if begin is not None:  # no END line: a cut-off block, the rest of the part when it starts it
        if not other:
            return True
        pos = begin
    other += len("".join(text[pos:].split()))
    return blocks > 0 and other < PGP_OTHER_TEXT_MAX_CHARS


def unreadable_notice(
    count: int, reason: str = "the text does not match its declared charset"
) -> SourceNotice:
    """CRL-229's notice: `count` characters no charset could read, shown as replacement marks.
    The MSG reader gives it too, for its RTF body's bytes (CRL-293), and the transcripts' reader,
    whose files declare no charset (CRL-296)."""
    verb = "shows" if count == 1 else "show"
    return SourceNotice(
        code=NoticeCode.UNREADABLE_CHARACTERS,
        count=count,
        text=f"{plural(count, 'character')} could not be read and {verb} as a replacement mark "
        f"({reason})",
    )


def _part_text(part: EmailMessage, path: Path) -> tuple[str, int]:
    text, unreadable = _text(part)
    if _is_armoured(text, part.get_content_type() == "text/html"):
        raise IngestError(f"{path.name} is encrypted; decrypt it and retry")
    return text, unreadable


def _plain_items(text: str) -> Iterator[tuple[BlockKind, str]]:
    """The plain text's paragraphs, one at a time, so a reader stops at its unit cap (CRL-273)."""
    for p in iter_paragraphs(text):
        yield (BlockKind.BREAK if is_scene_break(p) else BlockKind.PARAGRAPH, p)


def _unshown(plain: list[Item], shown: list[str], budget: int) -> tuple[list[Item], int]:
    """The plain-text paragraphs whose text the HTML body does not carry, whitespace aside: a
    paragraph is carried when it is one of the HTML's blocks or a run of text within them. Gives
    them and what is left of `budget`, the characters the search may still scan. Flattening the
    HTML's text costs its length; a budget that cannot pay for it is spent, and every paragraph is
    left unchecked."""
    cost = sum(len(t) for t in shown)
    if budget < cost:
        return plain, 0
    budget -= cost
    blocks = {_flat(t) for t in shown}
    whole = " ".join(_flat(t) for t in shown)
    out = []
    for kind, text, locator in plain:
        flat = _flat(text)
        if not flat:  # nothing but addresses and markers: nothing the HTML can be said to carry
            out.append((kind, text, locator))
            continue
        if flat in blocks:
            continue
        if budget >= len(whole):
            budget -= len(whole)
            if flat in whole:
                continue
        out.append((kind, text, locator))
    return out, budget


def _root(part: EmailMessage) -> list[EmailMessage]:
    """What a client shows of a multipart/related (or multipart/signed): the part its `start`
    parameter names, else its first part; the rest are the root's pictures, or a signature."""
    parts = list(part.iter_parts())
    start = part.get_param("start")
    named = [sub for sub in parts if start and header(sub, "Content-ID") == start]
    return (named or parts)[:1]


# The deepest a forwarded message is read (CRL-179): a message forwarded in the body is depth 1,
# one forwarded inside it depth 2. One deeper is named in the attachments unit and not read, so a
# hostile chain of forwards costs a name, not a locator per level.
MAX_FORWARDED_DEPTH = 3

_TEXT_TYPES = frozenset({"text/plain", "text/html"})
_FORWARDED_TYPES = frozenset({"message/rfc822", "message/global"})
# A message part may not be encoded (RFC 2046 5.2.1); the parser reads one that is as a message
# of the encoded text, which is named and not read rather than read as a jumble of base64.
_PLAIN_ENCODINGS = frozenset({"7bit", "8bit", "binary"})


@dataclass
class _Scope:
    """One message being read, the file's own or a forwarded one: its locators' prefix (`""`, or
    `forwarded:2/`), how deep it is forwarded, and how many paragraphs, plain-text alternatives'
    paragraphs and forwarded messages it has given so far."""

    prefix: str
    depth: int
    paras: int = 0
    plains: int = 0
    forwards: int = 0


class _Reader:
    """Reads a message as a mail client shows it, part by part in order (CRL-179): every inline
    text part, each alternative as the version a client shows (the plain-text one's paragraphs
    the shown one leaves out kept hidden, CRL-178), a multipart/related as its root with the
    root's pictures named, an inline forwarded message with its own subject, sender and date, and
    every other part (a picture, an attachment, a part with nothing to read) named in the
    attachments unit."""

    def __init__(self, path: Path, units: UnitCount) -> None:
        self.path = path
        self.units = units  # counts each item as it is made (CRL-273)
        self.items: list[Item] = []
        self.hidden: set[int] = set()
        self.names: list[str] = []
        # CRL-182: how many of the named parts are attached files, and how many other parts
        self.attached = 0
        self.other = 0
        # CRL-229: characters of text parts that no charset could read
        self.unreadable = 0
        self._named: set[int] = set()
        self._bodies: set[int] = set()
        # Whether a part has a body of a kind, by the part's id: each part is asked about once,
        # so nested alternatives cost a walk of the message, not one per level.
        self._has: dict[tuple[int, str], bool] = {}
        # One budget for the message's every alternative, so many small alternatives cannot
        # each spend `PLAIN_MATCH_BUDGET_CHARS` of search.
        self._budget = PLAIN_MATCH_BUDGET_CHARS

    def message(self, msg: EmailMessage, scope: _Scope) -> None:
        # A text part with a file name is an attached file, unless it is the message's body as
        # the email package finds it: that one was read before CRL-179 and still is.
        for kind in ("plain", "html"):
            body = msg.get_body(preferencelist=(kind,))
            if body is not None:
                self._bodies.add(id(body))
        self.show(msg, scope)

    def name(
        self, part: EmailMessage, name: str | None = None, *, attached: bool | None = None
    ) -> None:
        """Name a part that is not read. `attached`: whether it is an attached file (CRL-182);
        by default, a part with an attachment disposition, or a file name on anything but a
        picture."""
        self._named.add(id(part))
        self.names.append(name or part.get_filename() or "(unnamed)")
        if attached is None:
            attached = part.is_attachment() or (
                part.get_filename() is not None and part.get_content_maintype() != "image"
            )
        if attached:
            self.attached += 1
        else:
            self.other += 1

    def notices(self) -> list[SourceNotice]:
        """What the message held that was not read (CRL-182): its attached files, and its other
        parts (pictures, forwarded messages too deep to read, parts with nothing to read)."""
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
                    text=f"{plural(self.other, 'other part')} {was} not read (pictures, "
                    "forwarded messages too deep to read, parts with no text)",
                )
            )
        if self.unreadable:
            out.append(unreadable_notice(self.unreadable))
        return out

    def unnamed_attachments(self, msg: EmailMessage) -> None:
        """Name the attachments not named as the message was read: in an alternative a client
        does not show, or in a forwarded message too deep to read."""
        for part in msg.walk():
            if part.is_attachment() and id(part) not in self._named:
                self.name(part)

    def _readable(self, part: EmailMessage) -> bool:
        return part.get_content_type() in _TEXT_TYPES and (
            part.get_filename() is None or id(part) in self._bodies
        )

    def show(self, part: EmailMessage, scope: _Scope) -> None:
        ctype = part.get_content_type()
        if ctype in _ENCRYPTED_TYPES:
            self.name(part, part.get_filename() or "encrypted part")
        elif part.is_attachment():
            self.name(part)
        elif ctype in _FORWARDED_TYPES:
            self._forwarded(part, scope)
        elif part.get_content_maintype() == "multipart" and part.is_multipart():
            if ctype == "multipart/alternative":
                self._alternative(part, scope)
            elif ctype in ("multipart/related", "multipart/signed"):
                roots = _root(part)
                for root in roots:
                    self.show(root, scope)
                if ctype == "multipart/related":  # the root's pictures; a signature is not named
                    for sub in part.iter_parts():
                        if not any(sub is root for root in roots):
                            self.name(sub)
            else:  # mixed, and any other: a client shows each part in turn
                for sub in part.iter_parts():
                    self.show(sub, scope)
        elif self._readable(part):
            self._text(part, scope)
        else:
            self.name(part)

    def _add(
        self, scope: _Scope, kind: BlockKind, text: str, hidden: bool = False, *, counted: bool
    ) -> None:
        """Add a body unit; `counted`: the HTML reader counted it as it built it."""
        if not counted:
            self.units.add(kind)
        scope.paras += 1
        if hidden:
            self.hidden.add(len(self.items))
        self.items.append((kind, text, f"{scope.prefix}para:{scope.paras}"))

    def _text(self, part: EmailMessage, scope: _Scope) -> None:
        text, unreadable = _part_text(part, self.path)
        if part.get_content_type() == "text/html":
            doc = html_document(text.encode("utf-8"), str(self.path), "", units=self.units)
            if unreadable:  # the marks the reader sees, not the markup's (CRL-229)
                unreadable = sum(b.text.count("\ufffd") for b in doc.blocks)
            for b in doc.blocks:
                self._add(scope, b.kind, b.text, b.provenance.hidden, counted=True)
        else:
            for kind, para in _plain_items(text):
                self._add(scope, kind, para, counted=False)
        self.unreadable += unreadable

    def _plain_parts(self, part: EmailMessage) -> Iterator[EmailMessage]:
        """The plain-text parts of an alternative a client does not show, in order."""
        if part.is_attachment():
            return
        if part.get_content_maintype() == "multipart" and part.is_multipart():
            for sub in part.iter_parts():
                yield from self._plain_parts(sub)
        elif part.get_content_type() == "text/plain" and self._readable(part):
            yield part

    def _has_body(self, part: EmailMessage, subtype: str) -> bool:
        """Whether `part` holds a `text/<subtype>` body as the email package finds one: not in an
        attachment, and in a multipart/related only in its root."""
        key = (id(part), subtype)
        found = self._has.get(key)
        if found is None:
            found = False
            if part.is_attachment():
                pass
            elif part.get_content_maintype() == "text":
                found = part.get_content_subtype() == subtype
            elif part.get_content_maintype() == "multipart" and part.is_multipart():
                subs = _root(part) if part.get_content_type() == "multipart/related" else None
                for sub in part.iter_parts() if subs is None else subs:
                    if self._has_body(sub, subtype):  # a loop, not any(): one frame per level
                        found = True
                        break
            self._has[key] = found
        return found

    def _shown_version(self, branches: list[EmailMessage]) -> EmailMessage | None:
        """The version of an alternative a client shows: the last that has HTML to show, as
        clients prefer the last version they can display, else the one holding the plain-text
        body; None when there is neither."""
        for branch in reversed(branches):
            if self._has_body(branch, "html"):
                return branch
        return next((b for b in branches if self._has_body(b, "plain")), None)

    def _alternative(self, part: EmailMessage, scope: _Scope) -> None:
        """The version a client shows, and the other versions' plain-text paragraphs the shown
        one does not carry, kept hidden (`plain:N`, numbered through the message's plain-text
        versions). An alternative whose shown version is itself an alternative is descended in
        a loop, so a deep nesting costs no call per level, and each level's hidden paragraphs
        follow its inner levels', as they would if each level read the next."""
        levels: list[tuple[list[EmailMessage], EmailMessage]] = []
        while True:
            branches = list(part.iter_parts())
            shown = self._shown_version(branches)
            if shown is None:  # no version a client can show
                self.name(part)
                break
            levels.append((branches, shown))
            if shown.get_content_type() != "multipart/alternative":
                break
            part = shown
        start = len(self.items)
        if shown is not None:
            self.show(shown, scope)
        for branches, shown in reversed(levels):
            plain: list[Item] = []
            for branch in branches:
                if branch is shown:
                    continue
                for p in self._plain_parts(branch):
                    # hidden versions are not counted: the notice counts what is shown
                    for kind, text in _plain_items(_part_text(p, self.path)[0]):
                        scope.plains += 1
                        plain.append((kind, text, f"{scope.prefix}plain:{scope.plains}"))
            if not plain:  # nothing to compare: the shown text is not flattened
                continue
            extra = plain  # once the budget is spent, every paragraph is left unchecked
            if self._budget:
                texts = [text for _, text, _ in self.items[start:]]
                extra, self._budget = _unshown(plain, texts, self._budget)
            for kind, _, _ in extra:
                self.units.add(kind)
            self.hidden |= set(range(len(self.items), len(self.items) + len(extra)))
            self.items += extra

    def _forwarded(self, part: EmailMessage, scope: _Scope) -> None:
        """An inline forwarded message: its subject, sender and date, then its body, located
        under `forwarded:N/`; one forwarded deeper than `MAX_FORWARDED_DEPTH` is only named."""
        msg = part.get_payload(0)
        scope.forwards += 1
        subject = (header(msg, "Subject") or "").strip()
        encoding = (header(part, "Content-Transfer-Encoding") or "7bit").strip().lower()
        if scope.depth >= MAX_FORWARDED_DEPTH or encoding not in _PLAIN_ENCODINGS:
            label = f'forwarded message "{subject}"' if subject else "forwarded message"
            self.name(part, part.get_filename() or label, attached=False)
            return
        inner = _Scope(f"{scope.prefix}forwarded:{scope.forwards}/", scope.depth + 1)
        if subject:
            self.units.add(BlockKind.HEADING)
            self.items.append((BlockKind.HEADING, subject, f"{inner.prefix}subject"))
        for name in ("From", "Date"):
            value = (header(msg, name) or "").strip()
            if value:
                self.units.add(BlockKind.PARAGRAPH)
                self.items.append(
                    (BlockKind.PARAGRAPH, f"{name}: {value}", f"{inner.prefix}{name.lower()}")
                )
        self.message(msg, inner)


class EmlIngestor:
    format = "eml"
    extensions = (".eml",)

    def __init__(self, max_units: int = MAX_UNITS) -> None:
        self.max_units = max_units  # read no further (CRL-273)

    def ingest(self, path: Path) -> SourceDocument:
        units = UnitCount(path.name, self.max_units)
        data = path.read_bytes()
        try:
            msg = email.message_from_bytes(_sniff(path, data), policy=_POLICY)
            if msg.get_content_type() in _ENCRYPTED_TYPES:
                raise IngestError(f"{path.name} is encrypted; decrypt it and retry")
            reader = _Reader(path, units)
            subject = (header(msg, "Subject") or "").strip()
            if subject:
                units.add(BlockKind.HEADING)
                reader.items.append((BlockKind.HEADING, subject, "subject"))
            reader.message(msg, _Scope("", 0))
            reader.unnamed_attachments(msg)
        except RecursionError as e:
            raise IngestError(f"{path.name} is nested too deeply to read") from e
        items, attachments = reader.items, reader.names
        if not items:  # names of files it does not read are no source's text
            raise IngestError(f"{path.name} contains no usable text")
        if attachments:
            named = attachments[:MAX_ATTACHMENT_NAMES]
            more = len(attachments) - len(named)
            text = "Attachments (not read): " + "; ".join(named)
            if more:
                text += f"; and {more:,} more"
            units.add(BlockKind.PARAGRAPH)
            items.append((BlockKind.PARAGRAPH, text, "attachments"))
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=hashlib.sha256(data).hexdigest(),
            blocks=make_blocks(str(path), items, reader.hidden),
            meta=source_meta(_date(header(msg, "Date")), header(msg, "From")),
            notices=reader.notices(),
        )
