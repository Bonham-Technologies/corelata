"""Source documents after ingestion (copied from Coglossa; segmentation dropped)."""

from enum import StrEnum

from pydantic import BaseModel, Field


class BlockKind(StrEnum):
    HEADING = "heading"
    PARAGRAPH = "paragraph"
    BREAK = "break"  # scene/section break marker; carries no translatable text
    LIST_ITEM = "list_item"
    TABLE_CELL = "table_cell"
    FOOTNOTE = "footnote"


class Provenance(BaseModel):
    source_path: str
    index: int  # ordinal of the block within the source file
    page: int | None = None
    locator: str | None = None  # format-specific, e.g. "table 2 row 1 col 3"
    ocr: bool = False  # the text was recovered by OCR from a scanned page (CRL-95)
    ocr_confidence: float | None = None  # mean Tesseract word confidence, 0 to 100
    # CRL-137: text the document hides from its reader (HTML `hidden`, `aria-hidden`, an inline
    # hiding style such as `display:none` or `font-size:0`; DOCX `w:vanish`): kept in the trace,
    # never sent to a model
    hidden: bool = False


class Block(BaseModel):
    id: str  # "b1", "b2", … in reading order
    kind: BlockKind
    text: str
    provenance: Provenance


class NoticeCode(StrEnum):
    """What an upload's file held that was not read (CRL-182), or was read in a way worth telling:
    a PDF's tables (CRL-279), a transcript read in an assumed charset (CRL-296)."""

    FORMULA_WITHOUT_VALUE = "formula_without_value"  # an XLSX formula cell with no saved value
    ATTACHMENTS_NOT_READ = "attachments_not_read"  # an EML's or MSG's attached files
    # an EML's pictures and other parts with nothing to read; an MSG's inline pictures
    PARTS_NOT_READ = "parts_not_read"
    # characters of an EML's, an MSG's or a transcript's text no charset could read (CRL-229)
    UNREADABLE_CHARACTERS = "unreadable_characters"
    # CRL-296: a transcript's characters read as Windows-1252, because the file is not UTF-8
    CHARSET_ASSUMED = "charset_assumed"
    # CRL-208: a DOCX's or PPTX's pictures, charts, SmartArt, embedded objects, video and audio
    OBJECTS_NOT_READ = "objects_not_read"
    # CRL-208: a DOCX's headers, footers, footnotes, text boxes and body text ingest does not read
    TEXT_PARTS_NOT_READ = "text_parts_not_read"
    COMMENTS_NOT_READ = "comments_not_read"  # CRL-208: a DOCX's or PPTX's comments and replies
    TABLES_FOUND = "tables_found"  # CRL-279: a PDF's tables, read one unit per row
    # CRL-279: a PDF's ruled tables read as paragraphs, and pages with ruling lines not searched
    TABLES_NOT_RECOGNISED = "tables_not_recognised"


class SourceNotice(BaseModel):
    """Something of a file the source was not read from, a PDF's tables and how they were read
    (CRL-279), or the charset a transcript was assumed to be in (CRL-296), as the upload's answer
    reports it (CRL-182): its code, how many there were, and the sentence a reader is shown."""

    code: NoticeCode
    count: int = Field(ge=1)
    text: str


class SourceDocument(BaseModel):
    source_path: str
    format: str
    sha256: str
    blocks: list[Block]
    # CRL-96: what the file says about itself, as hints for the report's source entry: "date"
    # (when it was issued, ISO 8601 where the file gives one) and "origin" (its author or
    # publisher). They become the source's provenance.
    meta: dict[str, str] = Field(default_factory=dict)
    # CRL-182: what the file held that was not read, and a PDF's tables (CRL-279), reported on the
    # upload's answer; never part of the source a run reads
    notices: list[SourceNotice] = Field(default_factory=list)
