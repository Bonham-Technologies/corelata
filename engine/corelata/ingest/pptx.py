"""PPTX ingestion (CRL-142): one unit per text frame in each slide's reading order (titles as
headings, each table cell a unit of its own, grouped shapes in place), located `slide:N`, then
the slide's speaker notes, located `slide:N/notes`. The text of a slide hidden from the slide show
is marked hidden (CRL-137): the trace keeps it and no model reads it. Charts, SmartArt and
pictures are not read."""

from pathlib import Path
from typing import Any

from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER
from pptx.shapes.group import GroupShape

from corelata.ingest.base import IngestError, check_package, error_reason, file_sha256, make_blocks
from corelata.schema import BlockKind, SourceDocument

Item = tuple[BlockKind, str, str | None]

_TITLES = frozenset({PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE})


def _kind(shape: Any) -> BlockKind:
    if shape.is_placeholder and shape.placeholder_format.type in _TITLES:
        return BlockKind.HEADING
    return BlockKind.PARAGRAPH


def _shape_items(shapes: Any, locator: str) -> list[Item]:
    items: list[Item] = []
    for shape in shapes:
        if isinstance(shape, GroupShape):
            items += _shape_items(shape.shapes, locator)
        elif shape.has_table:
            for row in shape.table.rows:
                for cell in row.cells:
                    if not cell.is_spanned:  # a merged cell's text is its origin cell's
                        items.append((BlockKind.TABLE_CELL, cell.text_frame.text, locator))
        elif shape.has_text_frame:
            items.append((_kind(shape), shape.text_frame.text, locator))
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
                found.append((BlockKind.PARAGRAPH, notes, f"slide:{number}/notes"))
            found = [(kind, text.strip(), locator) for kind, text, locator in found]
            found = [item for item in found if item[1]]
            if slide._element.get("show") in ("0", "false"):
                hidden.update(range(len(items), len(items) + len(found)))
            items += found
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=file_sha256(path),
            blocks=make_blocks(str(path), items, hidden),
        )
