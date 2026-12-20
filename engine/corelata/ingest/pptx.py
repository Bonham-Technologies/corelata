"""PPTX ingestion (CRL-142): one unit per text frame in each slide's reading order (titles as
headings, each table cell a unit of its own, grouped shapes in place), located `slide:N`, then
the slide's speaker notes, located `slide:N/notes`. With `ingest.ocr: auto`, each paragraph OCR
finds in a picture is a unit in the picture's place, located `slide:N/image:K` (its K-th picture)
and marked as OCR text (CRL-174). The text of a slide hidden from the slide show and of a shape
hidden on its slide is marked hidden (CRL-137): the trace keeps it and no model reads it. So is
(CRL-286) a shape or picture whose box lies wholly off the slide or has no width or height, placed
through the groups it sits in, and a run sized at or below `HIDDEN_FONT_SIZE` (zero), split from
the visible runs of its frame; a hidden picture is still read by OCR, its text marked hidden. A
position or size that cannot be worked out reads as visible. Pictures not read, charts, SmartArt,
embedded objects, video, audio and comments are not read; the upload's notices report them
(CRL-208, `ingest.notices`)."""

import math
import posixpath
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from lxml import etree
from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER
from pptx.shapes.group import GroupShape

from corelata.ingest.base import (
    HIDDEN_FONT_SIZE,
    IngestError,
    check_package,
    error_reason,
    file_sha256,
    make_blocks,
)
from corelata.ingest.image import Item, place_pictures, read_pictures
from corelata.ingest.notices import pptx_notices, shape_kind
from corelata.ingest.ocr import OcrSettings
from corelata.schema import BlockKind, SourceDocument

# python-pptx parses every XML part of a deck (slides, layouts, masters, notes, charts and their
# relationships) into memory when it opens it, and builds an object per shape as the slides are
# read (CRL-177). Measured in a fresh process on decks of empty shapes, the worst case per byte:
# about 20 MB of memory and 0.7 s for each MB of XML, all parts held at once (10 MB in one slide:
# 7 s, 245 MB; 25 MB over 25 slides: 19 s, 505 MB). A part may unpack to at most
# `MAX_XML_PART_BYTES`, the deck's XML to at most `MAX_XML_BYTES`, so the reader stays under
# about 600 MB. A real slide is tens of kilobytes; pictures and media are not counted.
MAX_XML_PART_BYTES = 10 * 1024 * 1024
MAX_XML_BYTES = 25 * 1024 * 1024

_CT_NS = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_CT_PARSER = etree.XMLParser(resolve_entities=False, no_network=True)
_MB = 1024 * 1024

_P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_TITLES = frozenset({PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE})


def _kind(shape: Any) -> BlockKind:
    if shape.is_placeholder and shape.placeholder_format.type in _TITLES:
        return BlockKind.HEADING
    return BlockKind.PARAGRAPH


# The first child of every shape element is its non-visual properties, which say if it is hidden.
_HIDDEN = etree.XPath("./*[1]/p:cNvPr/@hidden", namespaces={"p": _P_NS})


def _is_hidden(shape: Any) -> bool:
    """The shape is hidden on its slide (`<p:cNvPr hidden="1">`, CRL-137)."""
    return any(v in ("1", "true") for v in _HIDDEN(shape._element))


# --- where a shape is (CRL-286) -----------------------------------------------------------------

_NS = {"a": _A_NS, "p": _P_NS}
# A shape's transform: a group's, a graphic frame's (a table) or any other shape's.
_XFRM = etree.XPath("./p:grpSpPr/a:xfrm | ./p:xfrm | ./p:spPr/a:xfrm", namespaces=_NS)
_ROT_UNITS = 60000  # an angle in 60,000ths of a degree
Box = tuple[float, float, float, float]  # left, top, right, bottom, in EMU on the slide


def _number(e: Any, name: str, attribute: str) -> float:
    """An attribute of a child of a transform, as a number; a missing or unreadable one raises
    ValueError, and the shape's place is not known."""
    child = e.find(f"{{{_A_NS}}}{name}")
    value = float(child.get(attribute, "nan") if child is not None else "nan")
    if not math.isfinite(value):
        raise ValueError(name)
    return value


def _turned(box: Box, xfrm: Any, centre: tuple[float, float]) -> Box:
    """The box around `box` once flipped and turned about `centre` as the transform says."""
    cx, cy = centre
    x0, y0, x1, y1 = box
    if xfrm.get("flipH") in ("1", "true"):
        x0, x1 = 2 * cx - x1, 2 * cx - x0
    if xfrm.get("flipV") in ("1", "true"):
        y0, y1 = 2 * cy - y1, 2 * cy - y0
    angle = math.radians(float(xfrm.get("rot") or 0) / _ROT_UNITS)
    if not math.isfinite(angle):
        raise ValueError("rot")
    if angle % (2 * math.pi) == 0:
        return x0, y0, x1, y1
    cos, sin = math.cos(angle), math.sin(angle)
    corners = [
        (cx + (x - cx) * cos - (y - cy) * sin, cy + (x - cx) * sin + (y - cy) * cos)
        for x in (x0, x1)
        for y in (y0, y1)
    ]
    xs, ys = [x for x, _ in corners], [y for _, y in corners]
    return min(xs), min(ys), max(xs), max(ys)


class _Group(NamedTuple):
    """How a group places what it holds on its parent: `place` maps a box in the group's own
    coordinates to its parent's, None when the group's transform cannot be read; `flat` says
    the group gives what it holds no width or height."""

    place: Callable[[Box], Box] | None
    flat: bool = False


_IN_PLACE = _Group(lambda box: box)
_UNKNOWN = _Group(None)


def _group(group: Any) -> _Group:
    """A group's placement: `a:chOff` and `a:chExt` mapped onto `a:off` and `a:ext`, then its
    flip and turn. A group with no transform, or with no child extent to scale from, leaves
    its shapes where they are; one whose transform cannot be read places them nowhere known."""
    found = _XFRM(group)
    if not found:
        return _IN_PLACE
    xfrm = found[0]
    try:
        ox, oy = _number(xfrm, "off", "x"), _number(xfrm, "off", "y")
        ex, ey = _number(xfrm, "ext", "cx"), _number(xfrm, "ext", "cy")
        chx, chy = _number(xfrm, "chOff", "x"), _number(xfrm, "chOff", "y")
        chex, chey = _number(xfrm, "chExt", "cx"), _number(xfrm, "chExt", "cy")
        _turned((0, 0, 0, 0), xfrm, (0, 0))  # its turn can be read
    except ValueError:
        return _UNKNOWN
    if min(ex, ey, chex, chey) < 0:
        return _UNKNOWN  # not a box PowerPoint draws
    flat = (chex != 0 and ex == 0) or (chey != 0 and ey == 0)
    if not chex or not chey:  # no scale to work out: the shapes keep their own coordinates
        return _Group(_IN_PLACE.place, flat)
    sx, sy = ex / chex, ey / chey

    def place(box: Box) -> Box:
        x0, y0, x1, y1 = box
        box = (
            ox + (x0 - chx) * sx,
            oy + (y0 - chy) * sy,
            ox + (x1 - chx) * sx,
            oy + (y1 - chy) * sy,
        )
        return _turned(box, xfrm, (ox + ex / 2, oy + ey / 2))

    return _Group(place, flat)


# A placeholder's `p:ph`, and the master placeholder type a layout placeholder of each type
# inherits from, as python-pptx's `LayoutPlaceholder._base_placeholder` maps them.
_PH = etree.XPath("./*[1]/p:nvPr/p:ph", namespaces=_NS)
_MASTER_TYPE = {
    "body": "body",
    "chart": "body",
    "clipArt": "body",
    "ctrTitle": "title",
    "dgm": "body",
    "dt": "dt",
    "ftr": "ftr",
    "media": "body",
    "obj": "body",
    "pic": "body",
    "sldNum": "sldNum",
    "subTitle": "body",
    "tbl": "body",
    "title": "title",
}


def _ph_idx(ph: Any) -> int | None:
    try:
        return int(ph.get("idx", "0"))
    except ValueError:
        return None


def _layout_placeholders(layout: Any) -> dict[int, Any]:
    """A layout's placeholders by `idx`, the first of each, as python-pptx finds them; one whose
    `idx` cannot be read is passed over (python-pptx stops at it)."""
    found: dict[int, Any] = {}
    for shape in layout.cSld.spTree.iter_shape_elms():
        for ph in _PH(shape)[:1]:
            if (idx := _ph_idx(ph)) is not None:
                found.setdefault(idx, shape)
    return found


def _master_placeholders(master: Any) -> dict[str, Any]:
    """A master's placeholders by type, the first of each."""
    found: dict[str, Any] = {}
    for shape in master.cSld.spTree.iter_shape_elms():
        for ph in _PH(shape)[:1]:
            found.setdefault(ph.get("type", "obj"), shape)
    return found


def _off_or_flat(
    lineage: list[Any], groups: tuple[_Group, ...], slide: tuple[int, int] | None
) -> bool:
    """The shape's box has no width or height, or lies wholly off the slide, placed through the
    groups it sits in (outermost first); False when its size cannot be worked out, or, for
    being off the slide, its place. `lineage` is the shape's element and those it inherits
    from."""
    xfrms = [x for e in lineage for x in _XFRM(e)[:1]]
    off = next((x for x in xfrms if x.find(f"{{{_A_NS}}}off") is not None), None)
    ext = next((x for x in xfrms if x.find(f"{{{_A_NS}}}ext") is not None), None)
    try:
        w, h = _number(ext, "ext", "cx"), _number(ext, "ext", "cy")
    except (AttributeError, ValueError):  # no extent, or one that cannot be read
        return False
    if w < 0 or h < 0:
        return False  # not a box PowerPoint draws
    if w == 0 or h == 0 or any(g.flat for g in groups):
        return True  # no size wherever it is placed
    if slide is None or off is None:
        return False
    try:
        x, y = _number(off, "off", "x"), _number(off, "off", "y")
        box = _turned((x, y, x + w, y + h), xfrms[0], (x + w / 2, y + h / 2))
        for group in reversed(groups):
            if group.place is None:
                return False
            box = group.place(box)
    except ValueError:
        return False
    if not all(math.isfinite(v) for v in box):
        return False  # a place past any number PowerPoint draws at is not known
    x0, y0, x1, y1 = box
    return x1 <= 0 or y1 <= 0 or x0 >= slide[0] or y0 >= slide[1]


# --- how large a run is (CRL-286) ---------------------------------------------------------------

_RUN_SIZE = etree.XPath("./a:rPr/@sz", namespaces=_NS)
_LEVEL = etree.XPath("./a:pPr/@lvl", namespaces=_NS)
_LIST_STYLE = etree.XPath("./p:txBody/a:lstStyle", namespaces=_NS)
_CELL_LIST_STYLE = etree.XPath("./a:txBody/a:lstStyle", namespaces=_NS)
_LEVEL_SIZES = [etree.XPath(f"./a:lvl{n}pPr/a:defRPr/@sz", namespaces=_NS) for n in range(1, 10)]
_DEFAULT_SIZE = etree.XPath("./a:defPPr/a:defRPr/@sz", namespaces=_NS)
_TITLE_STYLE = etree.XPath("./p:txStyles/p:titleStyle", namespaces=_NS)
_BODY_STYLE = etree.XPath("./p:txStyles/p:bodyStyle", namespaces=_NS)
_DEFAULT_STYLE = etree.XPath("./p:defaultTextStyle", namespaces=_NS)
_BREAK = f"{{{_A_NS}}}br"


def _size(value: Any) -> float | None:
    """A size in hundredths of a point, in points; None for an unreadable one, and infinite for
    one past any float."""
    try:
        hundredths = int(value)
    except ValueError:
        return None
    try:
        return hundredths / 100
    except OverflowError:
        return math.inf if hundredths > 0 else -math.inf


def _list_size(styles: Any, level: int) -> float | None:
    """The size a list style (`a:lstStyle`, a master's text style or the deck's default) gives
    a paragraph at `level`: its level's, or else its default paragraph's."""
    for size_at in (_LEVEL_SIZES[level], _DEFAULT_SIZE):
        for value in size_at(styles):
            if (size := _size(value)) is not None:
                return size
    return None


class _Sizes:
    """The list styles a frame's runs inherit their size from, nearest first."""

    def __init__(self, styles: list[Any]) -> None:
        self.styles = styles

    def hidden(self, run: Any, paragraph: Any) -> bool:
        """The run is sized at or below the hidden size; one with no size known is visible."""
        size = next((s for v in _RUN_SIZE(run) if (s := _size(v)) is not None), None)
        if size is None:
            try:
                level = int((_LEVEL(paragraph) or ["0"])[0])
            except ValueError:
                level = 0
            level = min(max(level, 0), 8)
            found = (_list_size(s, level) for s in self.styles)
            size = next((s for s in found if s is not None), None)
        return size is not None and size <= HIDDEN_FONT_SIZE


class _Inherited:
    """What a slide's shapes inherit from: a placeholder its layout's and master's placeholder
    (place, size and list styles) and the master's title or body style; any other shape the
    deck's default text style. `found` holds each layout's and master's placeholders, read once
    for the deck."""

    def __init__(self, deck: Any, slide: Any, found: dict[Any, Any]) -> None:
        try:
            layout = slide.slide_layout._element
            master = slide.slide_layout.slide_master._element
            if layout not in found:
                found[layout] = _layout_placeholders(layout)
            if master not in found:
                found[master] = _master_placeholders(master)
        except Exception:  # no layout or master, a part of another kind or with no shape tree
            layout = master = None
        self.layout: dict[int, Any] = found[layout] if layout is not None else {}
        self.master: dict[str, Any] = found[master] if master is not None else {}
        self.title = _TITLE_STYLE(master) if master is not None else []
        self.body = _BODY_STYLE(master) if master is not None else []
        self.default = _DEFAULT_STYLE(deck._element)

    def lineage(self, element: Any) -> list[Any]:
        """The shape's element, then for a placeholder the layout's placeholder of its `idx` and
        the master's that one inherits from by type, as python-pptx finds them."""
        found = [element]
        ph = _PH(element)
        idx = _ph_idx(ph[0]) if ph else None
        layout = self.layout.get(idx) if idx is not None else None
        if layout is not None:
            found.append(layout)
            kind = _MASTER_TYPE.get(_PH(layout)[0].get("type", "obj"))
            master = self.master.get(kind) if kind is not None else None
            if master is not None:
                found.append(master)
        return found

    def sizes(self, shape: Any, lineage: list[Any]) -> _Sizes:
        styles = [style for e in lineage for style in _LIST_STYLE(e)]
        if shape.is_placeholder:
            styles += self.title if _kind(shape) is BlockKind.HEADING else self.body
        else:
            styles += self.default
        return _Sizes(styles)

    def cell(self, cell: Any) -> _Sizes:
        """A table cell's: its own list style, then the deck's default text style."""
        return _Sizes([*_CELL_LIST_STYLE(cell._tc), *self.default])


def _split(frame: Any, sizes: _Sizes) -> tuple[str, str]:
    """The frame's visible text, as `TextFrame.text` reads it, and the text of its runs sized
    at or below the hidden size: each stretch of consecutive such runs, joined by spaces."""
    visible: list[str] = []
    hidden: list[list[str]] = []
    for paragraph in frame._txBody.p_lst:
        shown: list[str] = []
        was_hidden = False
        for child in paragraph.content_children:  # runs, fields and line breaks
            is_hidden = child.tag != _BREAK and sizes.hidden(child, paragraph)
            if is_hidden:
                if not was_hidden:
                    hidden.append([])
                hidden[-1].append(child.text)
            else:
                shown.append(child.text)
            was_hidden = is_hidden
        visible.append("".join(shown))
    stretches = ("".join(h).strip() for h in hidden)
    return "\n".join(visible), " ".join(h for h in stretches if h)


def _blob(picture: Any) -> bytes | None:
    """A picture's bytes; None for one linked from outside the deck."""
    try:
        return picture.image.blob
    except Exception:  # python-pptx raises several unrelated types for a missing image
        return None


class _Slide(NamedTuple):
    """What a slide's shapes are read against: the slides' size and the styles they inherit."""

    size: tuple[int, int] | None
    inherited: _Inherited


def _frame_items(
    kind: BlockKind, frame: Any, locator: str, hidden: bool, sizes: _Sizes
) -> list[tuple[Item, bool]]:
    """A text frame's item, then the item of its text sized to nothing, hidden; a hidden frame
    gives one hidden item of all its text."""
    if hidden:
        return [((kind, frame.text, locator), True)]
    text, tiny = _split(frame, sizes)
    items: list[tuple[Item, bool]] = [((kind, text, locator), False)]
    if tiny:
        items.append(((BlockKind.PARAGRAPH, tiny, locator), True))
    return items


def _shape_items(
    shapes: Any,
    locator: str,
    pictures: dict[str, bytes | None],
    slide: _Slide,
    hidden: bool = False,
    groups: tuple[_Group, ...] = (),
) -> list[tuple[Item, bool]]:
    """Each text frame's item and whether it is hidden: a hidden group hides what it holds, and
    a shape off the slide or of no size is hidden (CRL-286). `groups` place the shapes on the
    slide, outermost first. A picture gives an item with no text located at it, and its bytes in
    `pictures` (CRL-174)."""
    items: list[tuple[Item, bool]] = []
    for shape in shapes:
        shape_hidden = hidden or _is_hidden(shape)
        if isinstance(shape, GroupShape):
            inner = (*groups, _group(shape._element))
            items += _shape_items(shape.shapes, locator, pictures, slide, shape_hidden, inner)
            continue
        lineage = slide.inherited.lineage(shape._element)
        shape_hidden = shape_hidden or _off_or_flat(lineage, groups, slide.size)
        if shape_kind(shape._element) == "picture":
            at = f"{locator}/image:{len(pictures) + 1}"
            pictures[at] = _blob(shape)
            items.append(((BlockKind.PARAGRAPH, "", at), shape_hidden))
        elif shape.has_table:
            for row in shape.table.rows:
                for cell in row.cells:
                    if not cell.is_spanned:  # a merged cell's text is its origin cell's
                        sizes = slide.inherited.cell(cell)
                        items += _frame_items(
                            BlockKind.TABLE_CELL, cell.text_frame, locator, shape_hidden, sizes
                        )
        elif shape.has_text_frame:
            sizes = slide.inherited.sizes(shape, lineage)
            items += _frame_items(_kind(shape), shape.text_frame, locator, shape_hidden, sizes)
    return items


def _content_types(data: bytes) -> tuple[dict[str, str], dict[str, str]]:
    """The package's content types, by extension and by part name, both lowercased as python-pptx
    reads them; unreadable ones give none, and python-pptx refuses the deck."""
    try:
        types = etree.fromstring(data, _CT_PARSER)
    except etree.XMLSyntaxError:
        return {}, {}
    defaults = {
        e.get("Extension", "").lower(): e.get("ContentType", "")
        for e in types.iter(_CT_NS + "Default")
    }
    overrides = {
        e.get("PartName", "").lower(): e.get("ContentType", "")
        for e in types.iter(_CT_NS + "Override")
    }
    return defaults, overrides


def _check_xml(path: Path) -> None:
    """Refuse a deck whose XML would hold the reader past its bound before python-pptx parses it
    (CRL-177). A part is XML when its name or its content type says so: the content types decide
    how python-pptx reads a part, whatever it is called. `check_package` has refused a file that
    is not a zip."""
    defaults: dict[str, str] = {}
    overrides: dict[str, str] = {}
    with zipfile.ZipFile(path) as archive:
        parts = archive.infolist()
        for part in parts:  # an oversized one is refused below, unread: its name ends in .xml
            if part.filename == "[Content_Types].xml" and part.file_size <= MAX_XML_PART_BYTES:
                defaults, overrides = _content_types(archive.read(part))

    def is_xml(part: zipfile.ZipInfo) -> bool:
        name = part.filename.lower()
        ext = posixpath.splitext(name)[1].removeprefix(".")  # as python-pptx's PackURI.ext
        content_type = overrides.get("/" + name) or defaults.get(ext, "")
        return name.endswith((".xml", ".rels")) or content_type.endswith("xml")

    xml = [p for p in parts if is_xml(p)]
    if any(p.file_size > MAX_XML_PART_BYTES for p in xml):
        raise IngestError(
            f"{path.name} has a slide or other part that unpacks to more than "
            f"{MAX_XML_PART_BYTES // _MB} MB; split it into smaller files and retry"
        )
    if sum(p.file_size for p in xml) > MAX_XML_BYTES:
        raise IngestError(
            f"{path.name} unpacks to more than {MAX_XML_BYTES // _MB} MB of slides and other XML; "
            "split it into smaller files and retry"
        )


def _slide_size(deck: Any) -> tuple[int, int] | None:
    """The slides' width and height; None when the deck sets none PowerPoint would draw."""
    try:
        width, height = deck.slide_width, deck.slide_height
    except ValueError:
        return None
    if not width or not height or width < 0 or height < 0:
        return None
    return width, height


class PptxIngestor:
    format = "pptx"
    extensions = (".pptx",)

    def __init__(self, ocr: OcrSettings | None = None) -> None:
        self.ocr = ocr  # None: ingest.ocr is off, and pictures are not read

    def ingest(self, path: Path) -> SourceDocument:
        check_package(path, "PPTX")
        _check_xml(path)
        try:
            deck = Presentation(str(path))
        except Exception as e:  # python-pptx raises several unrelated types for bad files
            reason = error_reason(e).replace(str(path), path.name)
            raise IngestError(f"{path.name} is not a readable PPTX file ({reason})") from e
        items: list[Item] = []
        hidden: set[int] = set()
        pictures: dict[str, bytes | None] = {}
        size = _slide_size(deck)
        placeholders: dict[Any, Any] = {}  # each layout's and master's, read once
        for number, slide in enumerate(deck.slides, start=1):
            on_slide: dict[str, bytes | None] = {}
            read_against = _Slide(size, _Inherited(deck, slide, placeholders))
            found = _shape_items(slide.shapes, f"slide:{number}", on_slide, read_against)
            pictures |= on_slide
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
                notes = slide.notes_slide.notes_text_frame.text
                found.append(((BlockKind.PARAGRAPH, notes, f"slide:{number}/notes"), False))
            slide_hidden = slide._element.get("show") in ("0", "false")
            for (kind, text, locator), shape_hidden in found:
                if text.strip() or locator in on_slide:  # a picture's item has no text
                    if slide_hidden or shape_hidden:
                        hidden.add(len(items))
                    items.append((kind, text.strip(), locator))
        read = read_pictures(path.name, list(pictures.items()), self.ocr)
        items, hidden, ocr = place_pictures(items, hidden, read)
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=file_sha256(path),
            blocks=make_blocks(str(path), items, hidden, ocr),
            notices=pptx_notices(deck, len(read)),
        )
