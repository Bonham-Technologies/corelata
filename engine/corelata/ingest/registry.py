"""Pick an ingestor by file extension; third parties add formats via corelata.ingestors."""

from importlib.metadata import entry_points
from pathlib import Path, PurePosixPath

from corelata.ingest.base import (
    MAX_UNITS,
    IngestError,
    Ingestor,
    UnsupportedFormatError,
    too_many_units,
)
from corelata.ingest.docx import DocxIngestor
from corelata.ingest.eml import EmlIngestor
from corelata.ingest.html import HtmlIngestor
from corelata.ingest.image import JpegIngestor, PngIngestor
from corelata.ingest.markdown import MarkdownIngestor
from corelata.ingest.msg import MsgIngestor
from corelata.ingest.ocr import OcrSettings
from corelata.ingest.pdf import PdfIngestor
from corelata.ingest.pptx import PptxIngestor
from corelata.ingest.tabular import CsvIngestor, JsonIngestor, XlsxIngestor
from corelata.ingest.transcript import SrtIngestor, VttIngestor
from corelata.ingest.txt import TextIngestor
from corelata.schema import BlockKind, SourceDocument
from corelata.text import clean_text

# A file type Corelata does not read, and the one to save it as (CRL-185). The web upload picker
# keeps the same table (SAVE_AS in web/src/pages/new/AddSources.tsx); test_registry pins the two.
SAVE_AS = {
    ".xls": ".xlsx",
    ".xlsm": ".xlsx",
    ".doc": ".docx",
    ".rtf": ".docx",
    ".ppt": ".pptx",
    ".pptm": ".pptx",
}


def available_ingestors(
    ocr: OcrSettings | None = None, *, max_units: int = MAX_UNITS
) -> list[Ingestor]:
    """`ocr`: the settings of `ingest.ocr: auto`, or None when it is off: it reads a PDF's scanned
    pages and the text in pictures (CRL-174). `max_units`:
    `ingest.max_units_per_source`, which the tabular formats and transcripts (CRL-177) and the
    HTML, EML, MSG (CRL-273) and PDF (CRL-279) readers stop reading at."""
    ingestors: list[Ingestor] = [
        TextIngestor(),
        MarkdownIngestor(),
        DocxIngestor(),
        HtmlIngestor(max_units),
        PdfIngestor(ocr, max_units),
        JsonIngestor(max_units),
        CsvIngestor(max_units),
        XlsxIngestor(max_units),
        PptxIngestor(ocr),
        EmlIngestor(max_units),
        MsgIngestor(max_units),
        PngIngestor(ocr),
        JpegIngestor(ocr),
        VttIngestor(max_units),
        SrtIngestor(max_units),
    ]
    ingestors += [ep.load()() for ep in entry_points(group="corelata.ingestors")]
    return ingestors


def check_extension(name: str) -> None:
    """Fail fast on a file name no ingestor handles (uploads have no path to check)."""
    ext = PurePosixPath(name).suffix.lower()
    ingestors = available_ingestors()
    if not any(ext in i.extensions for i in ingestors):
        if ext in SAVE_AS:
            raise UnsupportedFormatError(
                f"unsupported file type '{ext}'; save it as {SAVE_AS[ext]} and try again"
            )
        supported = sorted({e for i in ingestors for e in i.extensions})
        raise UnsupportedFormatError(
            f"unsupported file type '{ext or name}'; supported: {', '.join(supported)}"
        )


def check_supported(path: Path) -> None:
    """Fail fast on a missing file or an extension no ingestor handles."""
    if not path.is_file():
        raise IngestError(f"input file not found: {path}")
    check_extension(path.name)


def ingest_file(
    path: Path, *, ocr: OcrSettings | None = None, max_units: int = MAX_UNITS
) -> SourceDocument:
    """`max_units`: `ingest.max_units_per_source` (CRL-177); a file that gives more units than
    that, in any format, is refused."""
    check_supported(path)
    ext = path.suffix.lower()
    for ingestor in available_ingestors(ocr, max_units=max_units):
        if ext in ingestor.extensions:
            try:
                doc = ingestor.ingest(path)
            except OSError as e:
                raise IngestError(f"{path.name} cannot be read: {e.strerror or e}") from e
            except (IngestError, MemoryError):  # MemoryError: the server's state, not the file's
                raise
            except Exception as e:  # a parser's own failure is the file's: 422, not 500 (CRL-99)
                # The message goes to the client: name the file, never the server's path to it.
                detail = str(e).replace(str(path), path.name)
                reason = f"{type(e).__name__}: {detail}" if detail else type(e).__name__
                raise IngestError(f"{path.name} could not be read ({reason})") from e
            if sum(b.kind is not BlockKind.BREAK for b in doc.blocks) > max_units:
                raise too_many_units(path.name, max_units)
            if any(clean_text(b.text) != b.text for b in doc.blocks):  # NUL, form feeds, ...
                blocks = [b.model_copy(update={"text": clean_text(b.text)}) for b in doc.blocks]
                doc = doc.model_copy(update={"blocks": blocks})
            # text the document hides from its reader is no model's to read (CRL-137)
            if not any(
                b.kind is not BlockKind.BREAK and b.text.strip() and not b.provenance.hidden
                for b in doc.blocks
            ):
                raise IngestError(f"{path.name} contains no usable text")
            return doc
    raise AssertionError("unreachable")  # pragma: no cover - check_supported guarantees a match
