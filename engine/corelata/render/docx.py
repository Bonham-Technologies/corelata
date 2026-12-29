"""DOCX render (spec §9) with python-docx. A profile's reference document supplies styles,
headers, footers and page setup; otherwise python-docx's neutral default does. The reference's
own body content is dropped and the report appended, so a customer's template can carry a
logo in the header and the house heading styles without any text of its own leaking in."""

import io
import zipfile
from pathlib import Path

from docx import Document
from docx.document import Document as DocxDocument
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.section import _Footer, _Header
from docx.text.paragraph import Paragraph
from lxml import etree

from corelata.ingest.base import printable
from corelata.render.outline import Bullets, Heading, Marking, Para, Title, build_outline
from corelata.schema import Finding, Report, Source
from corelata.schema.challenge import Challenge
from corelata.standards.loader import DOCX_OPEN_ERRORS
from corelata.standards.schema import ProfileFormat, ResolvedPack


class RenderError(ValueError):
    """A render input the engine cannot use, e.g. an unreadable reference document."""


def _open(reference: Path | None) -> DocxDocument:
    if reference is None:
        return Document()
    try:
        doc = Document(str(reference))
    except DOCX_OPEN_ERRORS as e:
        raise RenderError(f"cannot open docx reference '{reference}': {e}") from e
    body = doc.element.body
    for child in list(body):
        if child.tag != qn("w:sectPr"):
            body.remove(child)
    return doc


def _styled(doc: DocxDocument, style: str) -> Paragraph:
    """A paragraph in `style`, or a Normal one when the reference lacks that style."""
    try:
        return doc.add_paragraph(style=style)
    except KeyError:
        return doc.add_paragraph()


def _heading(doc: DocxDocument, text: str, level: int) -> None:
    style = f"Heading {level}"
    p = _styled(doc, style)
    run = p.add_run(text)
    if p.style.name != style:
        run.bold = True


def _ids(p: Paragraph, claim_ids: tuple[str, ...], on: bool) -> None:
    if on and claim_ids:
        p.add_run(" " + printable(", ".join(claim_ids))).font.superscript = True


def _refs(p: Paragraph, refs: tuple[int, ...]) -> None:
    """Source reference numbers (CRL-96), superscript right after the text."""
    if refs:
        p.add_run(",".join(map(str, refs))).font.superscript = True


_NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "pic": "http://schemas.openxmlformats.org/drawingml/2006/picture",
    "v": "urn:schemas-microsoft-com:vml",
}
_RUNS = etree.XPath(".//w:r[not(ancestor::w:txbxContent)]", namespaces=_NS)
_IMAGE = etree.XPath(".//pic:pic | .//a:blip | .//v:imagedata", namespaces=_NS)
_TEXT_BOX = etree.XPath(".//w:txbxContent", namespaces=_NS)
_FIRST_PPR = etree.XPath("./w:p[1]/w:pPr", namespaces=_NS)


def _logo_runs(root: etree._Element) -> list[etree._Element]:
    """The part's picture runs (logos), stripped of any text; text boxes are never logos. A run
    child stays when it is the run's properties or when it holds a picture, whatever wraps it
    (`w:drawing`, `w:pict`, `mc:AlternateContent`, `w:object`)."""
    runs = [r for r in _RUNS(root) if _IMAGE(r) and not _TEXT_BOX(r)]
    for run in runs:
        for child in list(run):
            if child.tag != qn("w:rPr") and not _IMAGE(child):
                run.remove(child)
    return runs


def _mark_part(part: _Header | _Footer, text: str) -> None:
    """Replace a header or footer's content with one centred paragraph: its picture runs, then
    the marking in bold. Text anywhere else (content controls, tables, hyperlinks, fields, text
    boxes) goes, so no stale banner from the reference can sit beside the marking."""
    root = part._element
    logos = _logo_runs(root)
    ppr = _FIRST_PPR(root)
    for child in list(root):  # a header or footer holds only block content: drop all of it
        root.remove(child)
    p = part.add_paragraph()
    if ppr:
        p._p.insert(0, ppr[0])  # keep the template's paragraph style for the header line
    for run in logos:
        p._p.append(run)
    p.add_run(text).bold = True
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER


def _mark(doc: DocxDocument, text: str) -> None:
    """Set the handling marking, bold and centred, in every header and footer part."""
    even = doc.settings.odd_and_even_pages_header_footer
    for section in doc.sections:
        parts = [section.header, section.footer]
        if section.different_first_page_header_footer:
            parts += [section.first_page_header, section.first_page_footer]
        if even:
            parts += [section.even_page_header, section.even_page_footer]
        for part in parts:
            part.is_linked_to_previous = False
            _mark_part(part, text)


def _properties(doc: DocxDocument, title: str, fmt: ProfileFormat) -> None:
    """The document properties (CRL-172): title, and the profile's author, subject and language.
    The author replaces whatever the reference or python-docx's template carries; a language
    other than the default "en" also becomes the default run language (`w:lang` in the styles'
    run defaults), which a reference's own, more specific English variant otherwise keeps."""
    props = doc.core_properties
    props.title = title
    props.author = fmt.author
    props.subject = fmt.subject
    props.language = fmt.language
    if fmt.language == "en":
        return
    styles = doc.styles.element
    defaults = _child(styles, "w:docDefaults", before=None)
    rpr = _child(_child(defaults, "w:rPrDefault", before=None), "w:rPr", before=None)
    _child(rpr, "w:lang", before=_AFTER_LANG).set(qn("w:val"), fmt.language)


# The elements CT_RPr places after `w:lang` (ECMA-376 17.3.2.28): a new `w:lang` goes before them,
# since Word refuses a part whose children are out of schema order.
_AFTER_LANG = ("w:eastAsianLayout", "w:specVanish", "w:oMath", "w:rPrChange")


def _child(
    parent: etree._Element, tag: str, *, before: tuple[str, ...] | None = ()
) -> etree._Element:
    """`parent`'s `tag` child, added when it has none: first (`before=None`), or before the
    first of the `before` children it has, else last."""
    found = parent.find(qn(tag))
    if found is None:
        found = etree.Element(qn(tag))
        later = [i for i, c in enumerate(parent) if c.tag in {qn(t) for t in before or ()}]
        parent.insert(0 if before is None else (later[0] if later else len(parent)), found)
    return found


_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)


def _reproducible(data: bytes) -> bytes:
    """Rewrite the package with a fixed timestamp and creator system on every entry, keeping
    entry order, so the same inputs give the same bytes whenever and wherever they are rendered."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
        for info in src.infolist():
            fixed = zipfile.ZipInfo(info.filename, _ZIP_EPOCH)
            fixed.compress_type = zipfile.ZIP_DEFLATED
            fixed.external_attr = info.external_attr
            fixed.create_system = 3  # Unix, whatever platform renders it
            dst.writestr(fixed, src.read(info))
    return out.getvalue()


def render_docx(
    report: Report,
    pack: ResolvedPack,
    sources: list[Source],
    *,
    with_claim_ids: bool = False,
    open_findings: list[Finding] | None = None,
    production: list[str] | None = None,
    challenge: Challenge | None = None,
    reference: Path | None = None,
) -> bytes:
    doc = _open(reference)
    _properties(doc, printable(report.title), pack.format)
    marked = False
    for block in build_outline(
        report,
        pack,
        sources,
        open_findings=open_findings,
        production=production,
        challenge=challenge,
    ):
        match block:
            case Marking(text):
                if not marked:  # the marking lives in the header and footer, set once
                    _mark(doc, text)
                    marked = True
            case Title(text):
                _heading(doc, text, 1)
            case Heading():
                _heading(doc, block.label, 2)
            case Para(text, claim_ids, refs):
                p = doc.add_paragraph()
                p.add_run(text)
                _refs(p, refs)
                _ids(p, claim_ids, with_claim_ids)
            case Bullets(items, numbered=numbered):
                for n, item in enumerate(items, start=1):
                    if numbered:  # numbered in the text, so the numbers match the citations
                        p = doc.add_paragraph()
                        p.add_run(f"{n}. ")
                    else:
                        p = _styled(doc, "List Bullet")
                        if p.style.name != "List Bullet":
                            p.add_run("• ")
                    if item.lead:
                        p.add_run(f"{item.lead} ").bold = True
                    p.add_run(item.text)
                    _refs(p, item.refs)
                    _ids(p, item.claim_ids, with_claim_ids)
    buf = io.BytesIO()
    doc.save(buf)
    return _reproducible(buf.getvalue())
