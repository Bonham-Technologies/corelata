"""Builds small PDFs for tests: text pages (Helvetica, WinAnsi encoding), image-only
"scanned" pages and blank pages. Paragraphs are drawn 40 points apart, so pdfminer sees
each one as its own text box; "\\n" inside a paragraph starts a new line 14 points down.
A `Scan` page is a text page rendered to a greyscale picture: a scan Tesseract can read. A
`Table` among a page's paragraphs is drawn 18 points a row, ruled or only aligned, and a `Drawing`
page is a content stream of the test's own."""

import zlib
from dataclasses import dataclass

import pypdfium2 as pdfium

_LETTER = (0, 0, 612, 792)


@dataclass(frozen=True)
class Scan:
    """A scanned page showing `paragraphs`, laid out as a text page would be, at `dpi`."""

    paragraphs: tuple[str, ...]
    dpi: int = 200


@dataclass(frozen=True)
class Table:
    """A table's rows, its cells `width` points wide, "\n" in a cell starting a new line.
    `ruled`: a line around every cell; otherwise the text is only aligned."""

    rows: tuple[tuple[str, ...], ...]
    ruled: bool = True
    width: int = 120


@dataclass(frozen=True)
class Drawing:
    """A page drawn by `content`, a content stream (font /F1, picture /Im1). `forms`: content
    streams of its own form XObjects, which it draws as /Fm1, /Fm2 and so on."""

    content: bytes
    mediabox: tuple[int, int, int, int] = _LETTER
    rotate: int = 0
    forms: tuple[bytes, ...] = ()


def _scan_image(scan: Scan) -> bytes:
    """The page as a FlateDecode greyscale image XObject (deterministic for a pdfium build)."""
    pdf = pdfium.PdfDocument(make_pdf([list(scan.paragraphs)]))
    try:
        bitmap = pdf[0].render(scale=scan.dpi / 72, grayscale=True)
        w, h, stride = bitmap.width, bitmap.height, bitmap.stride
        raw = bytes(bitmap.buffer)
    finally:
        pdf.close()
    data = zlib.compress(b"".join(raw[i * stride : i * stride + w] for i in range(h)), 9)
    return (
        b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceGray "
        b"/BitsPerComponent 8 /Filter /FlateDecode /Length %d >>\nstream\n"
        % (w, h, len(data))
        + data
        + b"\nendstream"
    )


def _escape(text: str) -> bytes:
    raw = text.encode("cp1252")
    return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def table_stream(table: Table, y: int) -> tuple[bytes, int]:
    """The table's lines and text, its first row's text at height `y`, and the height below it."""
    text = [b"BT /F1 12 Tf 14 TL"]
    lines = []
    top = y + 13
    for row in table.rows:
        height = 4 + 14 * max(cell.count("\n") + 1 for cell in row)
        for i, cell in enumerate(row):
            x = 72 + i * table.width
            lines.append(b"%d %d %d %d re S" % (x, top - height, table.width, height))
            text.append(b"1 0 0 1 %d %d Tm" % (x + 4, top - 13))
            text += [b"(" + _escape(line) + b") Tj T*" for line in cell.split("\n")]
        top -= height
    return b"\n".join([*(lines if table.ruled else []), *text, b"ET"]), top - 40


def _text_stream(paragraphs: list[str | Table]) -> bytes:
    out = [b"BT /F1 12 Tf 14 TL"]
    y = 760
    for paragraph in paragraphs:
        if isinstance(paragraph, Table):
            drawn, y = table_stream(paragraph, y)
            out += [b"ET", drawn, b"BT /F1 12 Tf 14 TL"]
            continue
        lines = paragraph.split("\n")
        out.append(b"1 0 0 1 72 %d Tm" % y)
        for i, line in enumerate(lines):
            if i:
                out.append(b"T*")
            out.append(b"(" + _escape(line) + b") Tj")
        y -= 14 * len(lines) + 40
    out.append(b"ET")
    return b"\n".join(out)


_IMAGE_PAGE = b"q 200 0 0 200 100 400 cm /Im1 Do Q"
_SCAN_PAGE = b"q 612 0 0 792 0 0 cm /Im1 Do Q"


def make_pdf(pages: list[list[str | Table] | str | Scan | Drawing]) -> bytes:
    """pages: per page, a list of paragraphs and `Table`s, [] for a blank page, "image" for a page
    that shows a picture and has no text, a `Scan` of paragraphs (a scanned page) or a
    `Drawing`."""
    objects: list[bytes] = [b"", b""]  # 1: catalog, 2: page tree (filled in at the end)
    objects.append(
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
    )
    font = len(objects)
    objects.append(
        b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray "
        b"/BitsPerComponent 8 /Length 1 >>\nstream\n\x80\nendstream"
    )
    image = len(objects)
    kids = []
    for page in pages:
        picture, forms = image, b""
        if isinstance(page, Scan):
            objects.append(_scan_image(page))
            picture, content = len(objects), _SCAN_PAGE
        elif isinstance(page, Drawing):
            content = page.content
            for number, form in enumerate(page.forms, start=1):
                objects.append(
                    b"<< /Type /XObject /Subtype /Form /BBox [%d %d %d %d] /Resources << /Font "
                    b"<< /F1 %d 0 R >> >> /Length %d >>\nstream\n"
                    % (*page.mediabox, font, len(form))
                    + form
                    + b"\nendstream"
                )
                forms += b" /Fm%d %d 0 R" % (number, len(objects))
        else:
            content = _IMAGE_PAGE if page == "image" else _text_stream(list(page))
        objects.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
        stream = len(objects)
        box, rotate = (page.mediabox, page.rotate) if isinstance(page, Drawing) else (_LETTER, 0)
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [%d %d %d %d] /Rotate %d /Resources << /Font "
            b"<< /F1 %d 0 R >> /XObject << /Im1 %d 0 R%s >> >> /Contents %d 0 R >>"
            % (*box, rotate, font, picture, forms, stream)
        )
        kids.append(len(objects))
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (
        b" ".join(b"%d 0 R" % k for k in kids),
        len(kids),
    )
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)
