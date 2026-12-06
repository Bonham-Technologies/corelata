"""CRL-168: a check of a report the analyst edited after delivery re-checks only what changed and
records who wrote each sentence."""

import json
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from corelata.cli import main
from corelata.exports import render_outputs
from corelata.ingest.units import make_source
from corelata.llm.agent import CallLog
from corelata.llm.payload import parse_input
from corelata.llm.types import PermanentBackendError
from corelata.pipeline import RunOptions, load_run_pack, run_check, run_report
from corelata.prompts.library import PromptLibrary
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
    SourceUnit,
    Verdict,
)
from corelata.stages.edits import (
    CARRIED_ONLY_REMOVED,
    DeliveredRun,
    align,
    derive,
    merge_findings,
    new_claim_ids,
)
from corelata.stages.structure import REPORT_ID
from corelata.standards.schema import ResolvedPack
from corelata.testing.sources import text_source
from tests.stages.conftest import PORT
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
        *edits, cfg=None, pack=None, marks=(), statement="", observer=None, down=None, append=""
    ):
        cfg = cfg or make_config()
        pack = pack or load_run_pack(cfg, None)
        llm = {"backends": {"fake": fake_backend}, "prompts": PromptLibrary()}
        delivered = await run_report(
            cfg,
            [text_source("src1", *PORT)],
            RunOptions(value_statement=STATEMENT, run_id="d1"),
            log=CallLog(),
            pack=pack,
            now=lambda: NOW,
            **llm,
        )
        fake_backend.requests.clear()
        if down is not None:  # the check's own calls fail, not the delivered run's
            fake_backend.script(down, *[PermanentBackendError("down")] * 2)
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
                derived_from=DeliveredRun("d1", delivered.report, final, list(marks)),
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


@pytest.mark.parametrize("fmt", ["docx", "md", "html"])
async def test_every_render_of_an_unedited_report_reads_as_delivered(
    edited_check, make_config, fmt
):
    """Each render the analyst can download, with every section the renders add (cited passages,
    how the report was produced) and the HTML footer, aligns with no sentence of the analyst's."""
    delivered, _ = await edited_check(cfg=make_config(pipeline={"evidence_quotes": "required"}))
    pack = ResolvedPack.model_validate(delivered.pack_snapshot)
    pack = pack.model_copy(
        update={"format": pack.format.model_copy(update={"production_statement": True})}
    )
    data = render_outputs(delivered, pack, with_claim_ids=False, formats=(fmt,))[f"report.{fmt}"]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"report.{fmt}"
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        report = make_source(REPORT_ID, path)
    a = align(report, DeliveredRun("d1", delivered.report), pack, delivered.sources)
    assert [a.sentences[i].text for i in a.new] == []
    assert a.removed == [] and a.carried == ["c0", "c1", "c2", "c3"]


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
    assert a.carried == ["c3", "c4"] and a.removed == []
    assert a.replaced == {"c1": [3], "c2": [3]}
    derived = derive(a, None if not a.new else _structured(len(a.new)))
    assert [c.id for c in derived.body.claims] == ["e1", "c3", "c4"]
    assert derived.body.key_judgments[0].claim_ids == ["e1"]
    assert [p.claim_ids for s in derived.body.analysis for p in s.paragraphs] == [
        ["e1"],
        ["c3"],
    ]
    edits = derived.edits
    assert [s.origin.value for s in edits.sentences] == [
        "model",
        "model",
        "model",
        "analyst_edited",
        "model",
    ]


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
    assert [p.claim_ids for x in derive(a, None).body.analysis for p in x.paragraphs] == [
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
    assert main([*base, "--from-run", "nope", str(report)]) == 2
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
