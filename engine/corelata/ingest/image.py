"""PNG and JPEG ingestion (CRL-174): the picture's text, read by Tesseract as a scanned PDF page
is (`corelata.ingest.ocr`, CRL-95). Each paragraph it finds becomes a block located `image` and
marked as OCR text with its mean confidence. It needs `ingest.ocr: auto`; with OCR off, or with
no Tesseract on the server, the file is refused with needs_ocr, and so is a picture too large to
decode or with no text Tesseract can find."""

from pathlib import Path

from corelata.ingest import ocr as ocr_module
from corelata.ingest.base import IngestError, file_sha256, make_blocks
from corelata.ingest.ocr import (
    MAX_PICTURE_BYTES,
    MAX_PICTURES,
    OcrError,
    OcrSettings,
    OcrUnavailableError,
    PictureError,
    ocr_pictures,
    read_picture,
)
from corelata.ingest.pdf import clean_text_box
from corelata.schema import BlockKind, SourceDocument

LOCATOR = "image"


class PngIngestor:
    format = "png"
    extensions = (".png",)

    def __init__(self, ocr: OcrSettings | None = None) -> None:
        self.ocr = ocr  # None: ingest.ocr is off

    def ingest(self, path: Path) -> SourceDocument:
        name = path.name
        if self.ocr is None:
            raise IngestError(
                f"{name} needs OCR (needs_ocr): a picture's text is read only by text "
                "recognition, which is off on this server (ingest.ocr); ask your administrator"
            )
        if ocr_module.tesseract_path() is None:
            raise IngestError(
                f"{name} needs OCR (needs_ocr): it is a picture, and the text recognition program "
                "(tesseract) is not installed on the server; ask your administrator to run "
                "corelata doctor"
            )
        if path.stat().st_size > MAX_PICTURE_BYTES:  # refused before it is read into memory
            raise IngestError(f"{name} is larger than {MAX_PICTURE_BYTES // (1024 * 1024)} MB")
        try:
            paragraphs = read_picture(path.read_bytes(), self.ocr.languages)
        except PictureError as e:
            raise IngestError(f"{name} {e}") from e
        except OcrError as e:
            raise IngestError(f"{name}: text recognition failed: {e}") from e
        texts = [(t, p.confidence) for p in paragraphs if (t := clean_text_box(p.text))]
        if not texts:
            raise IngestError(
                f"{name} contains no usable text: text recognition found none in the picture"
            )
        return SourceDocument(
            source_path=str(path),
            format=self.format,
            sha256=file_sha256(path),
            blocks=make_blocks(
                str(path),
                [(BlockKind.PARAGRAPH, text, LOCATOR) for text, _ in texts],
                ocr={i: confidence for i, (_, confidence) in enumerate(texts)},
            ),
        )


class JpegIngestor(PngIngestor):
    format = "jpeg"
    extensions = (".jpg", ".jpeg")


def read_pictures(
    name: str, pictures: list[tuple[str, bytes | None]], ocr: OcrSettings | None
) -> dict[str, list[tuple[str, float]]]:
    """The text OCR finds in a document's pictures `(locator, data)`, by locator (CRL-174): only
    under `ingest.ocr: auto` with Tesseract installed, and only the first `MAX_PICTURES` with
    data. A picture left out (a linked one, one past the cap, too large or not one Pillow decodes
    here) is not in the answer, and its document reports it as not read; one read with no text
    has no paragraphs. A Tesseract failure refuses the document, as on a scanned PDF page."""
    wanted = [(at, data) for at, data in pictures if data is not None][:MAX_PICTURES]
    if ocr is None or not wanted:
        return {}
    try:
        found = ocr_pictures(wanted, ocr)
    except OcrUnavailableError:  # the pictures stay unread, as with OCR off; doctor says why
        return {}
    except OcrError as e:
        raise IngestError(f"{name}: text recognition failed on {e}") from e
    return {
        at: [(t, p.confidence) for p in paragraphs if (t := clean_text_box(p.text))]
        for (at, _), paragraphs in zip(wanted, found, strict=True)
        if paragraphs is not None
    }


Item = tuple[BlockKind, str, str | None]


def place_pictures(
    items: list[Item], hidden: set[int], read: dict[str, list[tuple[str, float]]]
) -> tuple[list[Item], set[int], dict[int, float]]:
    """The items with each picture's item (no text, located at the picture) replaced by the
    paragraphs OCR read in it, hidden when the picture is; the new hidden indexes; and the OCR
    items' confidence by index, for `make_blocks`. A picture not read gives no item."""
    out: list[Item] = []
    out_hidden: set[int] = set()
    ocr: dict[int, float] = {}
    for i, (kind, text, locator) in enumerate(items):
        texts: list[tuple[str, float | None]] = [(text, None)] if text else []
        for one, confidence in texts or read.get(locator or "", []):
            if i in hidden:
                out_hidden.add(len(out))
            if confidence is not None:
                ocr[len(out)] = confidence
            out.append((kind, one, locator))
    return out, out_hidden, ocr
