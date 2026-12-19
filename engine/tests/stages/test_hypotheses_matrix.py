"""CRL-149: the hypotheses-by-evidence matrix as an optional template section. With
`hypotheses_matrix` in its template's `section_order` a pack has the writer say, for the main
judgment and for each alternative, which claims are consistent with it and which inconsistent;
an id that names no claim is a repair, and an alternative with no inconsistent claim and no "no
discriminating evidence" flag fails icd203.tc.4. The review screen shows the matrix; the renders
do not (the owner's option A). A pack without the section sends the schema and prompts and
renders the reports it did before."""

import hashlib
import io
import itertools
import json
from pathlib import Path

import pytest
import yaml
from docx import Document

from corelata.hypotheses import HYPOTHESES_FIX, hypothesis_problems, reply_errors
from corelata.ingest.units import source_from_paragraphs
from corelata.llm.agent import CallLog
from corelata.llm.schema import strict_json_schema
from corelata.pipeline import RunOptions, run_check
from corelata.prompts.library import PromptLibrary
from corelata.render.docx import render_docx
from corelata.render.html import render_html
from corelata.render.markdown import render_markdown
from corelata.scenarios import Scenario, run_scenario
from corelata.schema import (
    Alternative,
    Finding,
    HypothesisEvidence,
    Report,
    ReportBody,
    RunState,
    Verdict,
)
from corelata.stages.audit import ENGINE_CHECK, apply_engine_checks, engine_only_findings
from corelata.stages.convey import conveyor_validator
from corelata.stages.report_schema import report_output_type
from corelata.stages.structure import REPORT_ID
from corelata.stages.write import report_schema, report_validator, run_writer, shape_reply
from corelata.standards.loader import find_pack_dir, load_pack
from corelata.testing.sources import text_source
from corelata.testing.synthetic import synthetic_response
from tests.render.fixtures import PACK, SOURCES, make_report
from tests.stages.conftest import PORT
from tests.standards.test_loader import write_pack

REFS = ["src1/u1", "src1/u2", "src2/u1"]
SOURCE_IDS = ["src1", "src2"]
ACCESS = ["direct", "indirect", "unknown"]
GOLDEN = Path(__file__).parent / "golden" / "report-body-before-crl149.json"
SECTION = "hypotheses_matrix"


def house_pack(root: Path, sections: tuple[str, ...] = (SECTION,)) -> Path:
    """`house`: the base pack with a template that lists `sections` after the alternatives."""
    base = find_pack_dir("icd203-base", None) / "template.yaml"
    template = yaml.safe_load(base.read_text(encoding="utf-8"))
    order = template["section_order"]
    at = order.index("alternatives") + 1
    template["section_order"] = [*order[:at], *sections, *order[at:]]
    write_pack(root, "house", rules=[], extends="icd203-base", template=template, lexicon=None)
    return root


@pytest.fixture
def packs(tmp_path) -> Path:
    return house_pack(tmp_path / "packs")


@pytest.fixture
def house(packs, make_config):
    return make_config(standards={"packs_dir": str(packs), "default_pack": "house"})


@pytest.fixture
def house_pack_resolved(packs):
    return load_pack("house", packs_dir=packs)


def _sha(data: object) -> str:
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


# --- criterion 1: opt-in; without the section, the same schema, prompts and renders ---------


def test_without_the_section_the_per_call_schema_is_byte_identical():
    """The golden holds the sha256 of every combination of the earlier switches' schema, made
    on main before CRL-149 (bd08069); a template without the section sends each, byte for
    byte."""
    want = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert len(want) == 128
    switches = itertools.product([False, True], repeat=7)
    for quotes, access, summary, prior, marking, assumptions, indicators in switches:
        key = (
            f"quotes={int(quotes)},access={int(access)},summary={int(summary)},"
            f"prior={int(prior)},marking={int(marking)},assumptions={int(assumptions)},"
            f"indicators={int(indicators)}"
        )
        for off in ({}, {"hypotheses": False}, {"hypotheses": False, "claim_ids": ["c1"]}):
            schema = report_output_type(
                REFS,
                SOURCE_IDS,
                quotes=quotes,
                access_terms=ACCESS if access else (),
                summary=summary,
                prior_run_ids=("r1",) if prior else (),
                marking=marking,
                assumptions=assumptions,
                indicators=indicators,
                **off,
            ).model_json_schema()
            assert _sha(schema) == want[key], key


def test_the_base_pack_does_not_have_the_section(house_pack_resolved):
    """The owner's ruling: opt-in; the base pack's template is unchanged."""
    pack = load_pack("icd203-base")
    assert not pack.hypotheses_matrix
    assert pack.for_check() is pack
    assert house_pack_resolved.hypotheses_matrix
    checked = house_pack_resolved.for_check()
    assert not checked.hypotheses_matrix and SECTION not in checked.template.section_order
    assert house_pack_resolved.hypotheses_matrix  # the pack itself is unchanged


def _alternatives(report: Report) -> Report:
    return report.model_copy(
        update={
            "alternatives": [
                Alternative(
                    hypothesis="Flat.",
                    assessment="Unlikely.",
                    claim_ids=["c1"],
                    consistent=["c1"],
                    inconsistent=[],
                    no_discriminating_evidence=True,
                )
            ],
            "main_judgment_evidence": HypothesisEvidence(consistent=["c1"], inconsistent=[]),
        }
    )


def test_the_renders_never_show_the_matrix(house_pack_resolved):
    """Criterion 5 (owner's option A): the matrix is the review screen's alone. Markdown, HTML and
    DOCX render a report with the matrix's entries exactly as the same report without them, with
    the section in the pack or not."""
    plain = make_report()
    report = _alternatives(plain)
    bare = report.model_copy(
        update={
            "alternatives": [
                Alternative(hypothesis="Flat.", assessment="Unlikely.", claim_ids=["c1"])
            ],
            "main_judgment_evidence": None,
        }
    )
    for pack in (PACK, house_pack_resolved):
        for ids in (False, True):
            assert render_markdown(report, pack, SOURCES, with_claim_ids=ids) == render_markdown(
                bare, pack, SOURCES, with_claim_ids=ids
            )
            assert render_html(report, pack, SOURCES, with_claim_ids=ids) == render_html(
                bare, pack, SOURCES, with_claim_ids=ids
            )
            texts = [
                [p.text for p in Document(io.BytesIO(render_docx(r, pack, SOURCES))).paragraphs]
                for r in (report, bare)
            ]
            assert texts[0] == texts[1]


def test_a_stored_report_from_before_loads_and_dumps_as_it_was():
    """An additive format change: a report stored before CRL-149 has none of the fields; it loads
    with them empty and dumps byte for byte as it was stored."""
    stored = make_report().model_dump(mode="json")
    assert "main_judgment_evidence" not in stored
    assert set(stored["alternatives"][0]) == {"hypothesis", "assessment", "claim_ids"}
    loaded = Report.model_validate(stored)
    assert loaded.main_judgment_evidence is None
    alt = loaded.alternatives[0]
    assert alt.consistent == [] and alt.inconsistent == [] and not alt.no_discriminating_evidence
    assert loaded.model_dump(mode="json") == stored
    with_matrix = _alternatives(loaded).model_dump(mode="json")
    assert with_matrix["main_judgment_evidence"] == {"consistent": ["c1"], "inconsistent": []}
    assert with_matrix["alternatives"][0]["no_discriminating_evidence"] is True
    assert Report.model_validate(with_matrix) == _alternatives(loaded)


async def test_a_base_pack_run_asks_for_nothing_and_fails_nothing(run, fake_backend):
    source = text_source("src1", *PORT, "NODISCRIMINATING appears in the Varna coverage.")
    rec = await run(source)
    assert rec.state is RunState.COMPLETED and rec.prompt_versions["writer"] == 12
    writer = [r for r in fake_backend.requests if "You are the writer" in r.messages[0].content]
    assert writer
    for request in writer:
        assert "main_judgment_evidence" not in request.json_schema["properties"]
        alt = request.json_schema["$defs"]["Alternative"]
        assert list(alt["properties"]) == ["hypothesis", "assessment", "claim_ids"]
        assert "no_discriminating_evidence" not in request.messages[0].content
    assert rec.report is not None and rec.report.main_judgment_evidence is None
    dumped = rec.report.model_dump()
    assert "main_judgment_evidence" not in dumped
    assert "inconsistent" not in dumped["alternatives"][0]
    assert not [f for f in rec.findings if f.evidence.startswith(ENGINE_CHECK)]


# --- the section on: schema, prompt, shaping ----------------------------------------------------


def _ref_siblings(node: object) -> list[dict]:
    """Every `$ref` in a schema that has another keyword beside it."""
    if isinstance(node, list):
        return [found for item in node for found in _ref_siblings(item)]
    if not isinstance(node, dict):
        return []
    here = [node] if "$ref" in node and len(node) > 1 else []
    return here + [found for value in node.values() for found in _ref_siblings(value)]


def test_the_section_adds_its_fields_inside_the_strict_subset():
    model = report_output_type(REFS, SOURCE_IDS, hypotheses=True, indicators=True)
    schema = model.model_json_schema()
    assert list(schema["properties"])[-2:] == ["indicators", "main_judgment_evidence"]
    assert schema["properties"]["main_judgment_evidence"] == {"$ref": "#/$defs/HypothesisEvidence"}
    alt = schema["$defs"]["Alternative"]
    assert list(alt["properties"]) == [
        "hypothesis",
        "assessment",
        "claim_ids",
        "consistent",
        "inconsistent",
        "no_discriminating_evidence",
    ]
    # the writer's claims have no ids yet: plain strings, checked by the validator
    assert alt["properties"]["inconsistent"]["items"] == {"type": "string"}
    strict = strict_json_schema(schema)
    assert not _ref_siblings(strict)
    assert strict["required"][-1] == "main_judgment_evidence"
    for name in ("Alternative", "HypothesisEvidence"):
        item = strict["$defs"][name]
        assert item["required"] == list(item["properties"])
        assert item["additionalProperties"] is False
    assert "default" not in json.dumps(strict)


def test_known_claim_ids_are_an_enum_in_the_schema():
    """Criterion 2, schema first: where the claims exist before the call (the conveyor edits a
    draft) every id list of the matrix is drawn from them, so a `json_schema` server cannot
    generate an unknown one."""
    schema = report_output_type(
        REFS, SOURCE_IDS, hypotheses=True, claim_ids=["c1", "c2"]
    ).model_json_schema()
    assert schema["$defs"]["ClaimId"]["enum"] == ["c1", "c2"]
    items = {"$ref": "#/$defs/ClaimId"}
    for name in ("consistent", "inconsistent"):
        assert schema["$defs"]["Alternative"]["properties"][name]["items"] == items
        assert schema["$defs"]["HypothesisEvidence"]["properties"][name]["items"] == items
    assert not _ref_siblings(strict_json_schema(schema))


def _body(**changes) -> ReportBody:
    data = {
        "title": "t",
        "handling_marking": "UNCLASSIFIED",
        "key_judgments": [{"text": "k1", "confidence": "moderate", "claim_ids": ["c1"]}],
        "scope_note": "s",
        "sources": [{"source_id": "src1", "descriptor": "open-source report", "access": "unknown"}],
        "source_summary": {"strengths_and_weaknesses": "s", "corroboration": "c"},
        "analysis": [
            {"heading": "h", "paragraphs": [{"text": "p", "claim_ids": ["c1", "c2", "c3"]}]}
        ],
        "alternatives": [
            {
                "hypothesis": "Flat.",
                "assessment": "Unlikely.",
                "claim_ids": ["c2"],
                "consistent": ["c3"],
                "inconsistent": ["c2"],
            },
            {
                "hypothesis": "Falling.",
                "assessment": "Remote.",
                "claim_ids": [],
                "no_discriminating_evidence": True,
            },
        ],
        "gaps_and_indicators": [],
        "claims": [
            {"id": "c1", "text": "j", "kind": "judgment", "evidence": ["src1/u1"]},
            {"id": "c2", "text": "f", "kind": "fact", "evidence": ["src1/u1"]},
            {"id": "c3", "text": "g", "kind": "fact", "evidence": ["src1/u2"]},
        ],
        "main_judgment_evidence": {"consistent": ["c1", "c2"], "inconsistent": ["c3"]},
    }
    return ReportBody.model_validate(data | changes)


def test_ids_that_name_no_claim_are_repairs(house_pack_resolved):
    """Criterion 2, validator second: every id that names no claim, in every list, and every
    entry that cannot mean anything, each its own line of one repair message."""
    pack = house_pack_resolved
    assert reply_errors(pack, _body()) == []
    bad = _body(
        alternatives=[
            {
                "hypothesis": "Flat.",
                "assessment": "Unlikely.",
                "consistent": ["c9", "c2"],
                "inconsistent": ["c2", "c8"],
            },
            {
                "hypothesis": "Falling.",
                "assessment": "Remote.",
                "inconsistent": ["c3"],
                "no_discriminating_evidence": True,
            },
        ],
        main_judgment_evidence={"consistent": ["c7"], "inconsistent": ["c1", "c1"]},
    )
    assert reply_errors(pack, bad) == [
        "main_judgment_evidence.consistent: unknown claim id 'c7'; name only ids in claims",
        "alternatives[0].consistent: unknown claim id 'c9'; name only ids in claims",
        "alternatives[0].inconsistent: unknown claim id 'c8'; name only ids in claims",
        "alternatives[0]: claim 'c2' is both consistent and inconsistent; put it in one list",
        "alternatives[1]: no_discriminating_evidence is true but inconsistent names claims; "
        "set it true only when no claim is inconsistent with the hypothesis",
    ]
    missing = _body(main_judgment_evidence=None)
    assert reply_errors(pack, missing) == [
        "main_judgment_evidence: missing; say which claims are consistent and which "
        "inconsistent with the main judgment, the first key judgment"
    ]
    assert reply_errors(PACK, bad) == []  # nothing without the section


async def test_one_repair_message_carries_every_error(make_ctx, house_pack_resolved, fake_backend):
    """Criterion 2 end to end: a writer reply with unknown ids in the matrix and a likelihood
    term off the lexicon gets one repair turn naming all of them, and the next reply is kept."""
    ctx = make_ctx()
    ctx.pack = house_pack_resolved
    payload = {
        "task": "writer",
        "value_statement": ctx.value_statement,
        "template": ctx.pack.template.model_dump(),
        "lexicon": ctx.pack.lexicon.model_dump(),
        "units": ctx.unit_payload(ctx.index.refs()),
        "sources": ctx.source_payload(),
        "findings": [],
    }
    good = json.loads(json.dumps(synthetic_response(payload)))
    assert good["main_judgment_evidence"] and good["alternatives"][0]["inconsistent"]
    bad = json.loads(json.dumps(good))
    bad["alternatives"][0]["inconsistent"] = ["c42"]
    bad["main_judgment_evidence"]["consistent"] = ["c43"]
    bad["claims"][-1]["likelihood_term"] = "sort of likely"
    fake_backend.script("writer", json.dumps(bad), json.dumps(good))
    body = await run_writer(ctx, iteration=0, prior=None, findings=[])
    assert len(fake_backend.requests) == 2
    repair = fake_backend.requests[1].messages[3].content
    assert "alternatives[0].inconsistent: unknown claim id 'c42'" in repair
    assert "main_judgment_evidence.consistent: unknown claim id 'c43'" in repair
    assert "likelihood term 'sort of likely' is not in the lexicon" in repair
    assert body.alternatives[0].inconsistent == good["alternatives"][0]["inconsistent"]
    assert "main_judgment_evidence" in fake_backend.requests[0].json_schema["properties"]
    assert "no_discriminating_evidence" in fake_backend.requests[0].messages[0].content


async def test_the_writer_validator_carries_the_repairs(make_ctx, house_pack_resolved):
    ctx = make_ctx()
    ctx.pack = house_pack_resolved
    bad = _body(main_judgment_evidence={"consistent": ["c9"], "inconsistent": []})
    assert any("unknown claim id 'c9'" in e for e in report_validator(ctx)(bad))
    assert "main_judgment_evidence" in report_schema(ctx)["properties"]


def test_stray_entries_are_dropped_without_the_section(make_ctx, house_pack_resolved):
    ctx = make_ctx()
    body = _body()
    shaped = shape_reply(ctx, body)
    assert shaped.main_judgment_evidence is None
    assert [a.model_dump(exclude_defaults=True) for a in shaped.alternatives] == [
        {"hypothesis": "Flat.", "assessment": "Unlikely.", "claim_ids": ["c2"]},
        {"hypothesis": "Falling.", "assessment": "Remote."},
    ]
    plain = shaped.model_copy()
    assert shape_reply(ctx, plain) is plain  # nothing to drop: the same body back
    ctx.pack = house_pack_resolved
    assert shape_reply(ctx, body) is body


def test_the_conveyor_keeps_the_matrix(make_ctx, house_pack_resolved):
    ctx = make_ctx()
    ctx.pack = house_pack_resolved
    draft = _body()
    check = conveyor_validator(ctx, draft)
    reworded = draft.model_copy(
        update={
            "alternatives": [
                a.model_copy(update={"assessment": "Reworded."}) for a in draft.alternatives
            ]
        }
    )
    assert check(reworded) == []
    moved = draft.model_copy(
        update={
            "alternatives": [
                draft.alternatives[0].model_copy(update={"inconsistent": []}),
                draft.alternatives[1],
            ],
            "main_judgment_evidence": HypothesisEvidence(consistent=["c1"], inconsistent=[]),
        }
    )
    errors = check(moved)
    assert any(e.startswith("the hypotheses matrix changed") for e in errors)
    swapped = draft.model_copy(update={"alternatives": list(reversed(draft.alternatives))})
    assert any(e.startswith("the hypotheses matrix changed") for e in check(swapped))
    # without the section the conveyor is not held to entries it was never asked for
    ctx.pack = PACK
    assert conveyor_validator(ctx, draft)(moved) == []


async def test_the_conveyor_schema_draws_the_ids_from_the_draft(run, house, fake_backend):
    rec = await run(cfg=house)
    assert rec.state is RunState.COMPLETED
    conveyor = next(r for r in fake_backend.requests if "conveyance" in r.messages[0].content)
    ids = [c.id for c in rec.report.claims]
    assert conveyor.json_schema["$defs"]["ClaimId"]["enum"] == ids
    assert "no_discriminating_evidence" in conveyor.messages[0].content
    writer = next(r for r in fake_backend.requests if "You are the writer" in r.messages[0].content)
    assert "ClaimId" not in writer.json_schema["$defs"]


# --- criterion 3: the engine's check under icd203.tc.4 -----------------------------------------


def test_an_alternative_without_an_inconsistent_claim_is_a_problem(house_pack_resolved):
    pack = house_pack_resolved
    assert hypothesis_problems(pack, _body()).problems == []
    untested = _body(
        alternatives=[
            {"hypothesis": "Flat.", "assessment": "Unlikely.", "claim_ids": ["c2"]},
            {"hypothesis": "Falling.", "assessment": "Remote.", "consistent": ["c3"]},
            {"hypothesis": "Up.", "assessment": "Even.", "no_discriminating_evidence": True},
        ]
    )
    found = hypothesis_problems(pack, untested)
    assert found.problems == [
        "alternative 1 (Flat.) has no inconsistent claim and is not flagged as having no "
        "discriminating evidence",
        "alternative 2 (Falling.) has no inconsistent claim and is not flagged as having no "
        "discriminating evidence",
    ]
    assert found.claim_ids == ["c2", "c3"]
    assert hypothesis_problems(PACK, untested).problems == []


def _finding(rule_id: str, verdict: Verdict = Verdict.PASS, evidence: str = "") -> Finding:
    return Finding(
        rule_id=rule_id,
        verdict=verdict,
        evidence=evidence,
        severity="major",
        route_to="writer",
        iteration=0,
    )


def test_the_engine_fails_tc4_whatever_the_auditor_said(house_pack_resolved):
    pack = house_pack_resolved
    draft = _body(alternatives=[{"hypothesis": "Flat.", "assessment": "Unlikely."}])
    [tc4] = apply_engine_checks(draft, [_finding("icd203.tc.4")], pack)
    assert tc4.verdict is Verdict.FAIL and tc4.claim_ids == []
    assert tc4.evidence == (
        f"{ENGINE_CHECK}alternative 1 (Flat.) has no inconsistent claim and is not flagged as "
        "having no discriminating evidence"
    )
    assert tc4.recommendation == HYPOTHESES_FIX
    [failed] = apply_engine_checks(
        draft, [_finding("icd203.tc.4", Verdict.FAIL, "No alternative is argued.")], pack
    )
    assert failed.evidence.startswith("No alternative is argued.; " + ENGINE_CHECK)
    # the engine alone (R-M11-6) fails it too; with the base pack it asserts nothing new
    assert [f.rule_id for f in engine_only_findings(draft, pack, 0)] == ["icd203.tc.4"]
    assert engine_only_findings(draft, PACK, 0) == []


def test_tc4_carries_the_indicator_and_the_matrix_problems_together(tmp_path):
    """With both `indicators` and `hypotheses_matrix`, one icd203.tc.4 finding names both
    problems and both fixes."""
    root = house_pack(tmp_path / "both", ("indicators", SECTION))
    pack = load_pack("house", packs_dir=root)
    draft = _body(alternatives=[{"hypothesis": "Flat.", "assessment": "Unlikely."}])
    [tc4] = apply_engine_checks(draft, [_finding("icd203.tc.4")], pack)
    assert tc4.evidence == (
        f"{ENGINE_CHECK}key judgment 1 (moderate confidence) has no indicator that would move "
        "it; alternative 1 (Flat.) has no inconsistent claim and is not flagged as having no "
        "discriminating evidence"
    )
    assert tc4.claim_ids == ["c1"]
    assert tc4.recommendation.endswith(HYPOTHESES_FIX)
    assert tc4.recommendation.startswith("Add at least one indicator")


async def test_a_run_with_an_untested_alternative_fails_tc4_then_fixes_it(run, house):
    """Criterion 3: the synthetic writer names no inconsistent claim for its alternative while a
    source says NODISCRIMINATING; the engine fails icd203.tc.4 though the auditor passes it, and
    one revision clears it."""
    source = text_source("src1", *PORT, "NODISCRIMINATING appears in the Varna coverage.")
    rec = await run(source, cfg=house)
    assert rec.state is RunState.COMPLETED and rec.iterations == 1
    first = [f for f in rec.findings if f.iteration == 0 and f.verdict is Verdict.FAIL]
    assert [f.rule_id for f in first] == ["icd203.tc.4"]
    assert first[0].evidence == (
        f"{ENGINE_CHECK}alternative 1 (The opposite holds.) has no inconsistent claim and is not "
        "flagged as having no discriminating evidence"
    )
    assert not [f for f in rec.findings if f.iteration == 1 and f.verdict is Verdict.FAIL]
    assert rec.report is not None and rec.status.value == "clean"
    assert rec.report.alternatives[0].inconsistent


async def test_a_clean_run_with_the_section_delivers_the_matrix(run, house):
    rec = await run(cfg=house)
    assert rec.state is RunState.COMPLETED and rec.iterations == 0
    report = rec.report
    assert report is not None and rec.status.value == "clean"
    ids = {c.id for c in report.claims}
    main = report.main_judgment_evidence
    assert main is not None and main.consistent and set(main.consistent) <= ids
    alt = report.alternatives[0]
    assert alt.inconsistent and set(alt.inconsistent) <= ids
    dumped = report.model_dump(mode="json")
    assert dumped["main_judgment_evidence"]["consistent"] == main.consistent


async def test_a_check_is_not_held_to_the_section(house, fake_backend):
    """As R-CRL147-3: a check maps a report someone else wrote; the structurer is not asked for
    the matrix and the engine does not fail tc.4 for it."""
    report = source_from_paragraphs(
        REPORT_ID,
        [
            "Varna port capacity expansion is likely to matter to shippers.",
            "The port of Varna expanded its container capacity in 2025.",
        ],
        name="report.txt",
    )
    rec = await run_check(
        house,
        [text_source("src1", *PORT)],
        report,
        RunOptions(value_statement="Varna port capacity expansion matters to shippers"),
        backends={"fake": fake_backend},
        prompts=PromptLibrary(),
        log=CallLog(),
    )
    assert rec.state is RunState.COMPLETED
    structurer = next(r for r in fake_backend.requests if "structur" in r.messages[0].content)
    assert "main_judgment_evidence" not in structurer.json_schema["properties"]
    assert not [
        f
        for f in rec.findings
        if f.rule_id == "icd203.tc.4" and f.evidence.startswith(ENGINE_CHECK)
    ]
    assert rec.report is not None and rec.report.main_judgment_evidence is None
    assert rec.pack_snapshot["template"]["section_order"].count(SECTION) == 1


async def test_an_edited_report_keeps_the_matrix_of_its_carried_claims(house, fake_backend):
    """CRL-168 with the section: the derived report keeps the delivered matrix for the claims it
    carries over and drops the ids of a claim the analyst deleted."""
    scenario = Scenario.model_validate(
        {
            "name": "edited-with-matrix",
            "kind": "check",
            "derived_from": {"statement": "Varna port capacity expansion matters to shippers"},
            "edits": [{"old": "rose 40 percent.", "new": "rose 40 percent. Burgas lost traffic."}],
            "sources": [{"id": "src1", "name": "port.txt", "paragraphs": PORT}],
            "expect": {"state": "completed"},
        }
    )
    rec = await run_scenario(
        scenario, house, backends={"fake": fake_backend}, prompts=PromptLibrary(), log=CallLog()
    )
    assert rec.state is RunState.COMPLETED and rec.report is not None
    kept = rec.report
    assert kept.main_judgment_evidence is not None and kept.alternatives[0].inconsistent
    ids = {c.id for c in kept.claims}
    assert set(kept.main_judgment_evidence.consistent) <= ids
    data = scenario.model_dump(mode="json")
    data["name"] = "edited-without-a-claim"
    data["edits"].append({"old": "Source states: The port of Varna expanded", "new": ""})
    gone = Scenario.model_validate(data)
    rec = await run_scenario(
        gone, house, backends={"fake": fake_backend}, prompts=PromptLibrary(), log=CallLog()
    )
    assert rec.state is RunState.COMPLETED and rec.report is not None
    assert rec.report.metadata.edits is not None
    removed = {r.claim_id for r in rec.report.metadata.edits.removed_claims}
    assert removed
    main = rec.report.main_judgment_evidence
    assert main is not None and not removed & set(main.consistent + main.inconsistent)
    for alt in rec.report.alternatives:
        assert not removed & set(alt.consistent + alt.inconsistent)
