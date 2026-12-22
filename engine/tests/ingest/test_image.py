"""PNG and JPEG sources and picture decoding (CRL-174): Tesseract is replaced by a stub, as in
test_pdf.py, except in the one test against the real program."""

import io
import os
import shutil
import struct
import zlib

import pypdfium2 as pdfium
import pytest
from PIL import Image

from corelata.ingest import image as image_module
from corelata.ingest import ocr
from corelata.ingest.base import IngestError
from corelata.ingest.ocr import OcrError, OcrParagraph, OcrSettings, OcrUnavailableError
from corelata.ingest.registry import ingest_file
from corelata.ingest.units import ocr_note, ocr_picture_count, read_source
from corelata.testing.pdf import make_pdf
from tests.ingest.test_ocr import _word, tsv

PORT_TSV = tsv(
    _word(1, 1, 1, 1, "90", "Varna"),
    _word(1, 1, 1, 2, "70", "port"),
    _word(2, 1, 1, 1, "60", "Second"),
)


def png(size=(8, 8), mode="RGB", color="white", fmt="PNG") -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, format=fmt)
    return out.getvalue()


def stub_ocr(monkeypatch, tsv_text=PORT_TSV):
    """Tesseract "installed", reading every image as `tsv_text`; returns the images it read."""
    seen = []

    def read(image, languages):
        seen.append(image)
        return tsv_text

    monkeypatch.setattr(ocr, "tesseract_path", lambda: "/usr/bin/tesseract")
    monkeypatch.setattr(ocr, "read_image", read)
    monkeypatch.setattr("corelata.ingest.units.ocr_engine", lambda: "Tesseract 5.3.0")
    return seen


@pytest.mark.parametrize(
    ("name", "fmt", "format_"),
    [("scan.png", "PNG", "png"), ("photo.jpg", "JPEG", "jpeg"), ("photo.jpeg", "JPEG", "jpeg")],
)
def test_a_picture_file_becomes_units_of_ocr_text(tmp_path, monkeypatch, name, fmt, format_):
    seen = stub_ocr(monkeypatch)
    path = tmp_path / name
    path.write_bytes(png(fmt=fmt))
    source, notices = read_source("src1", path, ocr=OcrSettings(languages=("eng", "fra")))
    assert source.format == format_ and notices == []
    assert [(u.text, u.locator, u.meta) for u in source.units] == [
        ("Varna port", "image", {"ocr": True, "ocr_confidence": 80.0}),
        ("Second", "image", {"ocr": True, "ocr_confidence": 60.0}),
    ]
    assert source.provenance == {
        "ocr_pictures": ["image"],
        "ocr_languages": ["eng", "fra"],
        "ocr_engine": "Tesseract 5.3.0",
    }
    assert ocr_picture_count(source) == 1
    assert seen[0].startswith(b"P5\n8 8\n255\n")  # decoded to greyscale before Tesseract


def test_a_picture_needs_ocr_on_and_tesseract_installed(tmp_path, monkeypatch):
    path = tmp_path / "scan.png"
    path.write_bytes(png())
    with pytest.raises(IngestError) as e:
        ingest_file(path)
    assert str(e.value) == (
        "scan.png needs OCR (needs_ocr): a picture's text is read only by text recognition, "
        "which is off on this server (ingest.ocr); ask your administrator"
    )
    monkeypatch.setattr(ocr, "tesseract_path", lambda: None)
    with pytest.raises(IngestError) as e:
        ingest_file(path, ocr=OcrSettings())
    assert str(e.value) == (
        "scan.png needs OCR (needs_ocr): it is a picture, and the text recognition program "
        "(tesseract) is not installed on the server; ask your administrator to run corelata "
        "doctor"
    )


def test_a_picture_without_text_is_refused(tmp_path, monkeypatch):
    stub_ocr(monkeypatch, tsv(_word(1, 1, 1, 1, "10", " ")))
    path = tmp_path / "blank.png"
    path.write_bytes(png())
    with pytest.raises(IngestError) as e:
        ingest_file(path, ocr=OcrSettings())
    assert str(e.value) == (
        "blank.png contains no usable text: text recognition found none in the picture"
    )


def test_a_tesseract_failure_names_the_file(tmp_path, monkeypatch):
    stub_ocr(monkeypatch)

    def read(image, languages):
        raise OcrError("tesseract failed: Could not init")

    monkeypatch.setattr(ocr, "read_image", read)
    path = tmp_path / "scan.png"
    path.write_bytes(png())
    with pytest.raises(IngestError, match=r"^scan.png: text recognition failed: tesseract failed"):
        ingest_file(path, ocr=OcrSettings())


def _declared_png(width: int, height: int) -> bytes:
    """A PNG whose header declares `width` x `height` and holds no pixels: a decompression bomb's
    header, which Pillow reads without decoding anything."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


def test_size_and_pixel_limits_refuse_a_picture_before_it_is_decoded(tmp_path, monkeypatch):
    seen = stub_ocr(monkeypatch)
    bomb = tmp_path / "bomb.png"
    bomb.write_bytes(_declared_png(100_000, 100_000))  # past Pillow's own limit
    with pytest.raises(IngestError, match=r"^bomb.png has more than 40,000,000 pixels$"):
        ingest_file(bomb, ocr=OcrSettings())
    monkeypatch.setattr(ocr, "MAX_PICTURE_PIXELS", 63)
    wide = tmp_path / "wide.png"
    wide.write_bytes(png())  # 64 pixels
    with pytest.raises(IngestError, match=r"^wide.png has more than 63 pixels$"):
        ingest_file(wide, ocr=OcrSettings())
    monkeypatch.setattr(image_module, "MAX_PICTURE_BYTES", 10)  # the file is never read
    with pytest.raises(IngestError, match=r"^wide.png is larger than 0 MB$"):
        ingest_file(wide, ocr=OcrSettings())
    monkeypatch.setattr(ocr, "MAX_PICTURE_BYTES", 10)  # a picture inside a document
    with pytest.raises(ocr.PictureError, match=r"^is larger than 0 MB$"):
        ocr.picture_image(png())
    assert seen == []


@pytest.mark.parametrize("data", [b"not a picture", png()[:40], png(fmt="TIFF")])
def test_a_damaged_or_other_picture_is_not_readable(tmp_path, monkeypatch, data):
    stub_ocr(monkeypatch)
    path = tmp_path / "x.png"
    path.write_bytes(data)
    with pytest.raises(IngestError) as e:
        ingest_file(path, ocr=OcrSettings())
    assert str(e.value) == "x.png is not a readable PNG, JPEG, GIF or BMP picture"


def test_memory_errors_are_not_blamed_on_the_picture(monkeypatch):
    def full(*args, **kwargs):
        raise MemoryError

    monkeypatch.setattr(ocr.Image, "open", full)
    with pytest.raises(MemoryError):
        ocr.picture_image(png())


def test_transparent_pixels_are_read_as_white_paper():
    assert ocr.picture_image(png((2, 1), "RGBA", (0, 0, 0, 0))) == b"P5\n2 1\n255\n\xff\xff"
    palette = Image.new("P", (2, 1), 0)
    palette.info["transparency"] = 0
    out = io.BytesIO()
    palette.save(out, format="PNG", transparency=0)
    assert ocr.picture_image(out.getvalue()) == b"P5\n2 1\n255\n\xff\xff"
    assert ocr.picture_image(png((1, 1), "L", 0)) == b"P5\n1 1\n255\n\x00"  # opaque black


def test_a_picture_past_pillows_warning_limit_is_refused_for_its_pixels():
    # 100 million pixels: Pillow warns (an error under the tests' filterwarnings) rather than
    # refusing, and the answer is the same either way
    with pytest.raises(ocr.PictureError, match=r"^has more than 40,000,000 pixels$"):
        ocr.picture_image(_declared_png(10_000, 10_000))


def test_a_picture_is_turned_upright_by_its_exif_orientation_on_every_path():
    exif = Image.Exif()
    exif[0x0112] = 6  # rotated 90 degrees clockwise
    for mode, color in (("RGB", "black"), ("RGBA", (0, 0, 0, 255))):
        out = io.BytesIO()
        Image.new(mode, (3, 1), color).save(out, format="PNG", exif=exif.tobytes())
        assert ocr.picture_image(out.getvalue()) == b"P5\n1 3\n255\n\x00\x00\x00"


def test_16_bit_greyscale_is_scaled_not_clipped():
    picture = Image.new("I;16", (3, 1))
    picture.putpixel((1, 0), 128 * 257)
    picture.putpixel((2, 0), 65535)
    out = io.BytesIO()
    picture.save(out, format="PNG")
    assert ocr.picture_image(out.getvalue()) == b"P5\n3 1\n255\n\x00\x80\xff"


def test_ocr_pictures_skips_unreadable_ones_and_names_the_failing_one(monkeypatch):
    stub_ocr(monkeypatch)
    out = ocr.ocr_pictures([("slide:1/image:1", png()), ("slide:1/image:2", b"x")], OcrSettings())
    assert out == [[OcrParagraph("Varna port", 80.0), OcrParagraph("Second", 60.0)], None]

    def read(image, languages):
        raise OcrError("tesseract failed: exit 3")

    monkeypatch.setattr(ocr, "read_image", read)
    with pytest.raises(OcrError, match=r"^slide:2/image:1: tesseract failed: exit 3$"):
        ocr.ocr_pictures([("slide:2/image:1", png())], OcrSettings())
    monkeypatch.setattr(ocr, "tesseract_path", lambda: None)
    with pytest.raises(OcrUnavailableError):
        ocr.ocr_pictures([("image:1", png())], OcrSettings())


def test_the_ocr_note_names_pages_and_pictures():
    assert ocr_note(2) == "text recovered by OCR (2 pages)"
    assert ocr_note(0, 1) == "text recovered by OCR (1 picture)"
    assert ocr_note(1, 3) == "text recovered by OCR (1 page, 3 pictures)"


def scan_png(paragraphs: list[str], dpi: int = 200) -> bytes:
    """A text page rendered as a PNG: a photographed page Tesseract can read."""
    pdf = pdfium.PdfDocument(make_pdf([paragraphs]))
    try:
        picture = pdf[0].render(scale=dpi / 72, grayscale=True).to_pil()
    finally:
        pdf.close()
    out = io.BytesIO()
    picture.save(out, format="PNG")
    return out.getvalue()


# CI installs tesseract-ocr (ci.yml, engine job), so this never skips there.
_NO_TESSERACT = shutil.which("tesseract") is None and not os.environ.get("CI")


@pytest.mark.skipif(_NO_TESSERACT, reason="tesseract is not installed (CI installs it)")
def test_real_tesseract_reads_a_png(tmp_path):
    path = tmp_path / "scan.png"
    path.write_bytes(scan_png(["The port of Varna handled more containers in 2026."]))
    doc = ingest_file(path, ocr=OcrSettings())
    assert [b.text for b in doc.blocks] == ["The port of Varna handled more containers in 2026."]
    assert doc.blocks[0].provenance.ocr and doc.blocks[0].provenance.ocr_confidence > 80
