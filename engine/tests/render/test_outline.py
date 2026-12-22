import io
from pathlib import Path

import lxml.html
from docx import Document

from corelata.render.docx import render_docx
from corelata.render.html import render_html
from corelata.render.markdown import render_markdown
from corelata.render.outline import (
    APPENDIX_TITLE,
    DEGRADATION_TITLE,
    Bullets,
    Heading,
    Item,
    Marking,
    Para,
    Title,
    build_outline,
    finding_line,
    source_line,
)
from corelata.schema import (
    Claim,
    ClaimKind,
    SourceEntry,
    SourceStatement,
    SourceSummaryStatement,
)
from corelata.standards.loader import pack_hash
from tests.render.fixtures import (
    NUMBERED,
    PACK,
    SOURCES,
    empty_lists_report,
    make_finding,
    make_report,
)

GOLDEN = Path(__file__).parent / "golden"


def check_golden(name: str, text: str) -> None:
    """First run writes the golden; review the file, then commit it. Later runs compare."""
    path = GOLDEN / name
    if not path.is_file():
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
    assert text == path.read_text(encoding="utf-8")


def test_outline_follows_template_order_with_marking_top_and_bottom():
    blocks = build_outline(make_report(), PACK, SOURCES)
    assert blocks[0] == Marking("UNCLASSIFIED") and blocks[-1] == Marking("UNCLASSIFIED")
    assert [b.kind for b in blocks] == [
        "marking",
        "title",
        "heading",
        "bullets",
        "heading",
        "para",
        "heading",
        "bullets",
        "heading",
        "para",
        "para",
        "para",
        "heading",
        "para",
        "heading",
        "bullets",
        "heading",
        "bullets",
        "marking",
    ]
    assert blocks[1] == Title("Varna port")
    headings = [b for b in blocks if isinstance(b, Heading)]
    assert [h.label for h in headings] == [
        "Key judgments",
        "Scope note",
        "Sources",
        "Source summary",
        "Capacity",
        "Alternatives considered",
        "Gaps and indicators",
    ]
    assert all(h.number is None for h in headings)
    kj = blocks[3]
    assert isinstance(kj, Bullets) and kj.role == "key_judgments"
    assert kj.items == (Item("Capacity grew.", "Moderate confidence.", ("c1",), (1,)),)
    assert blocks[5] == Para("Two sources.")
    sources = blocks[7]
    assert isinstance(sources, Bullets) and sources.numbered and len(sources.items) == 2
    assert blocks[9:12] == [
        Para("One official notice; one translation."),
        Para("Most important to the key judgments: a.txt.", refs=(1,)),
        Para("Neither source contradicts the other."),
    ]
    assert blocks[13] == Para("Grew 40 percent.", ("c1",), (1,))
    alts = blocks[15]
    assert alts.items == (Item("Unlikely.", "Flat.", ()),) and alts.role == "alternatives"
    assert blocks[17].items == (Item("Customs data."),) and blocks[17].role == "gaps"


def test_outline_numbers_headings_and_appends_open_findings():
    blocks = build_outline(
        make_report(), NUMBERED, SOURCES, open_findings=[make_finding(), make_finding("")]
    )
    labels = [b.label for b in blocks if isinstance(b, Heading)]
    assert labels[:2] == ["1. Key judgments", "2. Scope note"]
    assert labels[3:5] == ["4. Source summary", "5. Capacity"]
    assert labels[-1] == APPENDIX_TITLE  # the appendix is never numbered
    findings = blocks[-2]
    assert isinstance(findings, Bullets) and findings.role == "findings"
    assert findings.items == (
        Item("icd203.tc.8 (blocking): c9 has no evidence — Cite or remove."),
        Item("icd203.tc.8 (blocking): c9 has no evidence"),
    )
    assert blocks[-1] == Marking("UNCLASSIFIED")


def test_outline_without_open_findings_has_no_appendix():
    blocks = build_outline(make_report(), PACK, SOURCES, open_findings=[])
    assert all(not (isinstance(b, Heading) and b.text == APPENDIX_TITLE) for b in blocks)


def test_source_lines():
    entry = SourceEntry(source_id="src1", descriptor="open-source report", reliability_note="Now.")
    assert source_line(entry, SOURCES[0]) == "a.txt — open-source report; Now. (sha256 abcdef01)"
    cog = SourceEntry(source_id="src2", descriptor="translated document")
    assert (
        source_line(cog, SOURCES[1])
        == "b.json — translated document (sha256 ffffffff; Coglossa run run-42)"
    )
    missing = SourceEntry(source_id="src9", descriptor="social media post")
    assert source_line(missing, None) == "src9 — social media post (sha256 unknown)"
    no_run = SOURCES[1].model_copy(update={"provenance": {}})
    assert source_line(cog, no_run).endswith("Coglossa run unknown)")


def test_finding_line_with_and_without_recommendation():
    assert finding_line(make_finding()) == (
        "icd203.tc.8 (blocking): c9 has no evidence — Cite or remove."
    )
    assert finding_line(make_finding("")) == "icd203.tc.8 (blocking): c9 has no evidence"


def test_empty_lists_keep_headings_with_no_items():
    blocks = build_outline(empty_lists_report(), PACK, SOURCES)
    labels = [b.label for b in blocks if isinstance(b, Heading)]
    assert labels == [
        "Key judgments",
        "Scope note",
        "Sources",
        "Source summary",
        "Alternatives considered",
        "Gaps and indicators",
    ]
    empties = [b for b in blocks if isinstance(b, Bullets) and b.items == ()]
    assert [b.role for b in empties] == ["alternatives", "gaps"]


def test_source_details_lead_the_note_and_citations_name_each_source_once():
    entry = SourceEntry(
        source_id="src1",
        descriptor="open-source report",
        reliability_note="Now.",
        origin="Port of Varna",
        date_of_information="July 2026",
        access="direct",
    )
    assert source_line(entry, SOURCES[0]) == (
        "a.txt — open-source report; originator: Port of Varna; date of information: July 2026;"
        " access: direct; Now. (sha256 abcdef01)"
    )
    report = make_report().model_copy(
        update={
            "sources": list(reversed(make_report().sources)),  # src2 is now source 1
            "claims": [
                Claim(
                    id="c1",
                    text="Grew.",
                    kind=ClaimKind.FACT,
                    evidence=["src1/u1", "src2/u1", "src1/u2", "src9/u1", "bad"],
                )
            ],
        }
    )
    blocks = build_outline(report, PACK, SOURCES)
    assert Para("Grew 40 percent.", ("c1",), (1, 2)) in blocks


def test_a_summary_with_conflicts_cites_them_and_no_summary_has_no_section():
    summary = SourceSummaryStatement(
        strengths_and_weaknesses="",
        key_sources=[],
        corroboration="The two disagree.",
        conflicting_sources=["src2", "src1", "src7"],
    )
    blocks = build_outline(
        make_report().model_copy(update={"source_summary": summary}), PACK, SOURCES
    )
    start = blocks.index(Heading("Source summary"))
    assert blocks[start + 1 : start + 3] == [
        Para("The two disagree."),
        Para("Conflicting reporting: b.json, a.txt, src7.", refs=(1, 2)),
    ]
    bare = build_outline(make_report().model_copy(update={"source_summary": None}), PACK, SOURCES)
    assert Heading("Source summary") not in bare


def test_unknown_section_names_are_ignored():
    pack = PACK.model_copy(
        update={
            "template": PACK.template.model_copy(
                update={"section_order": ["title", "annex_z", "key_judgments"]}
            )
        }
    )
    blocks = build_outline(make_report(), pack, SOURCES)
    assert [b.kind for b in blocks] == ["marking", "title", "heading", "bullets", "marking"]


def test_markdown_golden_and_determinism():
    md = render_markdown(
        make_report(status="findings_open", open_findings=["icd203.tc.8@2"]),
        NUMBERED,
        SOURCES,
        with_claim_ids=True,
        open_findings=[make_finding()],
    )
    check_golden("varna.md", md)
    assert render_markdown(make_report(), PACK, SOURCES) == render_markdown(
        make_report(), PACK, SOURCES
    )


def test_markdown_keeps_title_and_scope_note_text_literal():
    nasty = make_report().model_copy(
        update={"title": '<script>alert(1)</script> & "co"', "scope_note": "a < b & c"}
    )
    md = render_markdown(nasty, PACK, SOURCES)
    assert '# <script>alert(1)</script> & "co"\n' in md
    assert "\na < b & c\n" in md
    assert "&lt;" not in md and "&amp;" not in md and "&quot;" not in md


def test_degradations_come_before_the_open_findings_appendix_unnumbered():
    report = make_report(status="findings_open", degradations=["audit incomplete: boom"])
    blocks = build_outline(report, NUMBERED, SOURCES, open_findings=[make_finding()])
    labels = [b.label for b in blocks if isinstance(b, Heading)]
    assert labels[-2:] == [DEGRADATION_TITLE, APPENDIX_TITLE]
    assert blocks[-4] == Bullets((Item("audit incomplete: boom"),), "degradations")
    plain = build_outline(make_report(), PACK, SOURCES)
    assert all(not (isinstance(b, Heading) and b.text == DEGRADATION_TITLE) for b in plain)
    md = render_markdown(report, PACK, SOURCES)
    assert f"## {DEGRADATION_TITLE}\n\n- audit incomplete: boom\n" in md


def test_a_scanned_source_says_ocr_recovered_its_text_in_every_render():
    """CRL-95 (AC4): the sources section names the pages OCR read, in all three renders."""
    scanned = SOURCES[0].model_copy(update={"provenance": {"ocr_pages": [2, 5]}})
    one_page = SOURCES[0].model_copy(update={"provenance": {"ocr_pages": [1]}})
    entry = SourceEntry(source_id="src1", descriptor="open-source report")
    assert source_line(entry, scanned) == (
        "a.txt — open-source report (sha256 abcdef01; text recovered by OCR (2 pages))"
    )
    assert source_line(entry, one_page).endswith("; text recovered by OCR (1 page))")
    picture = SOURCES[0].model_copy(update={"provenance": {"ocr_pictures": ["image"]}})
    assert source_line(entry, picture).endswith("; text recovered by OCR (1 picture))")  # CRL-174
    sources = [scanned, *SOURCES[1:]]
    note = "text recovered by OCR (2 pages)"
    assert note in render_markdown(make_report(), PACK, sources)
    assert note in render_html(make_report(), PACK, sources)
    text = "\n".join(
        p.text for p in Document(io.BytesIO(render_docx(make_report(), PACK, sources))).paragraphs
    )
    assert note in text
    assert "OCR" not in render_markdown(make_report(), PACK, SOURCES)


ICS = PACK.model_copy(
    update={"format": PACK.format.model_copy(update={"citation_style": "ics206-01"})}
)


def _stated(source, **values):
    return source.model_copy(update={"stated": SourceStatement(**values)})


def test_a_stated_processing_ends_the_details_of_a_default_line():
    """CRL-278: only what the analyst stated is added; the line of any other source is the one
    rendered before."""
    entry = SourceEntry(source_id="src1", descriptor="open-source report", reliability_note="Now.")
    stated = _stated(SOURCES[0], processing="transcribed\nwith Whisper")
    assert source_line(entry, stated) == (
        "a.txt — open-source report; Now.; processing: transcribed with Whisper (sha256 abcdef01)"
    )
    call = SOURCES[0].model_copy(update={"format": "vtt"})
    assert source_line(entry, call) == "a.txt — open-source report; Now. (sha256 abcdef01)"


def test_an_ics_line_puts_the_descriptor_last_and_leaves_out_what_is_not_known():
    entry = make_report().sources[0]
    scanned = _stated(
        SOURCES[0].model_copy(
            update={"provenance": {"ocr_pages": [1], "ocr_engine": "Tesseract 5.3.0"}}
        ),
        handling_marking="UNCLASSIFIED",
        processing="redacted by hand",
    )
    assert source_line(entry, scanned, "ics206-01") == (
        "UNCLASSIFIED | Source Type: TXT | Title: a.txt | Originator: Varna Port Authority | "
        f"Date of Information: 2025-11-03 | File SHA-256: {SOURCES[0].sha256} | "
        "Source Descriptor: open-source report; access: direct; Current.; Processing: text "
        "recovered by OCR (1 page), Tesseract 5.3.0; redacted by hand"
    )
    bare = SourceEntry(source_id="src1", descriptor="open-source report")
    assert source_line(bare, SOURCES[0], "ics206-01") == (
        f"Source Type: TXT | Title: a.txt | File SHA-256: {SOURCES[0].sha256} | "
        "Source Descriptor: open-source report"
    )
    # a source deleted since: no type, hash or processing is claimed
    assert source_line(bare.model_copy(update={"source_id": "src9"}), None, "ics206-01") == (
        "Title: src9 | Source Descriptor: open-source report"
    )
    translated = source_line(make_report().sources[1], SOURCES[1], "ics206-01")
    assert translated.startswith("Source Type: Coglossa translation | Title: b.json | ")
    guide = SOURCES[1].model_copy(update={"format": "coglossa-guide"})
    assert source_line(bare, guide, "ics206-01").startswith(
        "Source Type: Coglossa translation guide | "
    )


def test_a_pipe_or_line_break_in_a_value_cannot_start_another_ics_element():
    source = _stated(
        SOURCES[0].model_copy(update={"name": "a|b.txt"}),
        handling_marking="CUI|X",
        processing="Whisper | large\nv3",
    )
    entry = SourceEntry(
        source_id="src1",
        descriptor="open|source",
        reliability_note="Now.\r\nLater|on.",
        origin="Varna | Port",
        date_of_information="2025|11",
        access="di|rect",
    )
    line = source_line(entry, source, "ics206-01")
    assert line == (
        "CUI X | Source Type: TXT | Title: a b.txt | Originator: Varna Port | "
        f"Date of Information: 2025 11 | File SHA-256: {SOURCES[0].sha256} | "
        "Source Descriptor: open source; access: di rect; Now. Later on.; Processing: Whisper "
        "large v3"
    )
    assert line.count("|") == 6 and "\n" not in line


def test_every_text_render_writes_the_ics_line_of_the_packs_format():
    sources = [SOURCES[0].model_copy(update={"name": "a|b.txt"}), SOURCES[1]]
    line = source_line(make_report().sources[0], sources[0], "ics206-01")
    assert "Title: a b.txt | " in line
    md = render_markdown(make_report(), ICS, sources)
    page = lxml.html.fromstring(render_html(make_report(), ICS, sources)).text_content()
    doc = Document(io.BytesIO(render_docx(make_report(), ICS, sources)))
    assert f"1. {line}\n" in md
    assert line in page
    assert line in [p.text.removeprefix("1. ") for p in doc.paragraphs]


def test_the_default_style_renders_as_before():
    default = PACK.model_copy(
        update={"format": PACK.format.model_copy(update={"citation_style": "default"})}
    )
    assert pack_hash(default) == pack_hash(PACK) == "746210afa5d4919a"
    assert "citation_style" not in PACK.format.model_dump()
    assert ICS.format.model_dump()["citation_style"] == "ics206-01" and pack_hash(ICS) != (
        pack_hash(PACK)
    )
    md = render_markdown(make_report(), PACK, SOURCES)
    assert (
        "1. a.txt — open-source report; originator: Varna Port Authority; date of information: "
        "2025-11-03; access: direct; Current. (sha256 abcdef01)\n"
    ) in md
    assert "2. b.json — translated document; Tier B. (sha256 ffffffff; Coglossa run run-42)" in md
