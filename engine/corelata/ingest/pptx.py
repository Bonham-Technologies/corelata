"""PPTX ingestion (CRL-142): one unit per text frame in each slide's reading order (titles as
headings, each table cell a unit of its own, grouped shapes in place), located `slide:N`, then
the slide's speaker notes, located `slide:N/notes`. The text of a slide hidden from the slide show
and of a shape hidden on its slide is marked hidden (CRL-137): the trace keeps it and no model
reads it. Charts, SmartArt and pictures are not read."""

from pathlib import Path
from typing import Any

from lxml import etree
from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER
from pptx.shapes.group import GroupShape

from corelata.ingest.base import IngestError, check_package, error_reason, file_sha256, make_blocks
from corelata.schema import BlockKind, SourceDocument

Item = tuple[BlockKind, str, str | None]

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


def _shape_items(shapes: Any, locator: str, hidden: bool = False) -> list[tuple[Item, bool]]:
    """Each text frame's item and whether it is hidden: a hidden group hides what it holds."""
    items: list[tuple[Item, bool]] = []
    for shape in shapes:
        shape_hidden = hidden or _is_hidden(shape)
        if isinstance(shape, GroupShape):
            items += _shape_items(shape.shapes, locator, shape_hidden)
        elif shape.has_table:
            for row in shape.table.rows:
                for cell in row.cells:
                    if not cell.is_spanned:  # a merged cell's text is its origin cell's
                        item = (BlockKind.TABLE_CELL, cell.text_frame.text, locator)
                        items.append((item, shape_hidden))
        elif shape.has_text_frame:
            items.append(((_kind(shape), shape.text_frame.text, locator), shape_hidden))
    return items


class PptxIngestor:
    format = "pptx"
    extensions = (".pptx",)

    def ingest(self, path: Path) -> SourceDocument:
        check_package(path, "PPTX")
        try:
            deck = Presentation(str(path))
        except Exception as e:  # python-pptx raises several unrelated types for bad files
            reason = error_reason(e).replace(str(path), path.name)
            raise IngestError(f"{path.name} is not a readable PPTX file ({reason})") from e
        items: list[Item] = []
        hidden: set[int] = set()
        for number, slide in enumerate(deck.slides, start=1):
            found = _shape_items(slide.shapes, f"slide:{number}")
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
                notes = slide.notes_slide.notes_text_frame.text
                found.append(((BlockKind.PARAGRAPH, notes, f"slide:{number}/notes"), False))
            slide_hidden = slide._element.get("show") in ("0", "false")
            for (kind, text, locator), shape_hidden in found:
                if text.strip():
                    if slide_hidden or shape_hidden:
                        hidden.add(len(items))
                    items.append((kind, text.strip(), locator))
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=file_sha256(path),
            blocks=make_blocks(str(path), items, hidden),
        )
