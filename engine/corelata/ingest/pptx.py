"""PPTX ingestion (CRL-142): one unit per text frame in each slide's reading order (titles as
headings, each table cell a unit of its own, grouped shapes in place), located `slide:N`, then
the slide's speaker notes, located `slide:N/notes`. With `ingest.ocr: auto`, each paragraph OCR
finds in a picture is a unit in the picture's place, located `slide:N/image:K` (its K-th picture)
and marked as OCR text (CRL-174). The text of a slide hidden from the slide show and of a shape
hidden on its slide is marked hidden (CRL-137): the trace keeps it and no model reads it. Pictures
not read, charts, SmartArt, embedded objects, video, audio and comments are not read; the upload's
notices report them (CRL-208, `ingest.notices`)."""

import posixpath
import zipfile
from pathlib import Path
from typing import Any

from lxml import etree
from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER
from pptx.shapes.group import GroupShape

from corelata.ingest.base import IngestError, check_package, error_reason, file_sha256, make_blocks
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


def _blob(picture: Any) -> bytes | None:
    """A picture's bytes; None for one linked from outside the deck."""
    try:
        return picture.image.blob
    except Exception:  # python-pptx raises several unrelated types for a missing image
        return None


def _shape_items(
    shapes: Any, locator: str, pictures: dict[str, bytes | None], hidden: bool = False
) -> list[tuple[Item, bool]]:
    """Each text frame's item and whether it is hidden: a hidden group hides what it holds. A
    picture gives an item with no text located at it, and its bytes in `pictures` (CRL-174)."""
    items: list[tuple[Item, bool]] = []
    for shape in shapes:
        shape_hidden = hidden or _is_hidden(shape)
        if isinstance(shape, GroupShape):
            items += _shape_items(shape.shapes, locator, pictures, shape_hidden)
        elif shape_kind(shape._element) == "picture":
            at = f"{locator}/image:{len(pictures) + 1}"
            pictures[at] = _blob(shape)
            items.append(((BlockKind.PARAGRAPH, "", at), shape_hidden))
        elif shape.has_table:
            for row in shape.table.rows:
                for cell in row.cells:
                    if not cell.is_spanned:  # a merged cell's text is its origin cell's
                        item = (BlockKind.TABLE_CELL, cell.text_frame.text, locator)
                        items.append((item, shape_hidden))
        elif shape.has_text_frame:
            items.append(((_kind(shape), shape.text_frame.text, locator), shape_hidden))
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
        for number, slide in enumerate(deck.slides, start=1):
            on_slide: dict[str, bytes | None] = {}
            found = _shape_items(slide.shapes, f"slide:{number}", on_slide)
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
