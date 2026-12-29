"""CRL-168: a check of a report the analyst edited after delivery re-checks only what changed and
records who wrote each sentence."""

import json
import random
import shutil
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from corelata import pipeline
from corelata.cli import main
from corelata.exports import render_outputs
from corelata.ingest.base import printable
from corelata.ingest.units import make_source
from corelata.llm.agent import CallLog
from corelata.llm.payload import parse_input
from corelata.llm.types import PermanentBackendError
from corelata.pipeline import RunOptions, load_run_pack, run_check, run_report
from corelata.prompts.library import PromptLibrary
from corelata.render.outline import CHALLENGE_TITLE
from corelata.render.production import production_lines
from corelata.scenarios import (
    Scenario,
    ScenarioError,
    apply_edits,
    delivered_docx,
    load_scenario,
)
from corelata.schema import (
    BlockKind,
    Claim,
    ClaimKind,
    ClaimMark,
    Finding,
    KeyJudgment,
    Paragraph,
    Report,
    ReportMetadata,
    ReportStatus,
    ReviewMark,
    RunKind,
    RunRecord,
    RunState,
    Section,
    SentenceOrigin,
    SourceEntry,
    SourceStatement,
    SourceUnit,
    Verdict,
)
from corelata.schema.challenge import challenge_of
from corelata.schema.overlap import overlap_of
from corelata.stages import edits as edits_module
from corelata.stages.audit import ENGINE_CHECK
from corelata.stages.edits import (
    CARRIED_ONLY_REMOVED,
    AlignmentCancelled,
    DeliveredRun,
    align,
    derive,
    merge_findings,
    new_claim_ids,
)
from corelata.stages.structure import REPORT_ID
from corelata.standards.schema import ResolvedPack, Rule
from corelata.testing.sources import text_source
from tests.conftest import BASE_CONFIG
from tests.stages.conftest import PORT
from tests.stages.test_assumptions_indicators import house_pack
from tests.standards.test_loader import RULE
from tests.test_check import config_path, fake_server  # noqa: F401 - fixtures

STATEMENT = "Varna port capacity expansion matters to shippers"
C0 = "It is likely that Varna port capacity expansion matters to shippers"
C1 = "Source states: The port of Varna expanded its container capacity in 2025."
C2 = "Source states: Capacity expansion was financed by a state bank."
C3 = "Source states: Container traffic through Varna rose 40 percent."
NOW = datetime(2026, 12, 6, tzinfo=UTC)
REWRITTEN = "states: Capacity expansion was financed by a state bank in 2024."


def _requests(backend, task: str) -> list[dict]:
    payloads = [parse_input([m.model_dump() for m in r.messages]) for r in backend.requests]
    return [p for p in payloads if p["task"] == task]


@pytest.fixture
def edited_check(make_config, fake_backend):
    """Deliver a run, read its DOCX back as the analyst downloads it, apply the edits, and check
    the edited report against the run."""

    async def _go(
        *edits,
        cfg=None,
        pack=None,
        marks=(),
        statement="",
        observer=None,
        down=None,
        append="",
        reshape=None,
        audit=None,
        sources=None,
        max_iterations=None,
    ):
        cfg = cfg or make_config()
        pack = pack or load_run_pack(cfg, None)
        llm = {"backends": {"fake": fake_backend}, "prompts": PromptLibrary()}
        delivered = await run_report(
            cfg,
            sources or [text_source("src1", *PORT)],
            RunOptions(value_statement=STATEMENT, run_id="d1", max_iterations=max_iterations),
            log=CallLog(),
            pack=pack,
            now=lambda: NOW,
            **llm,
        )
        if reshape is not None:  # the delivered report as another writer would have put it
            delivered = delivered.model_copy(update={"report": reshape(delivered.report)})
        fake_backend.requests.clear()
        if down is not None:  # the check's own calls fail, not the delivered run's
            fake_backend.script(down, *[PermanentBackendError("down")] * 2)
        if audit is not None:  # the check's auditor answers this, not the delivered run's
            fake_backend.script("auditor", audit)
        snapshot = ResolvedPack.model_validate(delivered.pack_snapshot)
        report = apply_edits(delivered_docx(delivered, snapshot), list(edits))
        if append:  # a paragraph typed at the very end, below the renders' own last section
            last = report.units[-1]
            extra = last.model_copy(
                update={"id": "u-end", "text": append, "kind": BlockKind.PARAGRAPH}
            )
            report = report.model_copy(update={"units": [*report.units, extra]})
        final = [f for f in delivered.findings if f.iteration == delivered.iterations]
        check = await run_check(
            cfg,
            delivered.sources,
            report,
            RunOptions(
                value_statement=statement or STATEMENT,
                run_id="k1",
                derived_from=DeliveredRun(
                    "d1", delivered.report, final, list(marks), overlap=overlap_of(delivered.stages)
                ),
            ),
            log=CallLog(),
            pack=snapshot,
            now=lambda: NOW,
            observer=observer,
            **llm,
        )
        return delivered, check

    return _go


def edit(old: str, new: str = ""):
    from corelata.scenarios import ScenarioEdit

    return ScenarioEdit(old=old, new=new)


def _mark(claim_id: str, mark: str, actor: str = "ana") -> ReviewMark:
    return ReviewMark(claim_id=claim_id, mark=ClaimMark(mark), actor=actor, at=NOW)


async def test_an_unedited_report_carries_every_claim_and_calls_no_model(
    edited_check, fake_backend
):
    delivered, rec = await edited_check()
    assert rec.state is RunState.COMPLETED and rec.kind is RunKind.CHECK
    assert rec.derived_from_run_id == "d1"
    assert [s.stage for s in rec.stages] == ["ingesting", "structuring", "rendering"]
    assert rec.stages[-1].output == {"status": rec.status.value}  # no coverage (CRL-213)
    assert "coverage" in next(s for s in delivered.stages if s.stage == "rendering").output
    assert rec.llm_calls == [] and fake_backend.requests == []
    assert rec.report.claims == delivered.report.claims
    edits = rec.report.metadata.edits
    assert (edits.unchanged, edits.edited, edits.added, edits.removed) == (4, 0, 0, 0)
    assert {s.origin for s in edits.sentences} == {SentenceOrigin.MODEL}
    assert [s.claim_id for s in edits.sentences if s.claim_id] == ["c0", "c1", "c2", "c3"]
    last = {f.rule_id: f.verdict for f in delivered.findings if f.iteration == 0}
    assert {f.rule_id: f.verdict for f in rec.findings} == last
    assert rec.status is delivered.status
    assert rec.report.key_judgments == delivered.report.key_judgments


async def test_an_unchanged_sentence_keeps_its_evidence_quotes_and_mark_unread(
    edited_check, fake_backend, make_config
):
    """Criterion 2: no structurer or auditor request covers an unchanged sentence."""
    cfg = make_config(pipeline={"evidence_quotes": "required"})
    marks = [_mark("c1", "checked"), _mark("c2", "disputed", "bob"), _mark("c1", "checked", "cy")]
    delivered, rec = await edited_check(
        edit("states: Capacity expansion was financed by a state bank.", REWRITTEN),
        cfg=cfg,
        marks=marks,
    )
    [structurer] = _requests(fake_backend, "structurer")
    [auditor] = _requests(fake_backend, "auditor")
    assert structurer["sentences"] == [
        "Source states: Capacity expansion was financed by a state bank in 2024."
    ]
    for unchanged in (C0, C1, C3):
        assert unchanged not in json.dumps(structurer)
        assert unchanged not in json.dumps(auditor["draft"])
    assert [c["id"] for c in auditor["draft"]["claims"]] == ["e1"]
    old = {c.id: c for c in delivered.report.claims}
    new = {c.id: c for c in rec.report.claims}
    assert old["c1"].quotes and new["c1"] == old["c1"]
    assert new["c3"] == old["c3"] and "c2" not in new
    assert new["e1"].evidence == ["src1/u2"]  # the structurer's, not inherited
    assert rec.review_marks == [marks[0], marks[2]]  # c2 was rewritten: its mark stays behind


async def test_an_addition_beside_an_unchanged_claim_sends_only_the_addition(
    edited_check, fake_backend, make_config
):
    """Criterion 2 when an edit shares a paragraph with an unchanged claim: neither the structurer
    nor the auditor is sent the unchanged claim's sentence."""
    added = "Shipping lines will move their hubs to Burgas."
    _, rec = await edited_check(
        edit(C3.removeprefix("Source "), f"{C3.removeprefix('Source ')} {added}"),
        cfg=make_config(pipeline={"evidence_quotes": "required"}),
    )
    [structurer] = _requests(fake_backend, "structurer")
    [auditor] = _requests(fake_backend, "auditor")
    assert structurer["sentences"] == [added]
    for unchanged in (C0, C1, C2, C3):
        assert unchanged not in json.dumps(structurer)
        assert unchanged not in json.dumps(auditor["draft"])
    paragraphs = [p for s in auditor["draft"]["analysis"] for p in s["paragraphs"]]
    assert paragraphs == [{"text": added, "claim_ids": ["e1"]}]
    # the delivered report keeps the whole paragraph, with the carried claim and the new one
    assert [p for s in rec.report.analysis for p in s.paragraphs][-1].claim_ids == ["c3", "e1"]


def _paraphrase(report: Report) -> Report:
    """The synthetic writer's report as a real model writes one: the claims c1-c3 paraphrased in
    one paragraph that lists all three."""
    [section] = report.analysis
    first = [p for p in section.paragraphs if p.claim_ids == ["c0"]]
    text = "Varna added container capacity. A state bank paid for it. Traffic rose sharply."
    paragraph = Paragraph(text=text, claim_ids=["c1", "c2", "c3"])
    return report.model_copy(
        update={"analysis": [section.model_copy(update={"paragraphs": [*first, paragraph]})]}
    )


async def test_one_edit_in_a_paraphrased_paragraph_checks_the_whole_paragraph_again(
    edited_check, fake_backend
):
    """Criteria 4 and 5 with paraphrased claims: a sentence the analyst rewrote in a paragraph
    that lists several claims cannot be traced to one of them. Every claim of the paragraph is
    listed as removed, and its other sentences are checked again with the rewrite, so none is
    left as the model's text with no claim and no audit."""
    _, rec = await edited_check(
        edit("A state bank paid for it.", "A state bank paid for all of it."), reshape=_paraphrase
    )
    [structurer] = _requests(fake_backend, "structurer")
    [auditor] = _requests(fake_backend, "auditor")
    again = ["Varna added container capacity.", "Traffic rose sharply."]
    assert structurer["sentences"] == [again[0], "A state bank paid for all of it.", again[1]]
    assert C0 not in json.dumps(structurer) and C0 not in json.dumps(auditor["draft"])
    assert [c["id"] for c in auditor["draft"]["claims"]] == ["e1", "e2", "e3"]
    edits = rec.report.metadata.edits
    assert (edits.unchanged, edits.edited, edits.added, edits.removed) == (1, 1, 0, 3)
    assert [r.claim_id for r in edits.removed_claims] == ["c1", "c2", "c3"]
    shown = {s.text: (s.origin.value, s.claim_id, s.parent_claim_id) for s in edits.sentences}
    assert shown[again[0]] == ("model", "e1", None)
    assert shown["A state bank paid for all of it."] == ("analyst_edited", "e2", None)
    assert shown[again[1]] == ("model", "e3", None)
    assert [c.id for c in rec.report.claims] == ["c0", "e1", "e2", "e3"]
    assert [p for s in rec.report.analysis for p in s.paragraphs][-1].claim_ids == [
        "e1",
        "e2",
        "e3",
    ]


def _paraphrased_judgment(report: Report) -> Report:
    """The key judgment's claim c0 paraphrased in its paragraph."""
    [section] = report.analysis
    first, *rest = section.paragraphs
    first = first.model_copy(update={"text": "Shippers will likely care about the bigger port."})
    return report.model_copy(
        update={"analysis": [section.model_copy(update={"paragraphs": [first, *rest]})]}
    )


async def test_a_reworded_key_judgment_keeps_the_paraphrased_claim_it_rests_on(
    edited_check, fake_backend
):
    """End to end: only the key judgment's new wording is read; c0 keeps its evidence and its
    paragraph."""
    rewrite = "Varna port capacity expansion matters to some shippers."
    delivered, rec = await edited_check(
        edit("confidence. " + STATEMENT + "1", "confidence. " + rewrite),
        reshape=_paraphrased_judgment,
    )
    [structurer] = _requests(fake_backend, "structurer")
    assert structurer["sentences"] == [rewrite]
    edits = rec.report.metadata.edits
    assert (edits.unchanged, edits.edited, edits.added, edits.removed) == (4, 1, 0, 0)
    old = {c.id: c for c in delivered.report.claims}
    assert {c.id: c for c in rec.report.claims}["c0"] == old["c0"]
    assert rec.report.key_judgments[0].claim_ids == ["c0", "e1"]
    paragraphs = [(p.text, p.claim_ids) for s in rec.report.analysis for p in s.paragraphs]
    assert paragraphs[0] == ("Shippers will likely care about the bigger port.", ["c0"])


def _paraphrased_twice(report: Report) -> Report:
    """c1 paraphrased in two paragraphs, the second shared with c2."""
    [section] = report.analysis
    first, _, _, last = section.paragraphs
    one = Paragraph(text="Varna added container capacity.", claim_ids=["c1"])
    two = Paragraph(text="A state bank paid for the new capacity.", claim_ids=["c2", "c1"])
    return report.model_copy(
        update={"analysis": [section.model_copy(update={"paragraphs": [first, one, two, last]})]}
    )


async def test_a_claim_lost_in_one_paragraph_is_checked_again_where_it_was_left_as_delivered(
    edited_check, fake_backend
):
    """End to end: the paragraph the analyst left alone is read again because c1, the claim it
    stood for, went with the other paragraph's edit; the unchanged claims are not sent."""
    rewrite = "A state bank paid for most of the new capacity."
    _, rec = await edited_check(
        edit("A state bank paid for the new capacity.", rewrite), reshape=_paraphrased_twice
    )
    [structurer] = _requests(fake_backend, "structurer")
    [auditor] = _requests(fake_backend, "auditor")
    assert structurer["sentences"] == ["Varna added container capacity.", rewrite]
    for unchanged in (C0, C3):
        assert unchanged not in json.dumps(structurer)
        assert unchanged not in json.dumps(auditor["draft"])
    edits = rec.report.metadata.edits
    assert (edits.unchanged, edits.edited, edits.added, edits.removed) == (2, 1, 0, 1)
    assert [r.claim_id for r in edits.removed_claims] == ["c2"]
    shown = {s.text: (s.origin.value, s.claim_id, s.parent_claim_id) for s in edits.sentences}
    assert shown["Varna added container capacity."] == ("model", "e1", "c1")
    assert shown[rewrite] == ("analyst_edited", "e2", None)
    assert [(p.text, p.claim_ids) for s in rec.report.analysis for p in s.paragraphs] == [
        (C0, ["c0"]),
        ("Varna added container capacity.", ["e1"]),
        (rewrite, ["e2"]),
        (C3, ["c3"]),
    ]


def _last_under(heading: str):
    """The analysis's last paragraph (C3's) moved under its own `heading`."""

    def reshape(report: Report) -> Report:
        [section] = report.analysis
        *first, last = section.paragraphs
        return report.model_copy(
            update={
                "analysis": [
                    section.model_copy(update={"paragraphs": first}),
                    Section(heading=heading, paragraphs=[last]),
                ]
            }
        )

    return reshape


@pytest.mark.parametrize("heading", ["Outlook", "Indicators", "Key assumptions"])
async def test_a_base_pack_analysis_section_named_like_an_optional_template_section_is_kept(
    edited_check, heading
):
    """CRL-147 QC: a pack without the `assumptions` and `indicators` sections has no template
    section of those names, so the writer's own analysis section headed "Indicators" or "Key
    assumptions" is analysis, kept in the derived report like any other."""
    delivered, rec = await edited_check(
        edit("financed by a state bank.", "financed by a state bank in 2024."),
        reshape=_last_under(heading),
    )
    assert rec.state is RunState.COMPLETED and rec.report is not None
    assert [(s.heading, len(s.paragraphs)) for s in delivered.report.analysis] == [
        ("Analysis", 3),
        (heading, 1),
    ]
    assert [(s.heading, [p.claim_ids for p in s.paragraphs]) for s in rec.report.analysis] == [
        ("Analysis", [["c0"], ["c1"], ["e1"]]),
        (heading, [["c3"]]),
    ]
    assert rec.report.analysis[-1].paragraphs[0].text == C3


@pytest.mark.parametrize("heading", ["Indicators", "Key assumptions"])
async def test_with_the_sections_on_their_headings_stay_the_templates(
    edited_check, make_config, tmp_path, heading
):
    """CRL-147: with a pack whose template lists `assumptions` and `indicators`, a paragraph
    under either heading is the template's own section, not analysis, as before."""
    packs = house_pack(tmp_path / "packs")
    cfg = make_config(standards={"packs_dir": str(packs), "default_pack": "house"})
    delivered, rec = await edited_check(
        edit("financed by a state bank.", "financed by a state bank in 2024."),
        cfg=cfg,
        reshape=_last_under(heading),
    )
    assert rec.state is RunState.COMPLETED and rec.report is not None
    assert [s.heading for s in delivered.report.analysis] == ["Analysis", heading]
    assert [s.heading for s in rec.report.analysis] == ["Analysis"]
    assert rec.report.indicators == delivered.report.indicators


async def test_edited_and_added_sentences_are_labelled_and_audited(edited_check):
    """Criterion 3: an analyst's sentence inherits no evidence and is audited; one no unit
    supports fails the sourcing rules, as in CRL-94."""
    _, rec = await edited_check(
        edit("financed by a state bank.", "financed by a state bank in 2024."),
        edit("rose 40 percent.", "rose 40 percent. Shipping lines will move their hubs to Burgas."),
    )
    by_text = {s.text: s for s in rec.report.metadata.edits.sentences}
    rewritten = by_text["Source states: Capacity expansion was financed by a state bank in 2024."]
    added = by_text["Shipping lines will move their hubs to Burgas."]
    assert rewritten.origin is SentenceOrigin.ANALYST_EDITED
    assert (rewritten.claim_id, rewritten.parent_claim_id) == ("e1", "c2")
    assert added.origin is SentenceOrigin.ANALYST_ADDED
    assert (added.claim_id, added.parent_claim_id) == ("e2", None)
    assert by_text[C1].origin is SentenceOrigin.MODEL and by_text[C1].parent_claim_id == "c1"
    claim = next(c for c in rec.report.claims if c.id == "e2")
    assert claim.evidence == []
    tc8 = next(f for f in rec.findings if f.rule_id == "icd203.tc.8")
    assert tc8.verdict is Verdict.FAIL and "e2" in tc8.claim_ids
    assert rec.status is ReportStatus.FINDINGS_OPEN
    # the analysis reads as the edited report: the addition sits in its paragraph
    paragraphs = [p for s in rec.report.analysis for p in s.paragraphs]
    assert paragraphs[-1].claim_ids == ["c3", "e2"]


async def test_a_paragraph_added_under_a_generated_section_is_audited(
    edited_check, fake_backend, make_config
):
    """The renders write their own sections (here "Cited passages", the last one) as lists; a
    paragraph the analyst types below them is the analyst's, not Corelata's, and is audited."""
    cfg = make_config(pipeline={"evidence_quotes": "required"})
    added = "Shipping lines will move their hubs to Burgas."
    _, rec = await edited_check(cfg=cfg, append=added)
    [structurer] = _requests(fake_backend, "structurer")
    assert structurer["sentences"] == [added]
    [mine] = [s for s in rec.report.metadata.edits.sentences if s.text == added]
    assert mine.origin is SentenceOrigin.ANALYST_ADDED and mine.claim_id == "e1"
    assert len(_requests(fake_backend, "auditor")) == 1
    tc8 = next(f for f in rec.findings if f.rule_id == "icd203.tc.8")
    assert tc8.verdict is Verdict.FAIL and tc8.claim_ids == ["e1"]


@pytest.mark.parametrize("style", ["default", "ics206-01"])  # CRL-278
@pytest.mark.parametrize("fmt", ["docx", "md", "html"])
async def test_every_render_of_an_unedited_report_reads_as_delivered(
    edited_check, make_config, fmt, style
):
    """Each render the analyst can download, with every section the renders add (cited passages,
    how the report was produced) and the HTML footer, aligns with no sentence of the analyst's."""
    delivered, _ = await edited_check(cfg=make_config(pipeline={"evidence_quotes": "required"}))
    pack = ResolvedPack.model_validate(delivered.pack_snapshot)
    pack = pack.model_copy(
        update={
            "format": pack.format.model_copy(
                update={"production_statement": True, "citation_style": style}
            )
        }
    )
    data = render_outputs(delivered, pack, with_claim_ids=False, formats=(fmt,))[f"report.{fmt}"]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"report.{fmt}"
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        report = make_source(REPORT_ID, path)
    a = align(report, DeliveredRun("d1", delivered.report), pack, delivered.sources)
    assert [a.sentences[i].text for i in a.new] == []
    assert a.removed == [] and a.carried == ["c0", "c1", "c2", "c3"]


@pytest.mark.parametrize("fmt", ["docx", "md", "html"])
async def test_an_edited_report_leaves_the_counter_cases_out(
    edited_check, make_config, fake_backend, fmt
):
    """CRL-280: the delivered export ends with the annex, no sentence of which reads as the
    analyst's; the edited report's key judgments may no longer be the ones argued against, so
    its own exports have no annex, whatever the profile and the configuration say."""
    roles = {**BASE_CONFIG["roles"], "challenger": {"model": "model-b"}}
    cfg = make_config(roles=roles)
    base = load_run_pack(cfg, None)
    pack = base.model_copy(
        update={"format": base.format.model_copy(update={"challenge_annex": True})}
    )
    delivered, rec = await edited_check(edit(C2, REWRITTEN), cfg=cfg, pack=pack)
    out = render_outputs(delivered, pack, with_claim_ids=False, formats=(fmt,))
    data = out[f"report.{fmt}"]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"report.{fmt}"
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        report = make_source(REPORT_ID, path)
    assert CHALLENGE_TITLE in [u.text for u in report.units]
    a = align(report, DeliveredRun("d1", delivered.report), pack, delivered.sources)
    assert [a.sentences[i].text for i in a.new] == [] and a.removed == []
    assert _requests(fake_backend, "challenger") == []  # the check asked for none
    assert challenge_of(rec.stages) is None and "challenger" not in rec.prompt_versions
    assert rec.report.metadata.edits.edited == 1
    md = render_outputs(rec, pack, with_claim_ids=False, formats=("md",))["report.md"]
    assert CHALLENGE_TITLE not in md


async def test_a_deleted_claim_is_removed_and_flagged_when_a_key_judgment_rested_on_it(
    edited_check, fake_backend
):
    """Criterion 4."""
    _, rec = await edited_check(edit(C0), edit("Source states: Capacity expansion"))
    edits = rec.report.metadata.edits
    assert (edits.unchanged, edits.edited, edits.added, edits.removed) == (2, 0, 0, 2)
    assert [(r.claim_id, r.key_judgment) for r in edits.removed_claims] == [
        ("c0", True),
        ("c2", False),
    ]
    assert [c.id for c in rec.report.claims] == ["c1", "c3"]
    assert rec.report.key_judgments[0].claim_ids == []
    assert fake_backend.requests == []  # nothing new to read


async def test_the_trace_records_each_sentences_origin_and_parent(edited_check, tmp_path):
    """Criterion 5."""
    _, rec = await edited_check(edit("financed by a state bank.", "financed by no one."))
    data = json.loads(rec.model_dump_json())
    assert data["derived_from_run_id"] == "d1"
    sentences = data["report"]["metadata"]["edits"]["sentences"]
    assert {"text", "origin", "claim_id", "parent_claim_id"} == set(sentences[0])
    assert {s["origin"] for s in sentences} == {"model", "analyst_edited"}
    assert RunRecord.model_validate(data) == rec


async def test_a_rewritten_key_judgment_rests_on_its_new_claim(edited_check):
    _, rec = await edited_check(
        edit(
            "confidence. " + STATEMENT + "1",
            "confidence. Varna port capacity expansion matters to some shippers.",
        )
    )
    [kj] = rec.report.key_judgments
    assert kj.text == STATEMENT  # the delivered wording stays in the report's key judgments
    [sentence] = [
        s for s in rec.report.metadata.edits.sentences if s.origin is not SentenceOrigin.MODEL
    ]
    assert sentence.origin is SentenceOrigin.ANALYST_EDITED and sentence.parent_claim_id is None
    assert kj.claim_ids == ["c0", sentence.claim_id]


async def test_a_rewritten_alternative_rests_on_its_new_claim(edited_check):
    _, rec = await edited_check(edit("Less likely.", "Much less likely. Less likely, too."))
    origins = {s.text: s.origin for s in rec.report.metadata.edits.sentences}
    assert origins["Much less likely."] is SentenceOrigin.ANALYST_EDITED
    assert origins["Less likely, too."] is SentenceOrigin.ANALYST_ADDED
    [alt] = rec.report.alternatives
    assert alt.claim_ids == ["e1"]


async def test_the_production_statement_counts_the_analysts_sentences(edited_check, make_config):
    """Criterion 7."""
    cfg = make_config()
    base = load_run_pack(cfg, None)
    on = base.model_copy(
        update={"format": base.format.model_copy(update={"production_statement": True})}
    )
    _, rec = await edited_check(
        edit("financed by a state bank.", "financed by a state bank in 2024."),
        edit("rose 40 percent.", "rose 40 percent. Shipping lines will move their hubs to Burgas."),
        cfg=cfg,
        pack=on,
    )
    total = len(rec.report.metadata.edits.sentences)
    lines = production_lines(rec, ResolvedPack.model_validate(rec.pack_snapshot))
    assert lines[-1] == f"Edits: 2 of {total} sentences edited by the analyst after drafting."
    assert lines[0].startswith("Models: structurer ")
    md = render_outputs(rec, on, with_claim_ids=False, formats=("md",))["report.md"]
    assert "edited by the analyst after drafting" in md
    # a check of someone else's report still has no statement
    plain = rec.report.model_copy(
        update={"metadata": rec.report.metadata.model_copy(update={"edits": None})}
    )
    assert production_lines(rec.model_copy(update={"report": plain}), on) is None


async def test_an_auditor_failure_degrades_with_the_carried_and_engine_findings(
    edited_check, fake_backend
):
    _, rec = await edited_check(
        edit("rose 40 percent.", "rose 40 percent. Burgas grew too."), down="auditor"
    )
    assert rec.state is RunState.COMPLETED and rec.status is ReportStatus.FINDINGS_OPEN
    assert rec.report.metadata.degradations[0].startswith("audit incomplete after 2 attempts")
    tc8 = next(f for f in rec.findings if f.rule_id == "icd203.tc.8")
    assert tc8.verdict is Verdict.FAIL and tc8.claim_ids == ["e1"]


async def test_an_engine_problem_the_auditor_also_failed_is_named_once(edited_check, make_config):
    """CRL-231: the auditor fails icd203.tc.2, tc.3 and tc.4 on the analyst's sentences. The
    engine's checks run on them in the audit and again on the whole report, and its wording
    problem is named once. A check's pack has no assumptions or indicators sections
    (R-CRL147-3), so tc.3 and tc.4 keep the auditor's evidence as it wrote it."""
    from tests.stages.test_audit import lenient_reply

    pack = load_run_pack(make_config(), None)
    reply = json.loads(lenient_reply(pack))
    rules = ("icd203.tc.2", "icd203.tc.3", "icd203.tc.4")
    for rid in rules:
        reply["findings"][rid] = {"verdict": "fail", "evidence": f"auditor on {rid}"}
    mixed = "We assess with high confidence that it is likely that Varna capacity matters."
    _, rec = await edited_check(
        edit("rose 40 percent.", f"rose 40 percent. {mixed}"), pack=pack, audit=json.dumps(reply)
    )
    [claim] = [c.id for c in rec.report.claims if c.text == mixed]
    by_rule = {f.rule_id: f for f in rec.findings}
    assert by_rule["icd203.tc.2"].evidence == (
        f"auditor on icd203.tc.2; {ENGINE_CHECK}{claim} puts a confidence level and a "
        "likelihood in one sentence ('high confidence', 'likely')"
    )
    assert by_rule["icd203.tc.2"].claim_ids == [claim]
    for rid in rules[1:]:
        assert by_rule[rid].verdict is Verdict.FAIL and by_rule[rid].evidence == f"auditor on {rid}"


def _processing_pack(cfg) -> ResolvedPack:
    """The base pack with the ICS citation style and a minor rule with a processing check."""
    pack = load_run_pack(cfg, None)
    rule = Rule.model_validate(
        {**RULE, "id": "test.c.1", "severity": "minor"}
        | {"engine_check": {"kind": "processing_statement"}}
    )
    fmt = pack.format.model_copy(update={"citation_style": "ics206-01"})
    rules = sorted([*pack.rules, rule], key=lambda r: r.id)
    return pack.model_copy(update={"rules": rules, "format": fmt})


@pytest.mark.parametrize("stated", ["", "transcribed | with Whisper"])
@pytest.mark.parametrize("down", [None, "auditor"])
async def test_an_edited_report_is_held_to_the_processing_check_of_the_delivered_run(
    edited_check, make_config, stated, down
):
    """CRL-278: the check reads the delivered run's sources and what was stated of them, whether
    or not the audit of the analyst's sentence completes, and the ICS source line, which the
    engine wrote, is no sentence of the analyst's."""
    source = text_source("src1", *PORT, name="call.vtt").model_copy(
        update={"format": "vtt", "stated": SourceStatement(processing=stated)}
    )
    delivered, rec = await edited_check(
        edit("rose 40 percent.", "rose 40 percent. Burgas grew too."),
        pack=_processing_pack(make_config()),
        sources=[source],
        down=down,
    )
    assert rec.state is RunState.COMPLETED
    assert rec.report.metadata.edits.added == 1 and rec.report.metadata.edits.edited == 0
    for r in (delivered, rec):
        [found] = [f for f in r.findings if f.rule_id == "test.c.1"]
        assert (found.verdict is Verdict.FAIL) == (not stated)
        if not stated:
            assert found.severity == "minor"
            assert found.evidence == (
                f"{ENGINE_CHECK}source src1 (call.vtt) has no processing statement naming the "
                "tool that transcribed it"
            )


async def test_a_structurer_failure_fails_the_check(edited_check, fake_backend):
    _, rec = await edited_check(
        edit("rose 40 percent.", "rose 40 percent. Burgas grew too."), down="structurer"
    )
    assert rec.state is RunState.FAILED and "down" in rec.error


async def test_a_cancel_cancels_the_check(edited_check):
    class Cancel:
        async def state_changed(self, record):
            return None

        async def stage_recorded(self, record, result):
            return None

        async def cancel_requested(self):
            return True

    _, rec = await edited_check(observer=Cancel())
    assert rec.state is RunState.CANCELLED


async def test_a_cancel_during_the_alignment_ends_the_check_without_waiting_for_it(
    edited_check, monkeypatch
):
    """CRL-223: the alignment runs in a thread, which a cancel cannot kill. The check asks the
    observer while it runs, whatever the backend, ends as soon as a cancel comes, and the thread
    stops at its next pair. Unstopped, this alignment would take 200 × 50 ms = 10 s."""
    compared: list[float] = []
    exited = threading.Event()

    def slow(a: str, b: str) -> float:
        compared.append(time.monotonic())
        time.sleep(0.05)
        return 0.0

    def watched(*args, **kwargs):
        try:
            return align(*args, **kwargs)
        finally:
            exited.set()

    monkeypatch.setattr(edits_module, "_similarity", slow)
    monkeypatch.setattr(edits_module, "PAIR_BUDGET", 10**9, raising=False)
    monkeypatch.setattr(pipeline, "align", watched)
    asked: list[float] = []

    class CancelLater:
        async def state_changed(self, record):
            return None

        async def stage_recorded(self, record, result):
            return None

        async def cancel_requested(self):
            asked.append(time.monotonic())
            return len(asked) > 2  # not before ingesting, nor at the first poll: at the second

    added = " ".join(f"Burgas berth {n} handled grain in week {n}." for n in range(200))
    _, rec = await edited_check(
        edit("states: Capacity expansion was financed by a state bank.", f"states: {added}"),
        observer=CancelLater(),
    )
    returned = time.monotonic()
    assert rec.state is RunState.CANCELLED
    assert [s.stage for s in rec.stages] == ["ingesting"]
    assert len(asked) == 3  # polled while the alignment ran, not after it
    assert compared and returned - compared[0] < 3  # it did not wait for the 10 s alignment
    assert exited.wait(1)  # and the thread stopped soon after
    assert len(compared) < 100


async def test_run_report_refuses_a_delivered_run(make_config, fake_backend):
    report = Report.model_validate(_paraphrased().model_dump())
    with pytest.raises(ValueError, match="use run_check"):
        await run_report(
            make_config(),
            [text_source("src1", *PORT)],
            RunOptions(value_statement="s", derived_from=DeliveredRun("d", report)),
            backends={"fake": fake_backend},
            prompts=PromptLibrary(),
            log=CallLog(),
        )


# ---------------------------------------------------------------- alignment


PACK = load_run_pack(__import__("tests.conftest", fromlist=["build_config"]).build_config(), None)


def _paraphrased() -> Report:
    """A report whose writer paraphrased its claims in the analysis, as real models do."""
    return Report(
        title="Varna",
        handling_marking="UNCLASSIFIED",
        key_judgments=[KeyJudgment(text="Varna grows.", confidence="moderate", claim_ids=["c1"])],
        scope_note="",
        sources=[],
        analysis=[
            Section(
                heading="Port",
                paragraphs=[
                    Paragraph(text="The port grew. Its bank paid.", claim_ids=["c1", "c2"]),
                    Paragraph(text="Traffic rose by a lot.", claim_ids=["c3"]),
                ],
            )
        ],
        alternatives=[],
        gaps_and_indicators=[],
        claims=[
            Claim(id="c1", text="Capacity expanded.", kind=ClaimKind.FACT, evidence=["src1/u1"]),
            Claim(id="c2", text="A bank financed it.", kind=ClaimKind.FACT, evidence=["src1/u2"]),
            Claim(id="c3", text="Traffic rose 40%.", kind=ClaimKind.FACT, evidence=["src1/u3"]),
            Claim(id="c4", text="Never shown.", kind=ClaimKind.FACT, evidence=["src1/u3"]),
        ],
        metadata=ReportMetadata(pack_name="p", pack_hash="h"),
    )


def _report(*paragraphs: str):
    units = [
        SourceUnit(
            id=f"u{i}",
            text=p.lstrip("#").strip(),
            locator=f"para {i}",
            kind=BlockKind.HEADING if p.startswith("#") else BlockKind.PARAGRAPH,
        )
        for i, p in enumerate(paragraphs, start=1)
    ]
    return text_source(REPORT_ID, "x").model_copy(update={"units": units})


def test_a_paraphrased_claim_is_carried_while_the_text_that_lists_it_stands():
    """c3's paragraph stands, so c3 is carried. The paragraph that lists c1 and c2 lost a
    sentence: which of them the rewrite stands for cannot be told, so both are removed and the
    paragraph's other sentence is checked again with the rewrite."""
    delivered = DeliveredRun("d", _paraphrased())
    report = _report(
        "# Varna",
        "# Key judgments",
        "Moderate confidence. Varna grows.",
        "# Port",
        "The port grew. Its bank paid in full.",
        "Traffic rose by a lot.",
    )
    a = align(report, delivered, PACK, [])
    assert a.carried == ["c3", "c4"] and a.removed == ["c1", "c2"] and a.replaced == {}
    assert a.new == [3] and a.recheck == [2] and a.to_check == [2, 3]
    derived = derive(a, _structured(len(a.to_check)))
    assert [c.id for c in derived.body.claims] == ["e1", "e2", "c3", "c4"]
    assert derived.body.key_judgments[0].claim_ids == []
    assert [p.claim_ids for s in derived.body.analysis for p in s.paragraphs] == [
        ["e1", "e2"],
        ["c3"],
    ]
    edits = derived.edits
    assert [(s.origin.value, s.claim_id) for s in edits.sentences] == [
        ("model", None),
        ("model", None),
        ("model", "e1"),
        ("analyst_edited", "e2"),
        ("model", None),
    ]
    assert [(r.claim_id, r.key_judgment) for r in edits.removed_claims] == [
        ("c1", True),
        ("c2", False),
    ]
    _accounted(a, derived)


F = ClaimKind.FACT
HEAD = ("# Varna", "# Key judgments", "Moderate confidence. Varna grows.", "# Port")
THREE = "The port grew. Its bank paid. Traffic rose by a lot."


def _one_paragraph(text: str, *claims: tuple[str, str], kj: tuple[str, ...] = ("c1",)):
    """A delivered report whose analysis is one paragraph listing every claim."""
    report = Report(
        title="Varna",
        handling_marking="UNCLASSIFIED",
        key_judgments=[KeyJudgment(text="Varna grows.", confidence="moderate", claim_ids=[*kj])],
        scope_note="",
        sources=[],
        analysis=[
            Section(
                heading="Port",
                paragraphs=[Paragraph(text=text, claim_ids=[cid for cid, _ in claims])],
            )
        ],
        alternatives=[],
        gaps_and_indicators=[],
        claims=[
            Claim(id=cid, text=t, kind=F, evidence=[f"src1/u{n}"])
            for n, (cid, t) in enumerate(claims, start=1)
        ],
        metadata=ReportMetadata(pack_name="p", pack_hash="h"),
    )
    return DeliveredRun("d", report)


def _three() -> DeliveredRun:
    return _one_paragraph(
        THREE,
        ("c1", "Capacity expanded."),
        ("c2", "A bank financed it."),
        ("c3", "Traffic rose 40%."),
    )


def _accounted(a, derived) -> None:
    """Every delivered claim is carried, removed, or the parent of a sentence that was checked
    again; and every sentence of the analysis is a carried claim's, delivered text standing for
    carried claims, or checked again."""
    ids = [c.id for c in a.delivered.report.claims]
    parents = {
        s.parent_claim_id
        for s in derived.edits.sentences
        if s.claim_id is not None and s.claim_id not in ids
    }
    assert sorted([*a.carried, *a.removed, *a.replaced]) == sorted(ids)
    assert set(a.replaced) == parents - {None}
    assert not set(a.removed) & parents
    _kept(a, derived)


def _kept(a, derived) -> None:
    """No paragraph of the analyst's file outside the template's own sections is missing from the
    derived report's analysis."""
    units: dict[int, list[str]] = {}
    for s in a.sentences:
        if s.heading not in a.template_headings:
            units.setdefault(s.unit, []).append(s.text)
    assert [p.text for s in derived.body.analysis for p in s.paragraphs] == [
        " ".join(t) for t in units.values()
    ]


def test_one_edit_in_a_paraphrased_paragraph_checks_its_other_sentences_again():
    """QC repro: one sentence of a paragraph listing three paraphrased claims rewritten."""
    a = align(
        _report(*HEAD, "The port grew. Its bank paid in full. Traffic rose by a lot."),
        _three(),
        PACK,
        [],
    )
    assert a.carried == [] and a.removed == ["c1", "c2", "c3"] and a.replaced == {}
    assert [u.text for u in a.new_report().units] == [
        "The port grew.",
        "Its bank paid in full.",
        "Traffic rose by a lot.",
    ]
    derived = derive(a, _structured(3))
    edits = derived.edits
    assert (edits.unchanged, edits.edited, edits.added, edits.removed) == (0, 1, 0, 3)
    assert [(s.text, s.origin.value, s.claim_id, s.parent_claim_id) for s in edits.sentences][
        2:
    ] == [
        ("The port grew.", "model", "e1", None),
        ("Its bank paid in full.", "analyst_edited", "e2", None),
        ("Traffic rose by a lot.", "model", "e3", None),
    ]
    assert [(r.claim_id, r.key_judgment) for r in edits.removed_claims] == [
        ("c1", True),
        ("c2", False),
        ("c3", False),
    ]
    assert derived.body.key_judgments[0].claim_ids == []
    [paragraph] = [p for s in derived.body.analysis for p in s.paragraphs]
    assert paragraph.claim_ids == ["e1", "e2", "e3"]
    _accounted(a, derived)


def test_a_sentence_deleted_from_a_paraphrased_paragraph_leaves_the_rest_checked_again():
    a = align(_report(*HEAD, "The port grew. Traffic rose by a lot."), _three(), PACK, [])
    assert a.new == [] and [a.sentences[i].text for i in a.recheck] == [
        "The port grew.",
        "Traffic rose by a lot.",
    ]
    assert a.removed == ["c1", "c2", "c3"]
    derived = derive(a, _structured(2))
    edits = derived.edits
    assert (edits.unchanged, edits.edited, edits.added, edits.removed) == (0, 0, 0, 3)
    assert [(s.origin.value, s.claim_id) for s in edits.sentences][2:] == [
        ("model", "e1"),
        ("model", "e2"),
    ]
    # the paragraph stays in the derived report, on the claims it was checked as
    assert [(p.text, p.claim_ids) for s in derived.body.analysis for p in s.paragraphs] == [
        ("The port grew. Traffic rose by a lot.", ["e1", "e2"])
    ]
    _accounted(a, derived)


def test_a_paraphrased_paragraph_of_one_claim_is_the_parent_of_its_sentences():
    delivered = _one_paragraph("The port grew. It grew a lot.", ("c1", "Capacity expanded."))
    a = align(_report(*HEAD, "The port grew. It grew a lot indeed."), delivered, PACK, [])
    assert a.replaced == {"c1": [2, 3]} and a.removed == []
    derived = derive(a, _structured(2))
    assert [(s.origin.value, s.claim_id, s.parent_claim_id) for s in derived.edits.sentences][
        2:
    ] == [("model", "e1", "c1"), ("analyst_edited", "e2", "c1")]
    assert derived.body.key_judgments[0].claim_ids == ["e1", "e2"]
    _accounted(a, derived)


def _two(first: Paragraph, second: Paragraph, kj: tuple[str, ...]) -> DeliveredRun:
    """A delivered report of two paraphrased claims in two paragraphs."""
    report = _one_paragraph(
        "x", ("c1", "Capacity expanded."), ("c2", "A bank financed it."), kj=kj
    ).report
    [section] = report.analysis
    section = section.model_copy(update={"paragraphs": [first, second]})
    return DeliveredRun("d", report.model_copy(update={"analysis": [section]}))


def test_a_reworded_key_judgment_leaves_the_paraphrased_claim_it_rests_on_carried():
    """QC repro: a paraphrased claim stands on its analysis paragraphs, not on the key judgment
    that rests on it. Rewording the key judgment keeps the claim, its paragraph and its evidence;
    the rewrite is a new claim the key judgment rests on as well."""
    delivered = _two(
        Paragraph(text="The port grew a lot.", claim_ids=["c1"]),
        Paragraph(text="Its bank paid.", claim_ids=["c2"]),
        kj=("c1",),
    )
    report = _report(
        "# Varna",
        "# Key judgments",
        "Moderate confidence. Varna grows quickly.",
        "# Port",
        "The port grew a lot.",
        "Its bank paid.",
    )
    a = align(report, delivered, PACK, [])
    assert a.carried == ["c1", "c2"] and a.removed == [] and a.replaced == {}
    assert a.recheck == [] and [a.sentences[i].text for i in a.new] == ["Varna grows quickly."]
    derived = derive(a, _structured(1))
    edits = derived.edits
    assert (edits.unchanged, edits.edited, edits.added, edits.removed) == (2, 1, 0, 0)
    assert [(s.origin.value, s.claim_id, s.parent_claim_id) for s in edits.sentences][1] == (
        "analyst_edited",
        "e1",
        None,
    )
    assert derived.body.key_judgments[0].claim_ids == ["c1", "e1"]
    assert [(p.text, p.claim_ids) for s in derived.body.analysis for p in s.paragraphs] == [
        ("The port grew a lot.", ["c1"]),
        ("Its bank paid.", ["c2"]),
    ]
    assert [c.id for c in derived.body.claims] == ["e1", "c1", "c2"]
    _accounted(a, derived)


def test_a_claim_lost_in_one_paragraph_is_checked_again_in_every_paragraph_that_lists_it():
    """QC repro: c1 is listed by two paragraphs and the analyst edits one. c1 is gone, so the
    paragraph left as delivered, which stood on it alone, is checked again and stays in the
    derived report with c1 as its parent."""
    delivered = _two(
        Paragraph(text="The port grew a lot.", claim_ids=["c1"]),
        Paragraph(text="Its bank paid. Growth continued apace.", claim_ids=["c2", "c1"]),
        kj=("c2",),
    )
    report = _report(*HEAD, "The port grew a lot.", "Its bank paid. Growth continued slowly.")
    a = align(report, delivered, PACK, [])
    assert [a.sentences[i].text for i in a.recheck] == ["The port grew a lot.", "Its bank paid."]
    assert a.carried == [] and a.replaced == {"c1": [a.recheck[0]]} and a.removed == ["c2"]
    derived = derive(a, _structured(3))
    edits = derived.edits
    assert (edits.unchanged, edits.edited, edits.added, edits.removed) == (0, 1, 0, 1)
    assert [(s.text, s.origin.value, s.claim_id, s.parent_claim_id) for s in edits.sentences][
        2:
    ] == [
        ("The port grew a lot.", "model", "e1", "c1"),
        ("Its bank paid.", "model", "e2", None),
        ("Growth continued slowly.", "analyst_edited", "e3", None),
    ]
    assert [(r.claim_id, r.key_judgment) for r in edits.removed_claims] == [("c2", True)]
    assert [(p.text, p.claim_ids) for s in derived.body.analysis for p in s.paragraphs] == [
        ("The port grew a lot.", ["e1"]),
        ("Its bank paid. Growth continued slowly.", ["e2", "e3"]),
    ]
    _accounted(a, derived)


def test_a_sentence_deleted_from_a_paragraph_is_missed_though_its_text_stands_elsewhere():
    """QC repro: the key judgment and the paragraph share a sentence; the analyst deletes it from
    the paragraph. The key judgment's copy does not stand for it: the paraphrased claim is gone
    and the paragraph's other sentence is checked again."""
    delivered = _one_paragraph("Varna grows. Its bank paid.", ("c1", "Capacity expanded."), kj=())
    a = align(_report(*HEAD, "Its bank paid."), delivered, PACK, [])
    assert a.carried == [] and [a.sentences[i].text for i in a.recheck] == ["Its bank paid."]
    assert a.replaced == {"c1": a.recheck} and a.removed == []
    _accounted(a, derive(a, _structured(1)))


def _echoed(first: Paragraph, kj: tuple[str, ...] = ("c1",)) -> DeliveredRun:
    """A delivered report whose key judgment "Varna grows." is word for word claim c1's text, as
    a report mapped by the structurer has it; `first` is the analysis paragraph that lists c1."""
    report = _one_paragraph(
        "x", ("c1", "Varna grows."), ("c2", "A bank financed it."), kj=kj
    ).report
    [section] = report.analysis
    second = Paragraph(text="Its bank paid.", claim_ids=["c2"])
    section = section.model_copy(update={"paragraphs": [first, second]})
    return DeliveredRun("d", report.model_copy(update={"analysis": [section]}))


def _paragraphs(derived) -> list[tuple[str, list[str]]]:
    return [(p.text, p.claim_ids) for s in derived.body.analysis for p in s.paragraphs]


def _recorded(derived) -> list[tuple[str, str | None, str | None]]:
    return [(s.origin.value, s.claim_id, s.parent_claim_id) for s in derived.edits.sentences]


@pytest.mark.parametrize(
    ("paragraph", "recorded"),
    [
        # the analysis paraphrases the claim: its paragraph holds it
        ("The port grew a lot.", [("model", None, None)]),
        # the analysis has the claim word for word too: that copy is the claim, not the judgment's
        ("Varna grows. It did so fast.", [("model", "c1", "c1"), ("model", None, None)]),
    ],
)
def test_an_unedited_report_keeps_a_claim_in_its_paragraph_when_a_key_judgment_repeats_it(
    paragraph, recorded
):
    """QC repro (H0, I0): a key judgment that is word for word a claim's text does not take the
    claim away from the analysis paragraph that lists it."""
    delivered = _echoed(Paragraph(text=paragraph, claim_ids=["c1"]))
    a = align(_report(*HEAD, paragraph, "Its bank paid."), delivered, PACK, [])
    assert a.carried == ["c1", "c2"] and a.removed == [] and a.replaced == {}
    assert a.to_check == []
    derived = derive(a, None)
    assert _paragraphs(derived) == [(paragraph, ["c1"]), ("Its bank paid.", ["c2"])]
    assert derived.body.key_judgments[0].claim_ids == ["c1"]
    # the key judgment's own sentences are its wording, no claim
    assert _recorded(derived) == [
        ("model", None, None),
        ("model", None, None),
        *recorded,
        ("model", None, None),
    ]
    edits = derived.edits
    assert (edits.unchanged, edits.edited, edits.added, edits.removed) == (2, 0, 0, 0)
    _accounted(a, derived)


@pytest.mark.parametrize(
    ("paragraph", "at"), [("The port grew a lot.", None), ("Varna grows. It did so fast.", "c1")]
)
def test_rewording_a_key_judgment_that_repeats_a_claim_keeps_the_claim_in_its_paragraph(
    paragraph, at
):
    """QC repro (H1, I1): the key judgment that was claim c1's text is reworded; c1 stands on its
    untouched paragraph (a paraphrase, or its own word-for-word copy) with its evidence, and the
    rewrite is a new claim the key judgment rests on as well."""
    delivered = _echoed(Paragraph(text=paragraph, claim_ids=["c1"]))
    report = _report(
        "# Varna",
        "# Key judgments",
        "Moderate confidence. Varna grows quickly.",
        "# Port",
        paragraph,
        "Its bank paid.",
    )
    a = align(report, delivered, PACK, [])
    assert a.carried == ["c1", "c2"] and a.removed == [] and a.replaced == {}
    assert a.recheck == [] and [a.sentences[i].text for i in a.new] == ["Varna grows quickly."]
    derived = derive(a, _structured(1))
    edits = derived.edits
    assert (edits.unchanged, edits.edited, edits.added, edits.removed) == (2, 1, 0, 0)
    assert _recorded(derived)[1:3] == [("analyst_edited", "e1", None), ("model", at, at)]
    assert derived.body.key_judgments[0].claim_ids == ["c1", "e1"]
    assert _paragraphs(derived) == [(paragraph, ["c1"]), ("Its bank paid.", ["c2"])]
    assert next(c for c in derived.body.claims if c.id == "c1").evidence == ["src1/u1"]
    _accounted(a, derived)


def test_a_claim_reworded_in_its_paragraph_is_not_carried_on_a_key_judgments_copy():
    """QC repro (I2): claim c1 is word for word in its paragraph and in the key judgment; the
    analyst rewords the paragraph's copy. The key judgment's copy does not stand for the claim:
    c1 is replaced by the rewrite, which is audited with c1 as its parent."""
    delivered = _echoed(Paragraph(text="Varna grows. It did so fast.", claim_ids=["c1"]))
    report = _report(*HEAD, "Varna shrinks. It did so fast.", "Its bank paid.")
    a = align(report, delivered, PACK, [])
    assert a.carried == ["c2"] and a.replaced == {"c1": [2]} and a.removed == []
    derived = derive(a, _structured(1))
    assert _recorded(derived) == [
        ("model", None, None),
        ("model", None, None),  # the key judgment's wording, as delivered
        ("analyst_edited", "e1", "c1"),
        ("model", None, None),
        ("model", None, None),
    ]
    assert derived.body.key_judgments[0].claim_ids == ["e1"]
    assert _paragraphs(derived) == [
        ("Varna shrinks. It did so fast.", ["e1"]),
        ("Its bank paid.", ["c2"]),
    ]
    assert [(p.text, p.claim_ids) for s in derived.delta.analysis for p in s.paragraphs] == [
        ("Varna shrinks.", ["e1"])
    ]
    _accounted(a, derived)


def test_a_paraphrase_edited_is_not_carried_on_a_key_judgments_copy_of_its_claim():
    """Claim c1's only word-for-word copy is the key judgment; the analysis paragraph that lists
    it holds it like any paraphrase, so an edit to that paragraph replaces c1."""
    delivered = _echoed(Paragraph(text="The port grew a lot.", claim_ids=["c1"]))
    a = align(_report(*HEAD, "The port grew a little.", "Its bank paid."), delivered, PACK, [])
    assert a.carried == ["c2"] and a.replaced == {"c1": [2]} and a.removed == []
    derived = derive(a, _structured(1))
    assert _recorded(derived)[1:3] == [("model", None, None), ("analyst_edited", "e1", "c1")]
    assert derived.body.key_judgments[0].claim_ids == ["e1"]
    _accounted(a, derived)


def test_a_claim_only_a_key_judgment_states_is_carried_on_the_key_judgments_sentence():
    """A claim no analysis paragraph lists or states, word for word a key judgment: that copy is
    the claim while it stands, and a rewrite of it replaces the claim."""
    delivered = _echoed(Paragraph(text="The port grew a lot.", claim_ids=[]))
    a = align(_report(*HEAD, "The port grew a lot.", "Its bank paid."), delivered, PACK, [])
    assert a.carried == ["c1", "c2"] and a.claim_at[1] == "c1" and a.to_check == []
    reworded = _report(
        "# Varna",
        "# Key judgments",
        "Moderate confidence. Varna grows quickly.",
        "# Port",
        "The port grew a lot.",
        "Its bank paid.",
    )
    a = align(reworded, delivered, PACK, [])
    assert a.carried == ["c2"] and a.replaced == {"c1": [1]} and a.to_judgment == {0: [1]}


@pytest.mark.parametrize(
    "second", ["Trade matters. Its bank paid.", "Trade matters. Its bank paid. It paid twice over."]
)
def test_an_edit_to_one_of_two_copies_of_a_sentence_is_charged_to_its_own_paragraph(second):
    """QC repro (J): "Trade matters." opens two paragraphs of paraphrased claims and the analyst
    rewrites the first copy. The first paragraph's claim is the one that is gone; the second
    paragraph, with its copy, keeps its claim and gains no other."""
    delivered = _two(
        Paragraph(text="Trade matters. The port grew.", claim_ids=["c1"]),
        Paragraph(text="Trade matters. Its bank paid.", claim_ids=["c2"]),
        kj=(),
    )
    a = align(
        _report(*HEAD, "Trade no longer matters. The port grew.", second), delivered, PACK, []
    )
    assert a.carried == ["c2"] and a.removed == [] and a.replaced == {"c1": [2, 3]}
    assert [a.sentences[i].text for i in a.recheck] == ["The port grew."]
    added = len(a.new) - 1
    derived = derive(a, _structured(2 + added))
    assert _recorded(derived)[2:6] == [
        ("analyst_edited", "e1", "c1"),
        ("model", "e2", "c1"),
        ("model", None, None),
        ("model", None, None),
    ]
    assert _paragraphs(derived) == [
        ("Trade no longer matters. The port grew.", ["e1", "e2"]),
        (second, ["e3", "c2"] if added else ["c2"]),
    ]
    _accounted(a, derived)


def test_a_claim_written_word_for_word_is_its_copy_in_the_paragraph_that_lists_it():
    """A sentence two paragraphs open with is claim c2's text; only the second paragraph lists
    c2, so c2 is that copy, and the first paragraph's copy is its own paraphrase's text."""
    delivered = _two(
        Paragraph(text="Trade matters. The port grew.", claim_ids=["c1"]),
        Paragraph(text="Trade matters. Its bank paid.", claim_ids=["c2"]),
        kj=(),
    )
    report = delivered.report
    claims = [report.claims[0], report.claims[1].model_copy(update={"text": "Trade matters."})]
    delivered = DeliveredRun("d", report.model_copy(update={"claims": claims}))
    file = _report(*HEAD, "Trade matters. The port grew.", "Trade matters. Its bank paid.")
    a = align(file, delivered, PACK, [])
    assert a.claim_at == [None, None, None, None, "c2", None] and a.carried == ["c1", "c2"]
    derived = derive(a, None)
    assert _paragraphs(derived) == [
        ("Trade matters. The port grew.", ["c1"]),
        ("Trade matters. Its bank paid.", ["c2"]),
    ]
    _accounted(a, derived)


def test_two_claims_of_the_same_words_are_each_their_own_copy():
    delivered = _one_paragraph(
        "The port grew. The port grew.", ("c1", "The port grew."), ("c2", "The port grew.")
    )
    a = align(_report(*HEAD, "The port grew. The port grew."), delivered, PACK, [])
    assert a.claim_at == [None, None, "c1", "c2"] and a.carried == ["c1", "c2"]
    # one copy deleted: the second claim is gone
    a = align(_report(*HEAD, "The port grew."), delivered, PACK, [])
    assert a.carried == ["c1"] and a.removed == ["c2"]


def test_a_copy_of_a_carried_claims_words_typed_into_the_analysis_is_not_checked():
    """Claim c1's only word-for-word copy is the key judgment and its paragraph holds it. The
    analyst types the key judgment's words into the paragraph: a sentence identical to a carried
    claim is that claim's text and no model reads it."""
    delivered = _echoed(Paragraph(text="The port grew a lot.", claim_ids=["c1"]))
    report = _report(*HEAD, "The port grew a lot. Varna grows.", "Its bank paid.")
    a = align(report, delivered, PACK, [])
    assert a.carried == ["c1", "c2"] and a.to_check == []
    derived = derive(a, None)
    assert _paragraphs(derived)[0] == ("The port grew a lot. Varna grows.", ["c1"])
    _accounted(a, derived)


def test_no_paragraph_of_the_analysts_file_is_left_out_of_the_derived_report():
    """Delivered text the analyst moved into the analysis from elsewhere (a key judgment's
    wording) stood for no claim there and is checked; a second copy of a carried claim's
    sentence is that claim's text, keeps no claim of its own and is not checked; both stay."""
    delivered = _one_paragraph("The port grew.", ("c1", "The port grew."))
    a = align(
        _report(*HEAD, "The port grew.", "The port grew.", "Varna grows."), delivered, PACK, []
    )
    assert a.carried == ["c1"] and a.new == []
    assert [a.sentences[i].text for i in a.recheck] == ["Varna grows."]
    derived = derive(a, _structured(1))
    assert [(p.text, p.claim_ids) for s in derived.body.analysis for p in s.paragraphs] == [
        ("The port grew.", ["c1"]),
        ("The port grew.", []),
        ("Varna grows.", ["e1"]),
    ]
    assert [(s.origin.value, s.claim_id, s.parent_claim_id) for s in derived.edits.sentences][
        -1
    ] == ("model", "e1", None)
    _accounted(a, derived)


def test_a_claim_cut_short_has_its_remaining_sentence_checked_again():
    """A claim written word for word over two sentences, the second deleted: the first is
    checked again as the claim's remainder; the claim beside it is carried and not sent."""
    delivered = _one_paragraph(
        "The port grew. This is unconfirmed. Its bank paid.",
        ("c1", "The port grew. This is unconfirmed."),
        ("c2", "Its bank paid."),
    )
    a = align(_report(*HEAD, "The port grew. Its bank paid."), delivered, PACK, [])
    assert a.carried == ["c2"] and a.replaced == {"c1": [2]} and a.removed == []
    derived = derive(a, _structured(1))
    assert [(s.origin.value, s.claim_id, s.parent_claim_id) for s in derived.edits.sentences][
        2:
    ] == [("model", "e1", "c1"), ("model", "c2", "c2")]
    assert [(p.text, p.claim_ids) for s in derived.delta.analysis for p in s.paragraphs] == [
        ("The port grew.", ["e1"])
    ]
    _accounted(a, derived)


def test_the_delta_holds_no_unchanged_claims_sentence():
    """Criterion 2 at the alignment: an edit beside an unchanged claim in one paragraph, and a key
    judgment worded as that claim. The delta the auditor reads keeps only the edit of the
    paragraph, and none of the delivered text it keeps for context is the unchanged claim."""
    delivered = _one_paragraph(
        "The port grew. Its bank paid.",
        ("c1", "The port grew."),
        ("c2", "Its bank paid."),
        kj=("c1", "c2"),
    )
    report = delivered.report
    kj = report.key_judgments[0].model_copy(update={"text": "The port grew. Ports matter."})
    delivered = DeliveredRun(
        "d",
        report.model_copy(update={"key_judgments": [kj], "scope_note": "The port grew."}),
    )
    a = align(
        _report(
            "# Varna",
            "# Key judgments",
            "Moderate confidence. The port grew. Ports matter.",
            "# Scope note",
            "The port grew.",
            "# Port",
            "The port grew. Its bank paid in full.",
        ),
        delivered,
        PACK,
        [],
    )
    assert a.carried == ["c1"] and a.replaced == {"c2": [a.new[0]]}
    derived = derive(a, _structured(1))
    assert [p.text for s in derived.body.analysis for p in s.paragraphs] == [
        "The port grew. Its bank paid in full."
    ]
    assert [(p.text, p.claim_ids) for s in derived.delta.analysis for p in s.paragraphs] == [
        ("Its bank paid in full.", ["e1"])
    ]
    assert [(k.text, k.claim_ids) for k in derived.delta.key_judgments] == [
        ("Ports matter.", ["e1"])
    ]
    assert "The port grew" not in json.dumps(derived.delta.model_dump(exclude={"claims"}))


def _numbered(*paragraphs: tuple[str, str, str]) -> DeliveredRun:
    """A delivered report with two sources, so its paragraphs end in reference numbers: each
    paragraph (text, claim id, source id) is one claim citing that source."""
    report = _one_paragraph("x", ("c0", "x"), kj=("c0",)).report.model_copy(
        update={
            "key_judgments": [],
            "sources": [
                SourceEntry(source_id="src1", descriptor="a report"),
                SourceEntry(source_id="src2", descriptor="a report"),
            ],
            "analysis": [
                Section(
                    heading="Port",
                    paragraphs=[Paragraph(text=t, claim_ids=[cid]) for t, cid, _ in paragraphs],
                )
            ],
            "claims": [
                Claim(id=cid, text=t, kind=F, evidence=[f"{src}/u1"]) for t, cid, src in paragraphs
            ],
        }
    )
    return DeliveredRun("d", report)


SOURCES = [text_source("src1", "A."), text_source("src2", "B.")]


def test_a_reference_number_is_set_aside_only_where_the_render_wrote_it():
    """QC repro: "Traffic rose by 4." cites source 2 and renders as "...4.2"; the analyst's
    "...4.1" is a rewrite, though another paragraph cites source 1."""
    delivered = _numbered(("The port grew.", "c1", "src1"), ("Traffic rose by 4.", "c2", "src2"))
    a = align(_report("# Port", "The port grew.1", "Traffic rose by 4.2"), delivered, PACK, SOURCES)
    assert a.new == [] and a.carried == ["c1", "c2"]  # as delivered, reference numbers and all
    a = align(_report("# Port", "The port grew.1", "Traffic rose by 4.1"), delivered, PACK, SOURCES)
    assert a.carried == ["c1"] and [a.sentences[i].text for i in a.new] == ["Traffic rose by 4.1"]
    assert a.replaced == {"c2": a.new}


def test_an_analysts_sentence_ending_in_digits_is_checked_as_written():
    """QC repro: a new sentence ending in a reference number used elsewhere in the report is
    sent to the structurer, and recorded, exactly as the analyst wrote it."""
    delivered = _numbered(("The port grew.", "c1", "src1"))
    a = align(_report("# Port", "The port grew.1", "Traffic rose by 4.1"), delivered, PACK, SOURCES)
    assert [u.text for u in a.new_report().units] == ["Traffic rose by 4.1"]
    derived = derive(a, _structured(1))
    assert derived.edits.sentences[-1].text == "Traffic rose by 4.1"


def _structured(n: int):
    from corelata.schema import ReportBody

    return ReportBody(
        title="",
        handling_marking="",
        key_judgments=[],
        scope_note="",
        sources=[],
        analysis=[],
        alternatives=[],
        gaps_and_indicators=[],
        claims=[Claim(id=f"c{i}", text=f"s{i}", kind=ClaimKind.FACT) for i in range(1, n + 1)],
    )


def test_markdown_renders_and_generated_sections_are_read_as_delivered():
    """The renders' own appendices (their list items) are never the analyst's text, and a
    Markdown copy of the report reads as delivered."""
    delivered = DeliveredRun("d", _paraphrased())
    md = [
        "# Varna",
        "UNCLASSIFIED",
        "## Key judgments",
        "- **Moderate confidence.** Varna grows.",
        "## 1. Port",
        "Varna grows.",
        "The port grew. Its bank paid.",
        "Traffic rose by a lot.",
        "## Cited passages",
        "Anything at all here.",
        "## Audit findings open at delivery",
        "icd203.tc.8 (major): whatever.",
    ]
    report = _report(*md)
    generated = {"Anything at all here.", "icd203.tc.8 (major): whatever."}
    units = [
        u.model_copy(update={"kind": BlockKind.LIST_ITEM}) if u.text in generated else u
        for u in report.units
    ]
    a = align(report.model_copy(update={"units": units}), delivered, PACK, [])
    assert a.new == [] and a.removed == [] and a.carried == ["c1", "c2", "c3", "c4"]
    assert len(a.sentences) == 6
    # the key judgment's wording typed as a paragraph of the analysis stands for no claim there
    assert [a.sentences[i].text for i in a.recheck] == ["Varna grows."]
    assert [p.claim_ids for x in derive(a, _structured(1)).body.analysis for p in x.paragraphs] == [
        ["e1"],
        ["c1", "c2"],
        ["c3"],
    ]


def test_a_claim_written_word_for_word_is_found_across_sentences():
    report = _paraphrased().model_copy(
        update={
            "claims": [
                Claim(id="c1", text="The port grew. Its bank paid.", kind=ClaimKind.FACT),
                Claim(id="c3", text="Traffic rose 40%.", kind=ClaimKind.FACT),
            ],
            "key_judgments": [],
            "analysis": [
                Section(
                    heading="Port",
                    paragraphs=[Paragraph(text="The port grew. Its bank paid.", claim_ids=["c1"])],
                )
            ],
        }
    )
    a = align(
        _report("# Port", "The port grew. Its bank paid."), DeliveredRun("d", report), PACK, []
    )
    assert a.claim_at == ["c1", "c1"] and a.carried == ["c1", "c3"]


def _random_sentences(count: int, seed: int) -> list[str]:
    """`count` sentences of 22 words each, none another seed's."""
    rng = random.Random(seed)

    def word() -> str:
        return "".join(rng.choice("bdfgklmnprstv") + rng.choice("aeiou") for _ in range(3))

    return [f"{seed} {' '.join(word() for _ in range(21))}." for _ in range(count)]


def _long_report(sentences: list[str]) -> DeliveredRun:
    """A delivered report whose analysis is `sentences`, ten to a paragraph, each paragraph
    listing a paraphrased claim of its own."""
    texts = [" ".join(sentences[i : i + 10]) for i in range(0, len(sentences), 10)]
    report = _paraphrased().model_copy(
        update={
            "analysis": [
                Section(
                    heading="Port",
                    paragraphs=[
                        Paragraph(text=t, claim_ids=[f"c{n}"]) for n, t in enumerate(texts)
                    ],
                )
            ],
            "claims": [
                Claim(id=f"c{n}", text=f"Claim {n} holds.", kind=F) for n in range(len(texts))
            ],
            "key_judgments": [
                KeyJudgment(text="Varna grows.", confidence="moderate", claim_ids=["c0"])
            ],
        }
    )
    return DeliveredRun("d", report)


def test_a_thousand_rewritten_sentences_align_in_seconds(monkeypatch):
    """CRL-223: 1,000 new sentences against 1,000 that are gone took ~11 minutes, comparing each
    with each. The comparing stops at `PAIR_BUDGET`; these are no rewrites, so all are added.
    The bound is counted (comparisons) as well as timed, and timed without the coverage tracer,
    which slows difflib about twofold: the 5 s is the product's time, not the tracer's."""
    delivered = _long_report(_random_sentences(1000, 1))
    new = _random_sentences(1000, 2)
    report = _report(*HEAD, *(" ".join(new[i : i + 10]) for i in range(0, 1000, 10)))
    compared = 0
    similarity = edits_module._similarity

    def counted(a: str, b: str) -> float:
        nonlocal compared
        compared += 1
        return similarity(a, b)

    monkeypatch.setattr(edits_module, "_similarity", counted)
    tracer = sys.gettrace()
    sys.settrace(None)
    try:
        started = time.perf_counter()
        a = align(report, delivered, PACK, [])
        elapsed = time.perf_counter() - started
    finally:
        sys.settrace(tracer)
    assert compared <= edits_module.PAIR_BUDGET
    assert elapsed < 5
    assert [a.sentences[i].text for i in a.new] == new
    assert a.edited == set() and a.parents == {} and len(a.removed) == 100
    derived = derive(a, _structured(len(a.to_check)))
    assert derived.edits.added == 1000 and derived.edits.edited == 0


def _two_rewrites() -> tuple:
    """Two delivered paragraphs, each with a sentence the analyst reworded in place."""
    report = _report(*HEAD, "The port grew. Its bank paid in full.", "Traffic rose by a whole lot.")
    return report, DeliveredRun("d", _paraphrased())


@pytest.mark.parametrize(("budget", "edited"), [(4, [3, 4]), (2, [3, 4]), (1, [3]), (0, [])])
def test_past_the_pair_budget_a_rewrite_is_added(monkeypatch, budget, edited):
    """CRL-223: pairs are compared nearest first (each new sentence with the gone sentence where
    it stands in the delivered order), and only `PAIR_BUDGET` of them; a sentence no compared pair
    matched is the analyst's addition, and nothing fails."""
    monkeypatch.setattr(edits_module, "PAIR_BUDGET", budget)
    report, delivered = _two_rewrites()
    a = align(report, delivered, PACK, [])
    assert a.new == [3, 4] and sorted(a.edited) == edited
    derived = derive(a, _structured(len(a.to_check)))
    origins = {s.text: s.origin.value for s in derived.edits.sentences}
    assert [origins[a.sentences[i].text] for i in a.new] == [
        "analyst_edited" if i in edited else "analyst_added" for i in a.new
    ]
    _accounted(a, derived)


def test_a_long_pair_counts_as_many_pairs(monkeypatch):
    """Comparing costs about the product of the two lengths: a pair longer than `PAIR_CHARS`
    squared counts as that many pairs."""
    tail = " and then some more words about the port of Varna" * 8
    delivered = _one_paragraph(f"The port grew{tail}.", ("c1", "Capacity expanded."))
    report = _report(*HEAD, f"The port grew a lot{tail}.")
    cost = len(f"the port grew a lot{tail}.") * len(f"the port grew{tail}.") // 150**2
    assert cost > 1
    monkeypatch.setattr(edits_module, "PAIR_BUDGET", cost - 1)
    assert align(report, delivered, PACK, []).edited == set()
    monkeypatch.setattr(edits_module, "PAIR_BUDGET", cost)
    assert align(report, delivered, PACK, []).edited == {2}


def test_a_pair_its_lengths_rule_out_counts_as_one():
    """A pair `real_quick_ratio` rules out is never compared, so it costs one pair, however long:
    a long gone sentence does not spend the budget the sentences near it need."""
    budget = edits_module._Budget(2, None)
    assert budget.similarity("a" * 3000, "b" * 130) == 0.0 and budget.left == 1
    long = "the port grew " * 30
    assert budget.similarity(long, long) is None and budget.left == 0


def test_a_stopped_alignment_ends_at_its_next_pair():
    """CRL-223: the pipeline sets `stop` when the run is cancelled; the alignment, in its thread,
    raises rather than finish."""
    report, delivered = _two_rewrites()
    stop = threading.Event()
    assert align(report, delivered, PACK, [], stop=stop).edited == {3, 4}
    stop.set()
    with pytest.raises(AlignmentCancelled):
        align(report, delivered, PACK, [], stop=stop)


def test_new_claim_ids_skip_the_delivered_ones():
    assert new_claim_ids({"e1", "e3"}, 3) == ["e2", "e4", "e5"]


def _finding(rule: str, verdict: Verdict, claims: list[str] | None = None) -> Finding:
    return Finding(
        rule_id=rule,
        verdict=verdict,
        evidence="x",
        claim_ids=claims or [],
        severity="minor",
        route_to="writer",
        iteration=2,
    )


def test_merge_findings_prefers_failures_then_fresh_verdicts_then_the_delivered_ones():
    rules = [r.id for r in PACK.rules][:7]
    a, b, c, d, e, f, g = rules
    fresh = [
        _finding(a, Verdict.FAIL, ["e1"]),
        _finding(b, Verdict.PASS),
        _finding(c, Verdict.NOT_APPLICABLE),
        _finding(d, Verdict.NOT_APPLICABLE),
        _finding(e, Verdict.NOT_APPLICABLE),
    ]
    old = [
        _finding(a, Verdict.FAIL, ["c1"]),
        _finding(b, Verdict.FAIL, ["c1", "c9"]),
        _finding(c, Verdict.PASS),
        _finding(d, Verdict.FAIL, ["c9"]),
        _finding(f, Verdict.FAIL, ["c9"]),
        _finding(g, Verdict.FAIL),
    ]
    out = {x.rule_id: x for x in merge_findings(PACK, fresh, old, {"c1"})}
    assert out[a].claim_ids == ["e1"]
    assert out[b].verdict is Verdict.FAIL and out[b].claim_ids == ["c1"]
    assert out[b].iteration == 0 and out[b].severity == PACK.rules[1].severity.value
    assert out[c].verdict is Verdict.PASS  # the delivered verdict stands for the carried claims
    assert out[d].verdict is Verdict.NOT_APPLICABLE and out[d].evidence == "x"  # audited afresh
    assert out[e].verdict is Verdict.NOT_APPLICABLE
    assert out[f].verdict is Verdict.NOT_APPLICABLE
    assert out[f].evidence == CARRIED_ONLY_REMOVED.format(ids="c9")
    assert out[g].verdict is Verdict.FAIL  # a report-wide failure stands
    assert set(out) == {a, b, c, d, e, f, g}


# ---------------------------------------------------------------- scenarios


def test_an_edited_report_scenario_names_what_it_needs(tmp_path):
    body = {
        "name": "s",
        "kind": "check",
        "sources": [{"id": "src1", "paragraphs": ["A."]}],
        "expect": {"state": "completed"},
    }
    for extra, message in (
        (
            {"derived_from": {"statement": "x"}, "report": {"id": "r", "paragraphs": ["A."]}},
            "derived_from is for",
        ),
        ({"edits": [{"old": "a"}], "report": {"id": "r", "paragraphs": ["A."]}}, "edits need"),
        (
            {"kind": "report", "statement": "s", "derived_from": {"statement": "x"}},
            "derived_from is for",
        ),
    ):
        path = tmp_path / "s.yaml"
        path.write_text(yaml.safe_dump({**body, **extra}), encoding="utf-8")
        with pytest.raises(ScenarioError, match=message):
            load_scenario(path)
    assert Scenario.model_validate({**body, "derived_from": {"statement": "x"}}).edits == []


def test_an_edit_must_name_one_paragraph():
    report = _report("A b.", "A c.")
    with pytest.raises(ScenarioError, match="2 paragraphs contain 'A'"):
        apply_edits(report, [edit("A", "B")])


async def test_a_scenario_whose_delivered_run_has_no_report_is_an_error(make_config, fake_backend):
    from corelata.scenarios import run_scenario

    scenario = Scenario.model_validate(
        {
            "name": "s",
            "kind": "check",
            "derived_from": {"statement": "nothing about this at all"},
            "sources": [{"id": "src1", "paragraphs": ["Unrelated text."]}],
            "expect": {"state": "completed"},
        }
    )
    with pytest.raises(ScenarioError, match="delivered no report"):
        await run_scenario(
            scenario,
            make_config(),
            backends={"fake": fake_backend},
            prompts=PromptLibrary(),
            log=CallLog(),
        )


def test_compare_reports_wrong_and_missing_edits():
    from corelata.scenarios import ScenarioEdits, _compare_edits

    rec = RunRecord.model_validate(
        {
            "corelata_version": "x",
            "run_id": "r",
            "created_at": NOW,
            "value_statement": "",
            "pack_name": "p",
            "pack_hash": "h",
            "pack_snapshot": {},
            "config_hash": "c",
            "prompt_versions": {},
            "max_iterations": 0,
            "usage": {"calls": 0, "tokens_in": 0, "tokens_out": 0, "by_role": {}},
        }
    )
    expected = ScenarioEdits(unchanged=1, edited=0, added=0, removed=0)
    assert _compare_edits(expected, rec) == ["edits: the report records no edits"]
    a = align(
        _report("# Port", "Traffic rose by a lot."), DeliveredRun("d", _paraphrased()), PACK, []
    )
    report = _paraphrased().model_copy(
        update={
            "metadata": ReportMetadata(pack_name="p", pack_hash="h", edits=derive(a, None).edits)
        }
    )
    [message] = _compare_edits(expected, rec.model_copy(update={"report": report}))
    assert message.startswith("edits: expected {'unchanged': 1") and "'removed': 2" in message


# ---------------------------------------------------------------- CLI


def test_corelata_check_from_run_checks_only_the_edits(config_path, tmp_path, capsys):  # noqa: F811
    sources = tmp_path / "port.txt"
    sources.write_text("\n\n".join(PORT), encoding="utf-8")
    delivered_dir = tmp_path / "delivered"
    argv = ["--config", str(config_path), "--out", str(delivered_dir)]
    assert main(["run", str(sources), "--statement", STATEMENT, *argv]) in (0, 3)
    capsys.readouterr()
    edited = tmp_path / "edited.docx"
    shutil.copy(delivered_dir / "report.docx", edited)
    out = tmp_path / "check"
    code = main(
        ["check", str(edited), "--from-run", str(delivered_dir), "--config", str(config_path)]
        + ["--out", str(out), "--statement", "Shippers care about Varna"]
    )
    assert code in (0, 3), capsys.readouterr()
    trace = json.loads((out / "trace.json").read_text(encoding="utf-8"))
    assert (
        trace["derived_from_run_id"]
        == json.loads((delivered_dir / "trace.json").read_text(encoding="utf-8"))["run_id"]
    )
    assert trace["llm_calls"] == []  # nothing was edited
    assert trace["value_statement"] == "Shippers care about Varna"
    assert trace["report"]["metadata"]["edits"]["added"] == 0


def test_corelata_check_from_run_usage_errors(config_path, tmp_path, capsys, monkeypatch):  # noqa: F811
    report = tmp_path / "r.txt"
    report.write_text("A sentence.", encoding="utf-8")
    base = ["check", str(report), "--config", str(config_path)]
    # the source comes before the options: Python 3.12's argparse takes no positional after them
    with_source = ["check", str(report), str(report), "--config", str(config_path)]
    assert main([*with_source, "--from-run", "nope"]) == 2
    assert "give no sources" in capsys.readouterr().err
    assert main([*base, "--from-run", "nope", "--profile", "x"]) == 2
    assert "pack and profile" in capsys.readouterr().err
    monkeypatch.chdir(tmp_path)
    assert main([*base, "--from-run", "nope"]) == 2
    assert "no trace.json" in capsys.readouterr().err
    checked = tmp_path / "corelata-out" / "k"
    checked.mkdir(parents=True)
    record = {
        "corelata_version": "x",
        "run_id": "k",
        "kind": "check",
        "created_at": NOW.isoformat(),
        "value_statement": "",
        "pack_name": "p",
        "pack_hash": "h",
        "pack_snapshot": {},
        "config_hash": "c",
        "prompt_versions": {},
        "max_iterations": 0,
        "usage": {"calls": 0, "tokens_in": 0, "tokens_out": 0, "by_role": {}},
    }
    (checked / "trace.json").write_text(json.dumps(record), encoding="utf-8")
    assert main([*base, "--from-run", "k"]) == 2
    assert "delivered no report of its own" in capsys.readouterr().err


def test_corelata_check_from_run_refuses_a_source_as_the_report(config_path, tmp_path, capsys):  # noqa: F811
    sources = tmp_path / "port.txt"
    sources.write_text("\n\n".join(PORT), encoding="utf-8")
    delivered_dir = tmp_path / "delivered"
    argv = ["--config", str(config_path), "--out", str(delivered_dir)]
    assert main(["run", str(sources), "--statement", STATEMENT, *argv]) in (0, 3)
    capsys.readouterr()
    code = main(
        ["check", str(sources), "--from-run", str(delivered_dir), "--config", str(config_path)]
    )
    assert code == 2 and "is a source of run" in capsys.readouterr().err


@pytest.mark.parametrize("ch", ["\x01", "\x0b"], ids=ascii)
@pytest.mark.parametrize("raw", [False, True], ids=["cleaned export", "older export"])
def test_a_claim_with_a_control_character_is_still_its_own_sentence(ch, raw):
    """CRL-307: the exports leave control characters out, the stored claim keeps them. The claim is
    still matched word for word: carried while its sentence stands, removed once it is deleted.
    An HTML or Markdown file downloaded before CRL-307 holds the character and reads the same."""
    text = f"The port{ch} grew.{ch} It grew{ch} fast."
    delivered = _one_paragraph(f"{text} Traffic rose.", ("c1", text))
    delivered.report.analysis[0].paragraphs[0].claim_ids = []  # stated, listed by no paragraph
    left = f"{text} Traffic rose." if raw else printable(f"{text} Traffic rose.")
    a = align(_report(*HEAD, left), delivered, PACK, [])
    assert a.carried == ["c1"] and a.new == [] and a.recheck == []
    assert a.claim_at == [None, None, "c1", "c1", None]
    gone = align(_report(*HEAD, "Traffic rose."), delivered, PACK, [])
    assert gone.carried == [] and gone.removed == ["c1"]
    assert delivered.report.claims[0].text == text
