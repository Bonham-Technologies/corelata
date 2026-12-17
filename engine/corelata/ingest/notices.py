"""What a DOCX or PPTX file held that ingest does not read, as upload notices (CRL-208): its
pictures, charts and other objects, the parts of a DOCX with text that are not read (headers,
footers, footnotes, text boxes and body text outside the runs ingest reads), and comments.

Counting only reads: it looks at the trees python-docx and python-pptx already hold and parses
only the parts they keep as bytes (DOCX footnotes and endnotes, PPTX comments), with entities
and the network off. Each kind is counted inside a guard: a part that cannot be counted gives no
notice for its kind and never refuses the file."""

from collections import Counter
from collections.abc import Callable
from typing import Any

from docx.table import Table
from lxml import etree

from corelata.ingest.base import plural
from corelata.ingest.docx_body import TOC, body_content, cell_paragraphs, paragraph_runs
from corelata.schema import NoticeCode, SourceNotice

# The most kinds a notice names (as `tabular.MAX_NOTICE_SHEETS`); it counts the rest.
MAX_NOTICE_KINDS = 5

_NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
    "pic": "http://schemas.openxmlformats.org/drawingml/2006/picture",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
    "cx": "http://schemas.microsoft.com/office/drawing/2014/chartex",
    "dgm": "http://schemas.openxmlformats.org/drawingml/2006/diagram",
    "v": "urn:schemas-microsoft-com:vml",
    "m": "http://schemas.openxmlformats.org/officeDocument/2006/math",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "pc": "http://schemas.microsoft.com/office/powerpoint/2018/8/main",
}


def _q(name: str) -> str:
    prefix, local = name.split(":")
    return f"{{{_NS[prefix]}}}{local}"


# Each notice's kinds, in the order its text names them: (one, many).
OBJECT_KINDS = (
    ("picture", "pictures"),
    ("chart", "charts"),
    ("SmartArt diagram", "SmartArt diagrams"),
    ("embedded object", "embedded objects"),
    ("video", "videos"),
    ("audio clip", "audio clips"),
    ("equation", "equations"),
    ("other object", "other objects"),
)
TEXT_KINDS = (
    ("header", "headers"),
    ("footer", "footers"),
    ("footnote", "footnotes"),
    ("endnote", "endnotes"),
    ("text box", "text boxes"),
    ("content control", "content controls"),
    ("nested table", "nested tables"),
    ("other paragraph", "other paragraphs"),
)


def kinds_notice(
    code: NoticeCode,
    noun: tuple[str, str],
    kinds: tuple[tuple[str, str], ...],
    counts: Counter[str],
) -> list[SourceNotice]:
    """One notice for `code`: its count is the sum of `counts`, and its text names each kind
    with its count in the order of `kinds`, at most `MAX_NOTICE_KINDS` of them and "and N more"
    for the rest; none when there is nothing to report."""
    found = [(n, one, many) for one, many in kinds if (n := counts[one])]
    total = sum(n for n, _, _ in found)
    if not total:
        return []
    named = ", ".join(plural(n, one, many) for n, one, many in found[:MAX_NOTICE_KINDS])
    if len(found) > MAX_NOTICE_KINDS:
        named += f" and {sum(n for n, _, _ in found[MAX_NOTICE_KINDS:]):,} more"
    was = "was" if total == 1 else "were"
    text = f"{plural(total, *noun)} {was} not read ({named})"
    return [SourceNotice(code=code, count=total, text=text)]


def comments_notice(count: int) -> list[SourceNotice]:
    if not count:
        return []
    was = "was" if count == 1 else "were"
    text = f"{plural(count, 'comment')} {was} not read"
    return [SourceNotice(code=NoticeCode.COMMENTS_NOT_READ, count=count, text=text)]


def _guarded(count: Callable[[], Counter[str]]) -> Counter[str]:
    """`count()`, or nothing when it fails: a part that cannot be counted is not reported, and
    the file is still read."""
    try:
        return count()
    except Exception:  # lxml, the libraries and malformed XML raise many unrelated types
        return Counter()


def _parse(blob: bytes) -> Any:
    """A part python-docx or python-pptx keeps as bytes, parsed without entities or network."""
    return etree.fromstring(blob, etree.XMLParser(resolve_entities=False, no_network=True))


def _parts(package: Any, content_type: str) -> list[Any]:
    """The package's parts of one content type (the content type decides what a part is, never
    its name)."""
    return [p for p in package.iter_parts() if p.content_type == content_type]


def _text(element: Any) -> str:
    return "".join(t.text or "" for t in element.iter(_q("w:t")))


# --- DOCX ---

_WML = "application/vnd.openxmlformats-officedocument.wordprocessingml."
_HEADER_CT = _WML + "header+xml"
_FOOTER_CT = _WML + "footer+xml"
_FOOTNOTES_CT = _WML + "footnotes+xml"
_ENDNOTES_CT = _WML + "endnotes+xml"
_COMMENTS_CT = _WML + "comments+xml"

# A note of these types is a separator line Word draws, not a note.
_NOTE_TYPES = (None, "normal")


def _outside_fields(element: Any) -> str:
    """The text of a header or footer that is not a field's result (a page number): the runs
    between a `w:fldChar` "separate" and its "end", and anything in a `w:fldSimple`, are
    left out."""
    text: list[str] = []
    fields: list[bool] = []  # open fields, innermost last: True once in their result
    for e in element.iter(_q("w:fldChar"), _q("w:t")):
        if e.tag == _q("w:fldChar"):
            kind = e.get(_q("w:fldCharType"))
            if kind == "begin":
                fields.append(False)
            elif kind == "separate" and fields:
                fields[-1] = True
            elif kind == "end" and fields:
                fields.pop()
        elif not any(fields) and next(e.iterancestors(_q("w:fldSimple")), None) is None:
            text.append(e.text or "")
    return "".join(text)


def _headers_footers(package: Any) -> Counter[str]:
    """Each header and footer part with a letter or digit outside its fields, once."""
    counts: Counter[str] = Counter()
    for kind, content_type in (("header", _HEADER_CT), ("footer", _FOOTER_CT)):
        for part in _parts(package, content_type):
            if any(ch.isalnum() for ch in _outside_fields(part.element)):
                counts[kind] += 1
    return counts


def _notes(package: Any, content_type: str, kind: str) -> Counter[str]:
    """The footnotes or endnotes with text; python-docx keeps their part as bytes."""
    counts: Counter[str] = Counter()
    for part in _parts(package, content_type):
        for note in _parse(part.blob).iter(_q(f"w:{kind}")):
            if note.get(_q("w:type")) in _NOTE_TYPES and _text(note).strip():
                counts[kind] += 1
    return counts


def _docx_comments(package: Any) -> int:
    """Every `w:comment`, a reply too. Found through the package: `Document.comments` would add
    a comments part to a file without one."""
    return sum(len(part.element.findall(_q("w:comment"))) for part in _parts(package, _COMMENTS_CT))


_TEXT_BOX_PATH = etree.XPath(".//w:txbxContent[not(ancestor::mc:Fallback)]", namespaces=_NS)


def _text_boxes(body: Any) -> Counter[str]:
    """Text boxes with text; Word saves each twice, the second copy in `mc:Fallback`."""
    boxes = _TEXT_BOX_PATH(body)
    return Counter({"text box": sum(1 for box in boxes if _text(box).strip())})


def _read_runs(document: Any) -> set[Any]:
    """The `w:r` elements ingest reads, as `docx.DocxIngestor` walks the body (`docx_body`): the
    runs of the body's paragraphs and of its tables' cells' paragraphs."""
    runs: set[Any] = set()  # holding them keeps lxml's proxies, so `in` is by element
    for part in body_content(document):
        if isinstance(part, Table):
            paragraphs = [
                p for row in part.rows for cell in row.cells for p in cell_paragraphs(cell)
            ]
        else:
            paragraphs = [part]
        for paragraph in paragraphs:
            runs.update(paragraph_runs(paragraph))
    return runs


# Text in these is not body text a reader is shown, or is counted as a kind of its own.
_SKIPPED = frozenset(_q(t) for t in ("mc:Fallback", "w:moveFrom", "w:del", "w:txbxContent"))


def _unread_kind(t: Any) -> tuple[str, Any] | None:
    """The kind of an unread `w:t` and what it is counted once per (its paragraph, or its
    nested table); None when it is not counted here. Ingest reads through content controls, so
    one names text it does not read only where the control wraps a table row or cell, or nests
    past `docx_body.MAX_DEPTH`."""
    chain = list(t.iterancestors())
    for e in chain:
        if e.tag in _SKIPPED or (e.tag == _q("w:sdt") and TOC(e)):
            return None
    for i, e in enumerate(chain):
        if e.tag == _q("w:tbl") and any(a.tag == _q("w:tc") for a in chain[i + 1 :]):
            return "nested table", e
    paragraph = next(e for e in chain if e.tag == _q("w:p"))
    if any(e.tag == _q("w:sdt") for e in chain):
        return "content control", paragraph
    return "other paragraph", paragraph


def _body_text(document: Any) -> Counter[str]:
    """The body's text outside the runs ingest reads (CRL-208 note 5): every non-blank `w:t`
    whose run is not read, except in `mc:Fallback`, `w:moveFrom`, `w:del`, a text box or a table
    of contents, counted once per paragraph and kind, or once per nested table."""
    read = _read_runs(document)
    seen: dict[str, set[Any]] = {}  # the sets hold the elements, so lxml's proxies stay one
    for t in document.element.body.iter(_q("w:t")):
        if t.getparent() in read or not (t.text or "").strip():
            continue
        found = _unread_kind(t)
        if found is not None:
            kind, key = found
            seen.setdefault(kind, set()).add(key)
    return Counter({kind: len(keys) for kind, keys in seen.items()})


# Each kind's elements, not their `mc:Fallback` copies (python-docx's own `xpath` takes no
# namespaces, so these are compiled with lxml's).
_DOCX_OBJECTS = tuple(
    (kind, etree.XPath(f"{path}[not(ancestor::mc:Fallback)]", namespaces=_NS))
    for kind, path in (
        ("picture", ".//pic:pic[not(ancestor::w:object)]"),
        ("picture", ".//w:pict[.//v:imagedata][not(ancestor::w:object)]"),
        ("chart", ".//c:chart"),
        ("chart", ".//cx:chart"),
        ("SmartArt diagram", ".//dgm:relIds"),
        ("embedded object", ".//w:object"),
        ("equation", ".//m:oMath[not(ancestor::m:oMath)]"),
    )
)


def _docx_objects(body: Any) -> Counter[str]:
    """The body's objects (a header's logo is not one), not their `mc:Fallback` copies; an
    embedded object's preview picture is the object."""
    counts: Counter[str] = Counter()
    for kind, path in _DOCX_OBJECTS:
        counts[kind] += len(path(body))
    return counts


def docx_notices(document: Any) -> list[SourceNotice]:
    """What of a DOCX (a python-docx `Document`) ingest does not read (CRL-208)."""
    package = document.part.package
    body = document.element.body
    objects = _guarded(lambda: _docx_objects(body))
    text = Counter[str]()
    for count in (
        lambda: _headers_footers(package),
        lambda: _notes(package, _FOOTNOTES_CT, "footnote"),
        lambda: _notes(package, _ENDNOTES_CT, "endnote"),
        lambda: _text_boxes(body),
        lambda: _body_text(document),
    ):
        text += _guarded(count)
    comments = _guarded(lambda: Counter(comment=_docx_comments(package)))
    return [
        *kinds_notice(NoticeCode.OBJECTS_NOT_READ, ("object", "objects"), OBJECT_KINDS, objects),
        *kinds_notice(
            NoticeCode.TEXT_PARTS_NOT_READ,
            ("part with text", "parts with text"),
            TEXT_KINDS,
            text,
        ),
        *comments_notice(comments["comment"]),
    ]


# --- PPTX ---

_GRAPHIC_KINDS = {
    "http://schemas.openxmlformats.org/drawingml/2006/chart": "chart",
    "http://schemas.openxmlformats.org/drawingml/2006/diagram": "SmartArt diagram",
    "http://schemas.openxmlformats.org/presentationml/2006/ole": "embedded object",
    "http://schemas.openxmlformats.org/drawingml/2006/table": None,  # read
}
_CHARTEX = "http://schemas.microsoft.com/office/drawing/2014/chartex"
_VIDEO = etree.XPath(".//a:videoFile | .//a:quickTimeFile", namespaces=_NS)
_AUDIO = etree.XPath(".//a:audioFile | .//a:wavAudioFile", namespaces=_NS)
_URI = etree.XPath("./a:graphic/a:graphicData/@uri", namespaces=_NS)
_SHAPE_TREE = etree.XPath("./p:cSld/p:spTree", namespaces=_NS)
_CHOICE_URIS = etree.XPath("./mc:Choice//a:graphicData/@uri", namespaces=_NS)

_LEGACY_COMMENTS_CT = "application/vnd.openxmlformats-officedocument.presentationml.comments+xml"
_MODERN_COMMENTS_CT = "application/vnd.ms-powerpoint.comments+xml"


def shape_kind(e: Any) -> str | None:
    """The kind of object a shape-tree child is, or None for one ingest reads or that holds
    nothing. Classified by element: python-pptx's `shape_type` raises on some shapes."""
    if e.tag == _q("p:pic"):
        if _VIDEO(e):
            return "video"
        return "audio clip" if _AUDIO(e) else "picture"
    if e.tag == _q("p:graphicFrame"):
        uri = (_URI(e) or [""])[0]
        return _GRAPHIC_KINDS.get(uri, "other object")
    if e.tag == _q("mc:AlternateContent"):  # python-pptx skips these: an equation, a newer chart
        return "chart" if _CHARTEX in _CHOICE_URIS(e) else "other object"
    return None


def _tree_objects(tree: Any, counts: Counter[str]) -> None:
    for e in tree:
        if e.tag == _q("p:grpSp"):
            _tree_objects(e, counts)
        elif (kind := shape_kind(e)) is not None:
            counts[kind] += 1


def _pptx_objects(deck: Any) -> Counter[str]:
    """The objects on each slide, hidden ones and those in groups included; layouts, masters and
    notes slides are not counted."""
    counts: Counter[str] = Counter()
    for slide in deck.slides:
        for tree in _SHAPE_TREE(slide._element):
            _tree_objects(tree, counts)
    return counts


def _pptx_comments(deck: Any) -> int:
    """Every comment and reply: legacy `p:cm`, modern `cm` and `reply`. python-pptx keeps the
    comment parts as bytes, already bounded by `pptx._check_xml`."""
    package = deck.part.package
    total = 0
    for content_type, names in (
        (_LEGACY_COMMENTS_CT, ("p:cm",)),
        (_MODERN_COMMENTS_CT, ("pc:cm", "pc:reply")),
    ):
        for part in _parts(package, content_type):
            root = _parse(part.blob)
            total += sum(1 for _ in root.iter(*(_q(n) for n in names)))
    return total


def pptx_notices(deck: Any, pictures_read: int = 0) -> list[SourceNotice]:
    """What of a PPTX (a python-pptx `Presentation`) ingest does not read (CRL-208). Speaker
    notes are read (CRL-142), so they give none, and so are the `pictures_read` pictures OCR
    read (CRL-174)."""
    objects = _guarded(lambda: _pptx_objects(deck))
    objects["picture"] = max(0, objects["picture"] - pictures_read)
    comments = _guarded(lambda: Counter(comment=_pptx_comments(deck)))
    return [
        *kinds_notice(NoticeCode.OBJECTS_NOT_READ, ("object", "objects"), OBJECT_KINDS, objects),
        *comments_notice(comments["comment"]),
    ]
