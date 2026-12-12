"""The PDF render (CRL-172): PDF/UA-1 and PDF/A-2a, marked on every page, reproducible, and
fetching nothing. veraPDF validates `write_fixture_pdf.py`'s file in CI (`make pdf-validate`)."""

import io
import re
import sys
import time

import pypdfium2 as pdfium
import pytest
from lxml import html as lxml_html
from pdfminer.pdfdocument import PDFDocument
from pdfminer.pdfpage import PDFPage
from pdfminer.pdfparser import PDFParser
from pdfminer.pdftypes import PDFObjRef, PDFStream, resolve1
from pdfminer.psparser import PSLiteral

from corelata.render import pdf as pdf_mod
from corelata.render.docx import RenderError
from corelata.render.html import render_html
from corelata.render.outline import SourceRefs
from corelata.render.pdf import missing_glyphs, render_pdf
from corelata.schema import Paragraph, Section
from tests.render.fixtures import PACK, SOURCES, make_finding, make_report

pytestmark = pytest.mark.pdf  # every test here renders a PDF (CRL-224)

XMP = {
    "pdfaid": "http://www.aiim.org/pdfa/ns/id/",
    "pdfuaid": "http://www.aiim.org/pdfua/ns/id/",
}


@pytest.fixture(scope="module")
def short_pdf() -> bytes:
    return render_pdf(make_report(), PACK, SOURCES, open_findings=[make_finding()])


def long_report():
    words = "The port's container throughput rose again in the third quarter. " * 12
    sections = [
        Section(heading=f"Part {n}", paragraphs=[Paragraph(text=words, claim_ids=["c1"])] * 3)
        for n in range(1, 7)
    ]
    return make_report().model_copy(update={"analysis": sections})


@pytest.fixture(scope="module")
def long_pdf() -> bytes:
    return render_pdf(long_report(), PACK, SOURCES)


def _doc(data: bytes) -> PDFDocument:
    return PDFDocument(PDFParser(io.BytesIO(data)))


def _name(value: object) -> str:
    return value.name if isinstance(value, PSLiteral) else str(value)


def _struct_elements(doc: PDFDocument):
    """(type, element) for every structure element under the root, depth first."""
    stack = [resolve1(doc.catalog["StructTreeRoot"])]
    while stack:
        element = stack.pop()
        kids = resolve1(element.get("K", []))
        for kid in kids if isinstance(kids, list) else [kids]:
            kid = resolve1(kid)
            if isinstance(kid, dict) and "S" in kid:
                yield _name(kid["S"]), kid
                stack.append(kid)


def _tree_mcids(doc: PDFDocument) -> set[tuple[int, int]]:
    """(page object id, mcid) of every marked-content item the structure tree reaches."""
    out = set()
    for _, element in _struct_elements(doc):
        page = element.get("Pg")
        kids = resolve1(element.get("K", []))
        for kid in kids if isinstance(kids, list) else [kids]:
            if isinstance(kid, int) and isinstance(page, PDFObjRef):
                out.add((page.objid, kid))
    return out


def _streams(obj: object, seen: set[int]):
    """The content stream and every form XObject it draws, recursively."""
    stream = resolve1(obj)
    if not isinstance(stream, PDFStream) or id(stream) in seen:
        return
    seen.add(id(stream))
    yield stream
    for ref in (resolve1(resolve1(stream.get("Resources", {})).get("XObject", {}))).values():
        yield from _streams(ref, seen)


def _content_mcids(doc: PDFDocument) -> set[tuple[int, int]]:
    """(page object id, mcid) of every MCID in the pages' content and form XObjects."""
    out = set()
    for page in PDFPage.create_pages(doc):
        sources = [page.attrs["Contents"]]
        sources += list(resolve1(resolve1(page.resources).get("XObject", {})).values())
        seen: set[int] = set()
        for src in sources:
            for stream in _streams(src, seen):
                for m in re.finditer(rb"/MCID (\d+)", stream.get_data()):
                    out.add((page.pageid, int(m[1])))
    return out


def _data(page: PDFPage) -> bytes:
    return resolve1(page.attrs["Contents"]).get_data()


def _page_texts(data: bytes) -> list[str]:
    pdf = pdfium.PdfDocument(data)
    try:
        return [pdf[i].get_textpage().get_text_range() for i in range(len(pdf))]
    finally:
        pdf.close()


def test_pdf_declares_pdfa2a_and_pdfua1(short_pdf):
    assert short_pdf.startswith(b"%PDF-1.7")
    doc = _doc(short_pdf)
    catalog = doc.catalog
    xmp = resolve1(catalog["Metadata"]).get_data().decode()
    assert f'xmlns:pdfaid="{XMP["pdfaid"]}"' in xmp
    assert 'pdfaid:part="2"' in xmp and 'pdfaid:conformance="A"' in xmp
    assert 'pdfuaid:part="1"' in xmp
    assert "<pdfaSchema:prefix>pdfuaid</pdfaSchema:prefix>" in xmp  # PDF/A-2 6.6.2.3.2
    assert '<rdf:li xml:lang="x-default">Varna port</rdf:li>' in xmp  # dc:title
    assert "CreateDate" not in xmp and "ModifyDate" not in xmp
    assert resolve1(catalog["Lang"]) == b"en"
    assert resolve1(catalog["MarkInfo"])["Marked"] is True
    assert resolve1(catalog["ViewerPreferences"])["DisplayDocTitle"] is True
    info = doc.info[0]
    assert info["Title"] == b"Varna port"
    assert "CreationDate" not in info and "ModDate" not in info and "Author" not in info


def test_pdf_tags_headings_lists_and_links(short_pdf):
    kinds = {kind for kind, _ in _struct_elements(_doc(short_pdf))}
    assert {"H1", "H2", "L", "LI", "Link", "P"} <= kinds


def test_pdf_every_marked_content_item_is_in_the_tree_or_an_artifact(long_pdf):
    doc = _doc(long_pdf)
    assert _content_mcids(doc) == _tree_mcids(doc)
    pages = list(PDFPage.create_pages(doc))
    artifacts = sum(
        len(re.findall(rb"/Artifact\s+<</Type /Pagination>>\s+BDC", _data(p))) for p in pages
    )
    assert artifacts >= 3 * len(pages)  # top and bottom marking, page number


def test_pdf_marks_every_page_top_and_bottom_with_its_number(long_pdf):
    pdf = pdfium.PdfDocument(long_pdf)
    try:
        count = len(pdf)
        assert count >= 3
        for n in range(1, count + 1):
            page = pdf[n - 1]
            width, height = page.get_size()
            text = page.get_textpage()
            top = text.get_text_bounded(0, height - 60, width, height)
            bottom = text.get_text_bounded(0, 0, width, 60)
            assert top.strip() == "UNCLASSIFIED", n
            assert "UNCLASSIFIED" in bottom and f"page {n} of {count}" in bottom, n
    finally:
        pdf.close()


def test_pdf_source_references_link_to_the_numbered_sources_with_the_htmls_numbers(short_pdf):
    report = make_report()
    plain = render_html(report, PACK, SOURCES)
    linked = render_html(report, PACK, SOURCES, for_pdf=True)
    text = lxml_html.document_fromstring
    assert text(plain).body.text_content() == text(linked).body.text_content()
    assert '<sup class="source-refs"><a href="#source-1">1</a></sup>' in linked
    assert '<li id="source-1" ' in linked and '<li id="source-2" ' in linked
    assert 'id="source-' not in plain and "<a " not in plain
    doc = _doc(short_pdf)
    dests = set()
    for page in PDFPage.create_pages(doc):
        for annot in resolve1(page.annots) or []:
            annot = resolve1(annot)
            if _name(annot["Subtype"]) == "Link":
                dests.add(resolve1(annot["Dest"]))
                assert resolve1(annot["Contents"]) == b"Source 1"
    assert dests == {b"source-1"}
    cited = SourceRefs(report).of_claims(["c1"])
    assert cited == (1,)


def test_pdf_claim_ids_appear_only_on_request(short_pdf):
    without = "".join(_page_texts(short_pdf))
    with_ids = "".join(_page_texts(render_pdf(make_report(), PACK, SOURCES, with_claim_ids=True)))
    assert with_ids.count("c1") > without.count("c1")


def test_pdf_is_deterministic_across_time(monkeypatch, short_pdf):
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 7200)
    assert render_pdf(make_report(), PACK, SOURCES, open_findings=[make_finding()]) == short_pdf


def test_pdf_carries_the_profiles_language_author_and_subject():
    fmt = PACK.format.model_copy(update={"language": "fr", "author": "J2", "subject": "Ports"})
    data = render_pdf(make_report(), PACK.model_copy(update={"format": fmt}), SOURCES)
    doc = _doc(data)
    assert resolve1(doc.catalog["Lang"]) == b"fr"
    assert doc.info[0]["Author"] == b"J2" and doc.info[0]["Subject"] == b"Ports"


def test_pdf_without_weasyprint_is_a_render_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "corelata.render._weasy", None)
    with pytest.raises(RenderError, match="needs WeasyPrint and the Pango libraries"):
        render_pdf(make_report(), PACK, SOURCES)


def test_pdf_without_harfbuzz_subset_is_a_render_error(monkeypatch):
    from corelata.render import _weasy

    monkeypatch.setattr(_weasy, "HAS_HARFBUZZ_SUBSET", False)
    with pytest.raises(RenderError, match="libharfbuzz-subset0"):
        render_pdf(make_report(), PACK, SOURCES)


def test_pdf_fetches_nothing_but_its_fonts(monkeypatch, tmp_path):
    from corelata.render._weasy import Fetcher

    font = (pdf_mod.FONTS_DIR / pdf_mod.FONT_FILES[0]).resolve()
    fetcher = Fetcher(frozenset({font}))
    assert fetcher.fetch(font.as_uri()).read()[:4] == b"\x00\x01\x00\x00"
    for url in ("https://example.com/x.ttf", (tmp_path / "x.ttf").as_uri(), "data:,x"):
        with pytest.raises(ValueError, match="fetches nothing but its fonts"):
            fetcher.fetch(url)
    css = tmp_path / "print.css"
    css.write_text('@import url("https://example.com/evil.css");', encoding="utf-8")
    monkeypatch.setattr(pdf_mod, "PRINT_CSS_PATH", css)
    with pytest.raises(RenderError, match="refused https://example.com/evil.css"):
        render_pdf(make_report(), PACK, SOURCES)


def test_pdf_refuses_characters_its_fonts_lack():
    assert missing_glyphs("Varna — “port” · Ωμέγα Москва\n\t") == []
    assert missing_glyphs("港口 港 😀") == ["港", "口", "😀"]
    report = make_report().model_copy(update={"title": "瓦尔纳港"})
    with pytest.raises(RenderError, match=r"no glyph for U\+74E6 '瓦', U\+5C14 '尔'"):
        render_pdf(report, PACK, SOURCES)
    many = make_report().model_copy(update={"scope_note": "".join(map(chr, range(0x4E00, 0x4E0C)))})
    with pytest.raises(RenderError, match="and 2 more; export the DOCX or HTML instead"):
        render_pdf(many, PACK, SOURCES)
