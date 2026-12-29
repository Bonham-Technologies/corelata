"""CRL-307: a control character in a report's text, which Word and PDF files cannot hold, costs no
export: every render leaves it out or shows a space, and the report itself is not changed."""

import io

import pytest
from docx import Document
from pdfminer.high_level import extract_text

from corelata.ingest.base import printable
from corelata.render.docx import render_docx
from corelata.render.html import render_html
from corelata.render.markdown import render_markdown
from corelata.render.outline import build_outline
from corelata.render.pdf import render_pdf
from corelata.schema import Alternative, KeyJudgment, Paragraph, Quote, Report, Section, Source
from corelata.schema.challenge import Challenge, JudgmentChallenge
from tests.render.fixtures import PACK, SOURCES, make_finding, make_report

# Every C0 and C1 control character and DEL, less the tab, line feed and carriage return, which
# every format can hold.
CONTROLS = [chr(c) for c in (*range(0x20), *range(0x7F, 0xA0)) if chr(c) not in "\t\n\r"]
SPACES = "\x0b\x0c\x1c\x1d\x1e\x1f\x85"  # the ones Python reads as white space
ALL = "".join(CONTROLS)


def _marked(ch: str) -> tuple[Report, list[Source]]:
    """The fixture report and its sources with `ch` inside a word of each kind of text."""
    base = make_report()
    claim = base.claims[0].model_copy(
        update={"quotes": [Quote(ref="src1/u1", text=f"Grew{ch}quoted")]}
    )
    entry = base.sources[0].model_copy(
        update={
            "descriptor": f"open{ch}descriptor",
            "reliability_note": f"note{ch}reliable",
            "origin": f"Varna{ch}originator",
            "access": f"direct{ch}access",
        }
    )
    report = base.model_copy(
        update={
            "title": f"Varna{ch}title",
            "handling_marking": f"UNCLASSIFIED{ch}MARKING",
            "key_judgments": [
                KeyJudgment(
                    text=f"Capacity{ch}judged",
                    confidence=base.key_judgments[0].confidence,
                    claim_ids=["c1"],
                )
            ],
            "scope_note": f"Two{ch}scope",
            "sources": [entry, *base.sources[1:]],
            "analysis": [
                Section(
                    heading=f"Capacity{ch}heading",
                    paragraphs=[Paragraph(text=f"Grew{ch}body", claim_ids=["c1"])],
                )
            ],
            "alternatives": [
                Alternative(hypothesis=f"Flat{ch}hypothesis", assessment=f"Unlikely{ch}assessed")
            ],
            "gaps_and_indicators": [f"Berth{ch}gap"],
            "claims": [claim, *base.claims[1:]],
        }
    )
    source = SOURCES[0].model_copy(update={"name": f"a{ch}name.txt"})
    return report, [source, *SOURCES[1:]]


WORDS = [
    ("Varna", "title"),
    ("UNCLASSIFIED", "MARKING"),
    ("Capacity", "judged"),
    ("Two", "scope"),
    ("open", "descriptor"),
    ("note", "reliable"),
    ("Varna", "originator"),
    ("direct", "access"),
    ("Capacity", "heading"),
    ("Grew", "body"),
    ("Flat", "hypothesis"),
    ("Unlikely", "assessed"),
    ("Berth", "gap"),
    ("Grew", "quoted"),
    ("a", "name.txt"),
]


def _assert_clean(text: str, between: str) -> None:
    assert not set(text) & set(CONTROLS)
    for first, second in WORDS:
        assert f"{first}{between}{second}" in text


@pytest.mark.parametrize("ch", CONTROLS, ids=lambda c: f"U+{ord(c):04X}")
def test_a_control_character_anywhere_in_a_report_leaves_its_exports_whole(ch):
    report, sources = _marked(ch)
    between = " " if ch in SPACES else ""

    data = render_docx(report, PACK, sources, with_claim_ids=True)
    doc = Document(io.BytesIO(data))
    header = doc.sections[0].header.paragraphs[0].text
    _assert_clean("\n".join([header, *(p.text for p in doc.paragraphs)]), between)
    assert doc.core_properties.title == f"Varna{between}title"

    page = render_html(report, PACK, sources, with_claim_ids=True)
    _assert_clean(page, between)
    assert f"<title>Varna{between}title</title>" in page

    _assert_clean(render_markdown(report, PACK, sources, with_claim_ids=True), between)


@pytest.mark.pdf
@pytest.mark.parametrize("ch", ["\x00", "\x0b", "\x1b", "\x85", ALL], ids=ascii)
def test_a_control_character_leaves_the_pdf_whole(ch):
    report, sources = _marked(ch)
    between = " " if set(ch) & set(SPACES) else ""
    data = render_pdf(report, PACK, sources)
    text = " ".join(extract_text(io.BytesIO(data)).split())
    for first, second in WORDS:
        assert f"{first}{between}{second}" in text


def test_the_annex_the_findings_and_a_claims_id_are_cleaned_too():
    report = make_report()
    claims = [report.claims[0].model_copy(update={"id": "c\x0b1"}), *report.claims[1:]]
    judgment = report.key_judgments[0].model_copy(update={"claim_ids": ["c\x0b1"]})
    report = report.model_copy(update={"claims": claims, "key_judgments": [judgment]})
    challenge = Challenge(
        model="m\x01odel",
        judgments=[
            JudgmentChallenge(
                key_judgment=1, judgment="Capacity grew.", counter_case="The\x0bcounter-case."
            )
        ],
    )
    finding = make_finding().model_copy(update={"evidence": "No\x01 term."})
    data = render_docx(
        report,
        PACK,
        SOURCES,
        with_claim_ids=True,
        open_findings=[finding],
        production=["Models:\x0bone."],
        challenge=challenge,
    )
    text = "\n".join(p.text for p in Document(io.BytesIO(data)).paragraphs)
    for shown in ("(model)", "The counter-case.", "No term.", "Models: one.", "c 1"):
        assert shown in text


def test_the_report_and_its_sources_keep_what_the_model_wrote():
    report, sources = _marked("\x0b")
    before = report.model_dump_json(), [s.model_dump_json() for s in sources]
    render_html(report, PACK, sources)
    render_docx(report, PACK, sources)
    assert (report.model_dump_json(), [s.model_dump_json() for s in sources]) == before


def test_text_without_a_control_character_is_not_touched():
    kept = "Line one\nline two\r\n\tindented,  two spaces, caf\u00e9 \u00a0 \u2028 \ufe0f \uf0b7"
    assert printable(kept) == kept
    texts = [b.text for b in build_outline(make_report(), PACK, SOURCES) if hasattr(b, "text")]
    assert [printable(t) for t in texts] == texts
