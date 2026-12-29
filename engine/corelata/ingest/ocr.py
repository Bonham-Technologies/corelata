"""Offline OCR for scanned PDF pages (ingest.ocr, CRL-95) and pictures (CRL-174). A page with an
image and no text layer is rendered with pdfium and read by Tesseract, a page per CPU at a time.
A picture (a PNG or JPEG file, or one on a PPTX slide) is decoded by Pillow, only after its size
and its pixel count are checked against `MAX_PICTURE_BYTES` and `MAX_PICTURE_PIXELS`, and handed to
Tesseract as a greyscale PGM, as a page is. Tesseract's TSV output gives the paragraphs (its block
and paragraph numbers) and a confidence for every word, so each paragraph becomes one unit, as a
text box does on a page with a text layer, and carries the mean confidence of its words. Nothing
leaves the machine: the language packs are files on disk."""

import io
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageOps

TESSERACT = "tesseract"
DPI = 300  # Tesseract's own advice for printed text
MAX_SIDE_PX = 10_000  # a poster-sized page is rendered smaller, so memory stays bounded
PAGE_TIMEOUT_S = 300.0
# A picture is refused unread past these (CRL-174), before Pillow decodes it: a small compressed
# file can declare a huge image. 40 million pixels is a 7,300 x 5,500 photograph; decoded, it
# holds at most 160 MB (RGBA), and its greyscale copies bring the peak to about 370 MB, a picture
# per CPU at a time.
MAX_PICTURE_BYTES = 25 * 1024 * 1024
MAX_PICTURE_PIXELS = 40_000_000
# The most pictures of one document (a PPTX) that are read (CRL-174); the rest are reported unread.
MAX_PICTURES = 100
# The picture formats Pillow decodes here; any other (EMF, WMF, SVG, TIFF) is reported unread.
PICTURE_FORMATS = ("PNG", "JPEG", "GIF", "BMP")
_WORD = "5"  # TSV level of a word
_PAGE = "1"  # the row of the page itself, which has its size
# Tesseract skips a language it has no pack for and still exits 0 when another loaded; the
# page would then be read without it, so a missing pack is an error on every call.
_FAILED_LANGUAGE = re.compile(r"Failed loading language '([^']*)'")
# pdfium is not thread-safe: one page is rendered at a time; Tesseract runs in parallel.
_PDFIUM = threading.Lock()
# A page per CPU across every upload at once, so concurrent scans cannot oversubscribe the
# machine's CPUs or hold more page images in memory than it has CPUs.
_PAGE_SLOTS = threading.BoundedSemaphore(os.cpu_count() or 1)


@dataclass(frozen=True)
class OcrSettings:
    """`ingest.ocr: auto` with its languages, in Tesseract's codes joined by "+" on the call."""

    languages: tuple[str, ...] = ("eng",)


@dataclass(frozen=True)
class OcrParagraph:
    text: str  # the paragraph's lines joined by "\n", its words by " "
    confidence: float  # mean Tesseract word confidence, 0 to 100
    # its top and bottom, as shares of the page's height from the top (CRL-308); None: not known
    span: tuple[float, float] | None = None


class OcrError(Exception):
    """Text recognition could not read a page; the message is user-facing."""


class OcrUnavailableError(OcrError):
    """Tesseract is not installed on this machine."""


class PictureError(Exception):
    """A picture is not read: too large, too many pixels, or not one Pillow decodes here. The
    message completes "<name> ...", user-facing."""


def tesseract_path() -> str | None:
    return shutil.which(TESSERACT)


def _call(args: list[str], *, data: bytes | None = None, timeout: float) -> str:
    """Run Tesseract; OMP_THREAD_LIMIT=1 since pages already run in parallel."""
    exe = tesseract_path()
    if exe is None:
        raise OcrUnavailableError("tesseract is not installed")
    try:
        done = subprocess.run(
            [exe, *args],
            input=data,
            capture_output=True,
            timeout=timeout,
            env={**os.environ, "OMP_THREAD_LIMIT": "1"},
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise OcrError(f"tesseract did not finish within {timeout:g} s") from e
    stderr = done.stderr.decode("utf-8", "replace")
    if missing := _FAILED_LANGUAGE.findall(stderr):
        raise OcrError(f"tesseract has no language pack for {', '.join(missing)}")
    if done.returncode != 0:
        lines = stderr.strip().splitlines()
        raise OcrError(f"tesseract failed: {lines[-1] if lines else f'exit {done.returncode}'}")
    return done.stdout.decode("utf-8", "replace")


def tesseract_version() -> str:
    """ "5.3.0" from `tesseract --version`'s first line, "tesseract 5.3.0"."""
    first = _call(["--version"], timeout=30).strip().splitlines()[0]
    return first.removeprefix("tesseract").strip()


@lru_cache(maxsize=1)
def _version() -> str:
    return tesseract_version()


def ocr_engine() -> str:
    """ "Tesseract 5.3.0", the version asked once per process (CRL-278); "Tesseract" when it does
    not say, since the pages are read by then and the version is no reason to refuse them."""
    try:
        return f"Tesseract {_version()}"
    except (OcrError, OSError, IndexError):
        return "Tesseract"


def installed_languages() -> list[str]:
    """`tesseract --list-langs`: a heading line, then one language code per line."""
    lines = _call(["--list-langs"], timeout=30).strip().splitlines()
    return sorted(line.strip() for line in lines[1:] if line.strip())


def render_page(path: Path, number: int, dpi: int = DPI) -> bytes:
    """Page `number` (from 1) as a greyscale PGM image, which Tesseract reads from stdin."""
    with _PDFIUM:
        pdf = pdfium.PdfDocument(path)
        try:
            page = pdf[number - 1]
            width, height = page.get_size()
            scale = min(dpi / 72, MAX_SIDE_PX / max(width, height, 1))
            bitmap = page.render(scale=scale, grayscale=True)
            w, h, stride = bitmap.width, bitmap.height, bitmap.stride
            raw = bytes(bitmap.buffer)
        finally:
            pdf.close()
    rows = b"".join(raw[i * stride : i * stride + w] for i in range(h))  # drop row padding
    return b"P5\n%d %d\n255\n" % (w, h) + rows


def read_image(image: bytes, languages: tuple[str, ...]) -> str:
    """Tesseract's TSV for one page image. The seam the tests replace."""
    args = ["stdin", "stdout", "-l", "+".join(languages), "--dpi", str(DPI), "tsv"]
    return _call(args, data=image, timeout=PAGE_TIMEOUT_S)


def picture_image(data: bytes) -> bytes:
    """A picture as a greyscale PGM image, upright as its EXIF orientation says and on white where
    it is transparent. Its size and its pixel count, from its header, are checked first."""
    if len(data) > MAX_PICTURE_BYTES:
        raise PictureError(f"is larger than {MAX_PICTURE_BYTES // (1024 * 1024)} MB")
    try:
        with Image.open(io.BytesIO(data), formats=PICTURE_FORMATS) as image:
            width, height = image.size
            if width * height > MAX_PICTURE_PIXELS:
                raise PictureError(f"has more than {MAX_PICTURE_PIXELS:,} pixels")
            image.seek(0)  # the first frame of a GIF
            image.draft("L", image.size)  # a colour JPEG is decoded straight to greyscale
            grey = _grey_on_white(image)
            grey.info = dict(image.info)  # its EXIF (and XMP) orientation
        ImageOps.exif_transpose(grey, in_place=True)  # turned once it is greyscale: less memory
    except (PictureError, MemoryError):
        raise
    # Past Pillow's own limits, which it checks as it opens the picture, before the check above:
    # the warning is an error under the tests' `filterwarnings = error`, and only a warning here.
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as e:
        raise PictureError(f"has more than {MAX_PICTURE_PIXELS:,} pixels") from e
    except Exception as e:  # Pillow raises many unrelated types for a damaged picture
        raise PictureError("is not a readable PNG, JPEG, GIF or BMP picture") from e
    return b"P5\n%d %d\n255\n" % grey.size + grey.tobytes()


def _grey_on_white(image: Image.Image) -> Image.Image:
    """The decoded picture as 8-bit greyscale, transparent pixels on white paper. It makes one
    copy of at most two bytes a pixel beside the decoded picture, so a picture at the pixel cap
    stays within a few hundred MB."""
    if image.mode.startswith("I"):  # 16-bit greyscale: scaled, as a plain conversion clips at 255
        return image.point(lambda v: v / 257).convert("L")
    if "A" not in image.getbands() and "transparency" not in image.info:
        return image.convert("L")
    la = image.convert("LA")  # greyscale with its alpha, palette transparency included
    grey = Image.new("L", la.size, 255)
    grey.paste(la, (0, 0), la)  # the alpha band is the mask
    return grey


def read_picture(data: bytes, languages: tuple[str, ...]) -> list[OcrParagraph]:
    """One picture's paragraphs; PictureError when it is not read, OcrError when Tesseract fails."""
    with _PAGE_SLOTS:
        return parse_tsv(read_image(picture_image(data), languages))


def parse_tsv(tsv: str) -> list[OcrParagraph]:
    """The page's paragraphs in reading order: words grouped by (block, paragraph) and by line."""
    paragraphs: dict[tuple[str, str], dict[str, list[str]]] = {}
    confidences: dict[tuple[str, str], list[float]] = {}
    spans: dict[tuple[str, str], tuple[float, float]] = {}
    page_height = 0.0
    for row in tsv.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) >= 12 and cols[0] == _PAGE:
            page_height = float(cols[9])
        if len(cols) < 12 or cols[0] != _WORD or not cols[11].strip():
            continue
        key = (cols[2], cols[3])
        paragraphs.setdefault(key, {}).setdefault(cols[4], []).append(cols[11].strip())
        confidences.setdefault(key, []).append(max(float(cols[10]), 0.0))
        if page_height:
            top, bottom = float(cols[7]), float(cols[7]) + float(cols[9])
            above, below = spans.get(key, (1.0, 0.0))
            spans[key] = min(above, top / page_height), max(below, bottom / page_height)
    return [
        OcrParagraph(
            text="\n".join(" ".join(words) for words in lines.values()),
            confidence=round(sum(confidences[key]) / len(confidences[key]), 1),
            span=spans.get(key),
        )
        for key, lines in paragraphs.items()
    ]


def ocr_pages(path: Path, pages: list[int], settings: OcrSettings) -> dict[int, list[OcrParagraph]]:
    """Each of `pages` read by Tesseract, by page number. Raises OcrUnavailableError before any
    page is rendered when Tesseract is missing, and OcrError naming the first page that fails."""
    if tesseract_path() is None:
        raise OcrUnavailableError("tesseract is not installed")

    def one(number: int) -> list[OcrParagraph]:
        try:
            with _PAGE_SLOTS:
                return parse_tsv(read_image(render_page(path, number, DPI), settings.languages))
        except OcrError as e:
            raise OcrError(f"page {number}: {e}") from e

    return dict(zip(pages, _in_parallel(pages, one), strict=True))


def ocr_pictures(
    pictures: list[tuple[str, bytes]], settings: OcrSettings
) -> list[list[OcrParagraph] | None]:
    """Each `(locator, data)` picture's paragraphs, or None for one that is not read
    (PictureError). Raises OcrUnavailableError before any is decoded when Tesseract is missing,
    and OcrError naming the first picture Tesseract fails on."""
    if tesseract_path() is None:
        raise OcrUnavailableError("tesseract is not installed")

    def one(picture: tuple[str, bytes]) -> list[OcrParagraph] | None:
        locator, data = picture
        try:
            return read_picture(data, settings.languages)
        except PictureError:
            return None
        except OcrError as e:
            raise OcrError(f"{locator}: {e}") from e

    return _in_parallel(pictures, one)


def _in_parallel[T, R](items: list[T], one: Callable[[T], R]) -> list[R]:
    workers = max(1, min(len(items), os.cpu_count() or 1))  # an image per CPU at a time
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ocr")
    try:
        return list(pool.map(one, items))
    finally:  # after a failure, the images not yet started are not read
        pool.shutdown(wait=True, cancel_futures=True)
