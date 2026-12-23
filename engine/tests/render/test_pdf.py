"""The PDF render (CRL-172): PDF/UA-1 and PDF/A-2a, marked on every page, reproducible, and
fetching nothing. veraPDF validates `write_fixture_pdf.py`'s file in CI (`make pdf-validate`)."""

import io
import re
import subprocess
import sys
import time

import docx
import pypdfium2 as pdfium
import pytest
from fontTools.ttLib import TTFont
from lxml import html as lxml_html
from pdfminer.pdfdocument import PDFDocument
from pdfminer.pdfpage import PDFPage
from pdfminer.pdfparser import PDFParser
from pdfminer.pdftypes import PDFObjRef, PDFStream, resolve1
from pdfminer.psparser import PSLiteral

from corelata.render import pdf as pdf_mod
from corelata.render.docx import RenderError, render_docx
from corelata.render.html import render_html
from corelata.render.markdown import render_markdown
from corelata.render.outline import SourceRefs, source_line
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


# CRL-209: the symbols the two vendored subsets add, and the bullet Word's Symbol font leaves in
# pasted lists (U+F0B7), which the PDF draws as U+2022.
SYMBOLS = "→ ≤ ≥ ✓ ✕ ■ ● ◆ ▪ ◦"
WORD_BULLET = "\uf0b7"


def symbol_section() -> Section:
    """The listed symbols in a heading (bold: the subsets have one weight, so bold is
    synthesised) and in body text, with a Word bullet and a variation selector (CRL-283)."""
    return Section(
        heading=f"Throughput {SYMBOLS}",
        paragraphs=[
            Paragraph(text=f"{WORD_BULLET} Berths 3 → 5; draft ≤ 12 m, ≥ 9 m.", claim_ids=["c1"]),
            Paragraph(
                text=f"Checked ✓, ✔\ufe0f, refused ✕; bullets ■ ● ◆ ▪ ◦ {SYMBOLS}.",
                claim_ids=["c1"],
            ),
        ],
    )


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


# As Python does when its OpenSSL runs in FIPS mode (`make fips-test` runs with the real one).
_RENDER_WITHOUT_MD5 = """
import hashlib, sys
real = hashlib.md5
def md5(data=b"", *, usedforsecurity=True):
    if usedforsecurity:
        raise ValueError("[digital envelope routines] unsupported")
    return real(data, usedforsecurity=False)
hashlib.md5 = md5
from corelata.render.pdf import render_pdf
from tests.render.fixtures import PACK, SOURCES, make_finding, make_report
data = render_pdf(make_report(), PACK, SOURCES, open_findings=[make_finding()])
sys.stdout.buffer.write(data)
"""


def test_pdf_renders_to_the_same_bytes_where_md5_is_refused_for_security(short_pdf):
    run = subprocess.run([sys.executable, "-c", _RENDER_WITHOUT_MD5], capture_output=True)
    assert run.returncode == 0, run.stderr.decode()
    assert run.stdout == short_pdf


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
    assert missing_glyphs(f"{SYMBOLS} ← ↔ ⇒ ≠ ≈ ∞ ✔ ✗ □ ○ ◇ ▶ ☐ ☑ ★") == []
    assert missing_glyphs("港口 港 😀") == ["港", "口", "😀"]
    report = make_report().model_copy(update={"title": "瓦尔纳港"})
    with pytest.raises(RenderError, match=r"no glyph for U\+74E6 '瓦', U\+5C14 '尔'"):
        render_pdf(report, PACK, SOURCES)
    many = make_report().model_copy(update={"scope_note": "".join(map(chr, range(0x4E00, 0x4E0C)))})
    with pytest.raises(RenderError, match="and 2 more; export the DOCX or HTML instead"):
        render_pdf(many, PACK, SOURCES)


# CRL-283: what the web and phones put after a symbol to ask for its emoji or its text look
EMOJI_LOOK, TEXT_LOOK = "\ufe0f", "\ufe0e"


def _selector_report():
    text = f"Checked ✔{EMOJI_LOOK}, at risk ⚠{EMOJI_LOOK}, both ways ↔{TEXT_LOOK}."
    paragraph = Paragraph(text=f"{WORD_BULLET} {text}", claim_ids=["c1"])
    section = Section(heading=f"Status ✔{EMOJI_LOOK}", paragraphs=[paragraph])
    return make_report().model_copy(
        update={"title": f"Varna port ✔{EMOJI_LOOK}", "analysis": [section]}
    )


def test_pdf_draws_a_symbol_followed_by_a_variation_selector_with_its_own_fonts():
    report = _selector_report()
    data = render_pdf(report, PACK, SOURCES)
    drawn = [g for g in _glyphs_drawn(data) if g[1] in "✔⚠↔"]
    assert {char for _, char, _, _ in drawn} == set("✔⚠↔")
    assert all(family in VENDORED_FAMILIES and gid and ink for family, _, gid, ink in drawn)
    text = " ".join("".join(_page_texts(data)).split())
    assert "Checked ✔, at risk ⚠, both ways ↔." in text
    assert _doc(data).info[0]["Title"].decode("utf-16") == "Varna port ✔"
    assert report == _selector_report()  # the record keeps the source's characters


def test_pdf_refuses_an_emoji_with_a_variation_selector_naming_the_emoji_alone():
    report = make_report().model_copy(update={"scope_note": f"Weather 🌧{EMOJI_LOOK} at the port."})
    with pytest.raises(RenderError) as e:
        render_pdf(report, PACK, SOURCES)
    assert "no glyph for U+1F327 '🌧'; export" in str(e.value)
    assert "FE0F" not in str(e.value)


def test_the_other_exports_keep_the_selectors_and_word_bullets_the_pdf_leaves_out():
    """CRL-209 and CRL-283 change the page and title handed to WeasyPrint, and nothing else."""
    report = _selector_report()
    word = docx.Document(io.BytesIO(render_docx(report, PACK, SOURCES)))
    exports = {
        "docx": "\n".join(p.text for p in word.paragraphs),
        "html": render_html(report, PACK, SOURCES),
        "markdown": render_markdown(report, PACK, SOURCES),
    }
    kept = f"{WORD_BULLET} Checked ✔{EMOJI_LOOK}, at risk ⚠{EMOJI_LOOK}, both ways ↔{TEXT_LOOK}."
    for name, text in exports.items():
        assert kept in text, name
        assert f"Varna port ✔{EMOJI_LOOK}" in text, name


VENDORED_FAMILIES = {"Noto Serif", "Noto Sans", "Noto Sans Symbols 2", "Noto Sans Math"}


def _to_unicode(stream: PDFStream) -> dict[int, str]:
    """A ToUnicode CMap's bfchar and bfrange entries (two-byte codes, as WeasyPrint writes)."""
    text = stream.get_data().decode("latin-1")
    out: dict[int, str] = {}

    def uni(hexs: str) -> str:
        return bytes.fromhex(hexs).decode("utf-16-be")

    for block in re.findall(r"beginbfchar(.*?)endbfchar", text, re.S):
        for code, dst in re.findall(r"<([0-9a-fA-F]+)>\s*<([0-9a-fA-F]*)>", block):
            out[int(code, 16)] = uni(dst)
    for block in re.findall(r"beginbfrange(.*?)endbfrange", text, re.S):
        for lo, hi, dst in re.findall(
            r"<([0-9a-fA-F]+)>\s*<([0-9a-fA-F]+)>\s*<([0-9a-fA-F]+)>", block
        ):
            for i, code in enumerate(range(int(lo, 16), int(hi, 16) + 1)):
                out[code] = chr(ord(uni(dst)) + i)
    return out


def _glyphs_drawn(data: bytes) -> list[tuple[str, str, int, bool]]:
    """(embedded font's family, character, glyph id, has an outline) for every glyph a text
    operator in the pages' content shows, read from each font's program and ToUnicode map."""
    fonts: dict[str, tuple[str, TTFont, dict[int, int] | None, dict[int, str]]] = {}
    out = []
    for page in PDFPage.create_pages(_doc(data)):
        for name, ref in resolve1(resolve1(page.resources).get("Font", {})).items():
            font = resolve1(ref)
            cid_font = resolve1(resolve1(font["DescendantFonts"])[0])
            descriptor = resolve1(cid_font["FontDescriptor"])
            # a host font may be OpenType with CFF outlines (FontFile3), never one of ours
            embedded = resolve1(descriptor.get("FontFile2") or descriptor["FontFile3"])
            program = TTFont(io.BytesIO(embedded.get_data()))
            to_gid = resolve1(cid_font.get("CIDToGIDMap"))
            gids = None
            if isinstance(to_gid, PDFStream):
                raw = to_gid.get_data()
                gids = {i // 2: int.from_bytes(raw[i : i + 2]) for i in range(0, len(raw), 2)}
            family = program["name"].getDebugName(1)
            fonts[name] = (family, program, gids, _to_unicode(resolve1(font["ToUnicode"])))
        current = None
        for m in re.finditer(
            rb"/(\S+) [\d.]+ Tf|\[([^\]]*)\]\s*TJ|<([0-9a-fA-F]*)>\s*Tj", _data(page)
        ):
            if m[1]:
                current = fonts[m[1].decode()]
                continue
            assert current is not None
            family, program, gids, uni = current
            order = program.getGlyphOrder()
            for hexs in re.findall(rb"<([0-9a-fA-F]*)>", m[2] or b"<" + m[3] + b">"):
                for i in range(0, len(hexs), 4):
                    code = int(hexs[i : i + 4], 16)
                    gid = code if gids is None else gids.get(code, 0)
                    real = 0 < gid < len(order)
                    if real and "glyf" in program:
                        real = program["glyf"][order[gid]].numberOfContours != 0
                    out.append((family, uni.get(code, ""), gid, real))
    return out


def test_pdf_draws_arrows_comparisons_checks_and_bullets_with_its_own_fonts():
    title = f"Varna port {WORD_BULLET} berths"
    report = long_report().model_copy(update={"title": title, "analysis": [symbol_section()]})
    data = render_pdf(report, PACK, SOURCES)
    drawn = _glyphs_drawn(data)
    assert {family for family, *_ in drawn} <= VENDORED_FAMILIES  # never a host font
    for family, ch, gid, real in drawn:  # no .notdef, no glyph the program lacks
        assert gid > 0 and (real or ch.isspace()), (family, ch, gid)
    chars = {ch for _, ch, *_ in drawn}
    assert set(SYMBOLS.replace(" ", "")) | {"•"} <= chars
    assert WORD_BULLET not in chars  # the PDF draws Word's bullet as U+2022
    by_family = {ch: family for family, ch, *_ in drawn if not ch.isspace()}
    assert by_family["→"] == "Noto Sans Math" and by_family["✓"] == "Noto Sans Symbols 2"
    assert _doc(data).info[0]["Title"].decode("utf-16") == "Varna port • berths"
    texts = "".join(_page_texts(data))
    assert "→" in texts and "✓" in texts and WORD_BULLET not in texts


def test_pdf_symbol_subsets_keep_the_spaces_a_symbol_run_shapes():
    # A space between two symbols is shaped in the symbol's font; without a space glyph of its
    # own the PDF shows a glyph the program lacks (PDF/A-2 6.2.11.4.1, 6.2.11.8). Upstream Noto
    # Sans Symbols 2 has only U+0020 and U+00A0; Noto Sans Math also has the thin and
    # zero-width spaces.
    cmaps = {n: set(TTFont(pdf_mod.FONTS_DIR / n).getBestCmap()) for n in pdf_mod.FONT_FILES[4:]}
    assert set(cmaps) == {"NotoSansSymbols2-Subset.ttf", "NotoSansMath-Subset.ttf"}
    assert all({0x20, 0xA0} <= cmap for cmap in cmaps.values())
    assert {0x2009, 0x200A, 0x202F, 0x200B} <= cmaps["NotoSansMath-Subset.ttf"]
    # missing_glyphs exempts white space (str.isspace) and control characters (Cc) only: a
    # format character (Cf) such as U+200B is checked like any other, and passes because the
    # vendored fonts draw it; one they lack (U+061C, the Arabic letter mark) is refused.
    assert not "\u200b".isspace() and missing_glyphs("a\u200bb") == []
    assert missing_glyphs("a\u061cb") == ["\u061c"]


def test_the_pdf_writes_the_ics_line_of_the_packs_format():
    """CRL-278: the whole hash and the source descriptor last, a pipe in a name replaced."""
    fmt = PACK.format.model_copy(update={"citation_style": "ics206-01"})
    ics = PACK.model_copy(update={"format": fmt})
    sources = [SOURCES[0].model_copy(update={"name": "a|b.txt"}), SOURCES[1]]
    text = "".join("".join(_page_texts(render_pdf(make_report(), ics, sources))).split())
    line = source_line(make_report().sources[0], sources[0], "ics206-01")
    assert "Title: a b.txt | " in line and "".join(line.split()) in text
