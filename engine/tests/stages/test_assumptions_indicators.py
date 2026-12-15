"""CRL-147: key assumptions with what changes if they are wrong, and indicators tied to the
judgment they would move, as optional template sections. A pack without them sends the schema
and prompt and renders the report it did before; a pack with them asks for them, repairs entries
that name nothing, fails icd203.tc.3 and tc.4 on what is missing, and renders both sections with
claim links."""

import hashlib
import io
import itertools
import json
from pathlib import Path

import pytest
import yaml
from docx import Document

from corelata.assumptions import (
    ASSUMPTIONS_FIX,
    INDICATORS_FIX,
    assumption_problems,
    indicator_problems,
    reply_errors,
)
from corelata.ingest.units import source_from_paragraphs
from corelata.llm.agent import CallLog
from corelata.llm.schema import strict_json_schema
from corelata.llm.types import ContextOverflowError
from corelata.pipeline import RunOptions, run_check
from corelata.prompts.library import PromptLibrary
from corelata.render.docx import render_docx
from corelata.render.html import render_html
from corelata.render.markdown import render_markdown
from corelata.render.outline import Bullets, build_outline
from corelata.scenarios import Scenario, run_scenario
from corelata.schema import (
    Alternative,
    Claim,
    ClaimKind,
    Confidence,
    Finding,
    Indicator,
    IndicatorMoves,
    KeyAssumption,
    KeyJudgment,
    ReportBody,
    RunState,
    Verdict,
)
from corelata.stages.audit import ENGINE_CHECK, apply_engine_checks, engine_only_findings
from corelata.stages.convey import conveyor_validator
from corelata.stages.report_schema import report_output_type
from corelata.stages.structure import REPORT_ID
from corelata.stages.write import report_validator, shape_reply
from corelata.standards.loader import find_pack_dir, load_pack
from corelata.testing.sources import text_source
from corelata.testing.synthetic import ASSUMPTION_CLAIM
from tests.render.fixtures import NUMBERED, PACK, SOURCES, make_report
from tests.stages.conftest import PORT
from tests.standards.test_loader import write_pack

REFS = ["src1/u1", "src1/u2", "src2/u1"]
SOURCE_IDS = ["src1", "src2"]
ACCESS = ["direct", "indirect", "unknown"]
GOLDEN = Path(__file__).parent / "golden" / "report-body-before-crl147.json"
BOTH = ("assumptions", "indicators")


def house_pack(root: Path, sections: tuple[str, ...] = BOTH) -> Path:
    """`house`: the base pack with a template that lists `sections` before the gaps."""
    base = find_pack_dir("icd203-base", None) / "template.yaml"
    template = yaml.safe_load(base.read_text(encoding="utf-8"))
    order = template["section_order"]
    at = order.index("gaps_and_indicators")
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


# --- criterion 1: without the sections, the same schema, prompt and renders -----------------


def test_without_the_sections_the_per_call_schema_is_byte_identical():
    """The golden holds the sha256 of every combination of the earlier switches' schema, made
    on main before CRL-147 (f2628ba); a template without the sections sends each, byte for
    byte."""
    want = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert len(want) == 32
    for quotes, access, summary, prior, marking in itertools.product([False, True], repeat=5):
        key = (
            f"quotes={int(quotes)},access={int(access)},summary={int(summary)},"
            f"prior={int(prior)},marking={int(marking)}"
        )
        for off in ({}, {"assumptions": False, "indicators": False}):
            schema = report_output_type(
                REFS,
                SOURCE_IDS,
                quotes=quotes,
                access_terms=ACCESS if access else (),
                summary=summary,
                prior_run_ids=("r1",) if prior else (),
                marking=marking,
                **off,
            ).model_json_schema()
            assert _sha(schema) == want[key], key


def test_the_base_pack_does_not_have_the_sections():
    """The owner's ruling (option A): off in every existing pack; the base pack's template is
    unchanged."""
    pack = load_pack("icd203-base")
    assert not pack.assumptions and not pack.indicators
    assert pack.for_check() is pack


# sha256 of the DOCX renders of the shared fixture report, made on main before CRL-147.
# CRL-172 changed only docProps/core.xml (the profile's author, subject and language: the
# python-docx author cleared, language "en"); every other part of the package is unchanged.
DOCX_BEFORE = {
    ("plain", False): "06c7f11f4905fbbcb683aa90962b309f45ad54403fbb41118a739518577036bb",
    ("plain", True): "065a65991615d51876b9cee62f9e463c244bd12b8a9fc53e3475b8288aabaf9e",
    ("numbered", False): "cd87673777b6a5a9bdf2c8c3563c10c660697617496b6e632623810976788584",
    ("numbered", True): "6280c904758a411bd26ca39c6de27750b3efd1546966332fe69112e2db2ea1ca",
}


@pytest.mark.parametrize(("style", "ids"), list(DOCX_BEFORE))
def test_without_the_sections_the_docx_is_byte_identical(style, ids):
    """Markdown and HTML are pinned by the render goldens (`tests/render/golden`)."""
    pack = PACK if style == "plain" else NUMBERED
    data = render_docx(make_report(), pack, SOURCES, with_claim_ids=ids)
    assert hashlib.sha256(data).hexdigest() == DOCX_BEFORE[(style, ids)]


def test_a_template_without_the_sections_renders_no_entries_it_holds():
    """Entries on a report whose pack has no section for them are not shown."""
    report = _with_entries(make_report())
    plain = report.model_copy(update={"assumptions": [], "indicators": []})
    assert render_markdown(report, PACK, SOURCES) == render_markdown(plain, PACK, SOURCES)
    assert render_html(report, PACK, SOURCES) == render_html(plain, PACK, SOURCES)


async def test_a_base_pack_run_asks_for_neither_and_fails_neither(run, fake_backend):
    """The markers that make the synthetic writer leave entries out change nothing for a pack
    without the sections: no schema field, no prompt line, no entries, no engine finding."""
    source = text_source("src1", *PORT, "NOIFWRONG NOINDICATOR appear in the Varna coverage.")
    rec = await run(source)
    assert rec.state is RunState.COMPLETED and rec.prompt_versions["writer"] == 10
    writer = [r for r in fake_backend.requests if "You are the writer" in r.messages[0].content]
    assert writer
    for request in writer:
        assert "assumptions" not in request.json_schema["properties"]
        assert "indicators" not in request.json_schema["properties"]
        assert "if_wrong" not in request.messages[0].content
    assert rec.report is not None and not rec.report.assumptions and not rec.report.indicators
    dumped = rec.report.model_dump()
    assert "assumptions" not in dumped and "indicators" not in dumped
    assert not [f for f in rec.findings if f.evidence.startswith(ENGINE_CHECK)]


# --- the sections on: schema, prompt, validator, shaping --------------------------------------


def _ref_siblings(node: object) -> list[dict]:
    """Every `$ref` in a schema that has another keyword beside it."""
    if isinstance(node, list):
        return [found for item in node for found in _ref_siblings(item)]
    if not isinstance(node, dict):
        return []
    here = [node] if "$ref" in node and len(node) > 1 else []
    return here + [found for value in node.values() for found in _ref_siblings(value)]


def test_the_sections_add_their_fields_inside_the_strict_subset():
    model = report_output_type(REFS, SOURCE_IDS, assumptions=True, indicators=True)
    schema = model.model_json_schema()
    assert list(schema["properties"])[-2:] == ["assumptions", "indicators"]
    assert schema["properties"]["assumptions"]["items"] == {"$ref": "#/$defs/KeyAssumption"}
    # OpenAI's strict subset refuses keywords next to a `$ref`
    assert schema["$defs"]["Indicator"]["properties"]["moves"] == {"$ref": "#/$defs/IndicatorMoves"}
    strict = strict_json_schema(schema)
    assert not _ref_siblings(strict)
    assert strict["required"][-2:] == ["assumptions", "indicators"]
    for name in ("KeyAssumption", "Indicator"):
        item = strict["$defs"][name]
        assert item["required"] == list(item["properties"])
        assert item["additionalProperties"] is False
    assert "default" not in json.dumps(strict)
    only = report_output_type(REFS, SOURCE_IDS, indicators=True).model_json_schema()
    assert "assumptions" not in only["properties"] and "KeyAssumption" not in only["$defs"]


def test_the_pack_reads_the_sections_from_its_template(house_pack_resolved, tmp_path):
    pack = house_pack_resolved
    assert pack.assumptions and pack.indicators
    checked = pack.for_check()
    assert not checked.assumptions and not checked.indicators
    assert pack.assumptions  # the pack itself is unchanged
    house_pack(tmp_path / "one", ("indicators",))
    one = load_pack("house", packs_dir=tmp_path / "one")
    assert one.indicators and not one.assumptions


def _body(**changes) -> ReportBody:
    data = {
        "title": "t",
        "handling_marking": "UNCLASSIFIED",
        "key_judgments": [
            {"text": "k1", "confidence": "moderate", "claim_ids": ["c1"]},
            {"text": "k2", "confidence": "high", "claim_ids": ["c2"]},
        ],
        "scope_note": "s",
        "sources": [{"source_id": "src1", "descriptor": "open-source report", "access": "unknown"}],
        "source_summary": {"strengths_and_weaknesses": "s", "corroboration": "c"},
        "analysis": [
            {"heading": "h", "paragraphs": [{"text": "p", "claim_ids": ["c1", "c2", "c3"]}]}
        ],
        "alternatives": [{"hypothesis": "Flat.", "assessment": "Unlikely.", "claim_ids": ["c2"]}],
        "gaps_and_indicators": [],
        "claims": [
            {"id": "c1", "text": "j", "kind": "judgment", "evidence": ["src1/u1"]},
            {"id": "c2", "text": "f", "kind": "fact", "evidence": ["src1/u1"]},
            {"id": "c3", "text": "a", "kind": "assumption", "evidence": ["src1/u1"]},
        ],
        "assumptions": [{"claim_id": "c3", "if_wrong": "w", "affects_key_judgments": [1]}],
        "indicators": [{"text": "i", "moves": "judgment", "ref": 1}],
    }
    return ReportBody.model_validate(data | changes)


def test_entries_that_name_nothing_are_repairs(house_pack_resolved):
    pack = house_pack_resolved
    assert reply_errors(pack, _body()) == []
    bad = _body(
        assumptions=[
            {"claim_id": "c9", "if_wrong": "w"},
            {"claim_id": "c2", "if_wrong": "w"},
            {"claim_id": "c3", "if_wrong": "w", "affects_key_judgments": [0, 3]},
            {"claim_id": "c3", "if_wrong": "w"},
        ],
        indicators=[
            {"text": "i", "moves": "judgment", "ref": 3},
            {"text": "i", "moves": "alternative", "ref": 2},
            {"text": "i", "moves": "alternative", "ref": 1},
        ],
    )
    assert reply_errors(pack, bad) == [
        "assumptions: unknown claim id 'c9'; give an entry for each claim of kind \"assumption\"",
        "assumptions: claim 'c2' is a fact, not an assumption; give entries only for claims of "
        'kind "assumption"',
        "assumptions: claim 'c3' names key judgment 0; the report has 2 (number them from 1)",
        "assumptions: claim 'c3' names key judgment 3; the report has 2 (number them from 1)",
        "assumptions: claim 'c3' has two entries; give it one",
        "indicators[0]: there is no key judgment 3; the report has 2 (number them from 1)",
        "indicators[1]: there is no alternative 2; the report has 1 (number them from 1)",
    ]
    none = bad.model_copy(update={"alternatives": []})
    assert "indicators[2]: there is no alternative 1; the report has none" in " ".join(
        reply_errors(pack, none)
    )
    assert reply_errors(PACK, bad) == []  # nothing without the sections


async def test_the_writer_validator_carries_the_repairs(make_ctx, house_pack_resolved):
    ctx = make_ctx()
    ctx.pack = house_pack_resolved
    bad = _body(assumptions=[{"claim_id": "c2", "if_wrong": "w"}])
    assert any("is a fact, not an assumption" in e for e in report_validator(ctx)(bad))


def test_stray_entries_are_dropped_without_the_sections(make_ctx, house_pack_resolved):
    ctx = make_ctx()
    body = _body()
    shaped = shape_reply(ctx, body)
    assert shaped.assumptions == [] and shaped.indicators == []
    ctx.pack = house_pack_resolved
    assert shape_reply(ctx, body).assumptions == body.assumptions


def test_the_conveyor_keeps_what_the_entries_name(make_ctx, house_pack_resolved):
    ctx = make_ctx()
    ctx.pack = house_pack_resolved
    draft = _body()
    check = conveyor_validator(ctx, draft)
    reworded = draft.model_copy(
        update={
            "assumptions": [draft.assumptions[0].model_copy(update={"if_wrong": "reworded"})],
            "indicators": [draft.indicators[0].model_copy(update={"text": "reworded"})],
        }
    )
    assert check(reworded) == []
    changed = draft.model_copy(
        update={
            "assumptions": [draft.assumptions[0].model_copy(update={"affects_key_judgments": [2]})],
            "indicators": [
                draft.indicators[0].model_copy(
                    update={"ref": 1, "moves": IndicatorMoves.ALTERNATIVE}
                )
            ],
            "key_judgments": list(reversed(draft.key_judgments)),
        }
    )
    errors = check(changed)
    assert any(e.startswith("assumptions changed") for e in errors)
    assert any(e.startswith("indicators changed") for e in errors)
    assert any(e.startswith("key judgments or alternatives changed order") for e in errors)
    # without entries that name them, the key judgments may move
    bare = draft.model_copy(update={"assumptions": [], "indicators": []})
    moved = bare.model_copy(update={"key_judgments": list(reversed(bare.key_judgments))})
    assert conveyor_validator(ctx, bare)(moved) == []


# --- criteria 2 and 3: the engine's checks ----------------------------------------------------


def test_an_assumption_without_what_changes_if_wrong_is_a_problem(house_pack_resolved):
    pack = house_pack_resolved
    assert assumption_problems(pack, _body()).problems == []
    blank = _body(
        assumptions=[
            {"claim_id": "c3", "if_wrong": "  "},
            {"claim_id": "c3", "if_wrong": ""},
        ]
    )
    found = assumption_problems(pack, blank)
    assert found.problems == ["assumption c3 does not say what changes if it is wrong"]
    assert found.claim_ids == ["c3"]
    missing = assumption_problems(pack, _body(assumptions=[]))
    assert missing.problems == ["assumption c3 has no entry in assumptions"]
    assert assumption_problems(PACK, _body(assumptions=[])).problems == []


def test_a_judgment_below_high_confidence_without_an_indicator_is_a_problem(house_pack_resolved):
    pack = house_pack_resolved
    assert indicator_problems(pack, _body()).problems == []
    # an indicator on the alternative does not move the moderate key judgment
    found = indicator_problems(
        pack, _body(indicators=[{"text": "i", "moves": "alternative", "ref": 1}])
    )
    assert found.problems == [
        "key judgment 1 (moderate confidence) has no indicator that would move it"
    ]
    assert found.claim_ids == ["c1"]
    low = _body(
        indicators=[],
        key_judgments=[
            {"text": "k1", "confidence": "low", "claim_ids": ["c1", "c2"]},
            {"text": "k2", "confidence": "moderate", "claim_ids": ["c1"]},
        ],
    )
    found = indicator_problems(pack, low)
    assert len(found.problems) == 2 and found.claim_ids == ["c1", "c2"]
    assert indicator_problems(PACK, low).problems == []


def _finding(rule_id: str, verdict: Verdict = Verdict.PASS, evidence: str = "") -> Finding:
    return Finding(
        rule_id=rule_id,
        verdict=verdict,
        evidence=evidence,
        severity="major",
        route_to="writer",
        iteration=0,
    )


def test_the_engine_fails_tc3_and_tc4_whatever_the_auditor_said(house_pack_resolved):
    pack = house_pack_resolved
    draft = _body(assumptions=[], indicators=[])
    out = apply_engine_checks(
        draft,
        [
            _finding("icd203.tc.3"),
            _finding("icd203.tc.4", Verdict.FAIL, "No alternative is argued."),
        ],
        pack,
    )
    tc3, tc4 = out
    assert tc3.verdict is Verdict.FAIL and tc3.claim_ids == ["c3"]
    assert tc3.evidence == f"{ENGINE_CHECK}assumption c3 has no entry in assumptions"
    assert tc3.recommendation == ASSUMPTIONS_FIX
    assert tc4.verdict is Verdict.FAIL and tc4.claim_ids == ["c1"]
    assert tc4.evidence == (
        f"No alternative is argued.; {ENGINE_CHECK}key judgment 1 (moderate confidence) has no "
        "indicator that would move it"
    )
    assert INDICATORS_FIX.startswith("Add at least one indicator")
    # the engine alone (R-M11-6) fails them too; with the base pack it asserts nothing new
    engine = engine_only_findings(draft, pack, 0)
    assert {f.rule_id for f in engine} == {"icd203.tc.3", "icd203.tc.4"}
    assert engine_only_findings(draft, PACK, 0) == []


def test_a_second_engine_check_names_no_problem_again(house_pack_resolved):
    """CRL-231: a check of an edited report runs the engine's checks on the analyst's sentences
    in the audit and again on the whole report. When the auditor failed icd203.tc.2, tc.3 and
    tc.4 too, the second pass adds nothing the first already named."""
    mixed = "We assess with high confidence that it is likely that traffic rises."
    claims = [
        {"id": "c1", "text": mixed, "kind": "judgment", "evidence": ["src1/u1"]},
        {"id": "c2", "text": "f", "kind": "fact", "evidence": ["src1/u1"]},
        {"id": "c3", "text": "a", "kind": "assumption", "evidence": ["src1/u1"]},
    ]
    draft = _body(claims=claims, assumptions=[], indicators=[])
    rules = ("icd203.tc.2", "icd203.tc.3", "icd203.tc.4")
    auditor = [_finding(rid, Verdict.FAIL, f"auditor on {rid}") for rid in rules]
    once = apply_engine_checks(draft, auditor, house_pack_resolved)
    assert [f.evidence for f in once] == [
        f"auditor on icd203.tc.2; {ENGINE_CHECK}c1 puts a confidence level and a likelihood in "
        "one sentence ('high confidence', 'likely')",
        f"auditor on icd203.tc.3; {ENGINE_CHECK}assumption c3 has no entry in assumptions",
        f"auditor on icd203.tc.4; {ENGINE_CHECK}key judgment 1 (moderate confidence) has no "
        "indicator that would move it",
    ]
    assert apply_engine_checks(draft, once, house_pack_resolved) == once
    # a problem the first pass did not see is still added
    worse = _body(
        claims=claims,
        assumptions=[],
        indicators=[],
        key_judgments=[
            {"text": "k1", "confidence": "moderate", "claim_ids": ["c1"]},
            {"text": "k2", "confidence": "low", "claim_ids": ["c2"]},
        ],
    )
    tc4 = apply_engine_checks(worse, once, house_pack_resolved)[2]
    assert tc4.evidence == (
        f"{once[2].evidence}; {ENGINE_CHECK}key judgment 2 (low confidence) has no indicator "
        "that would move it"
    )
    assert tc4.claim_ids == ["c1", "c2"]


async def test_a_run_with_an_assumption_and_no_if_wrong_fails_tc3_then_fixes_it(run, house):
    """Criterion 2: the synthetic writer leaves `if_wrong` empty while a source says NOIFWRONG;
    the engine fails icd203.tc.3 though the auditor passes it, and one revision clears it."""
    source = text_source("src1", *PORT, "NOIFWRONG appears in the Varna coverage.")
    rec = await run(source, cfg=house)
    assert rec.state is RunState.COMPLETED and rec.iterations == 1
    first = [f for f in rec.findings if f.iteration == 0 and f.verdict is Verdict.FAIL]
    assert [f.rule_id for f in first] == ["icd203.tc.3"]
    assert first[0].evidence == (
        f"{ENGINE_CHECK}assumption c97 does not say what changes if it is wrong"
    )
    assert first[0].claim_ids == ["c97"]
    assert not [f for f in rec.findings if f.iteration == 1 and f.verdict is Verdict.FAIL]
    report = rec.report
    assert report is not None and report.assumptions[0].if_wrong
    assert next(c for c in report.claims if c.id == "c97").text == ASSUMPTION_CLAIM


async def test_a_run_with_a_moderate_judgment_and_no_indicator_fails_tc4(run, house, fake_backend):
    """Criterion 3: the synthetic writer gives its moderate key judgment no indicator while a
    source says NOINDICATOR; the engine fails icd203.tc.4, and one revision clears it."""
    source = text_source("src1", *PORT, "NOINDICATOR appears in the Varna coverage.")
    rec = await run(source, cfg=house)
    assert rec.state is RunState.COMPLETED and rec.iterations == 1
    first = [f for f in rec.findings if f.iteration == 0 and f.verdict is Verdict.FAIL]
    assert [f.rule_id for f in first] == ["icd203.tc.4"]
    assert first[0].evidence == (
        f"{ENGINE_CHECK}key judgment 1 (moderate confidence) has no indicator that would move it"
    )
    assert rec.report is not None and rec.status.value == "clean"
    writer = next(r for r in fake_backend.requests if "You are the writer" in r.messages[0].content)
    assert list(writer.json_schema["properties"])[-2:] == ["assumptions", "indicators"]
    assert '"if_wrong"' in writer.messages[0].content


async def test_a_clean_run_with_the_sections_delivers_both(run, house):
    rec = await run(cfg=house)
    assert rec.state is RunState.COMPLETED and rec.iterations == 0
    assert rec.report is not None and rec.status.value == "clean"
    assert [a.claim_id for a in rec.report.assumptions] == ["c97"]
    assert [(i.moves.value, i.ref) for i in rec.report.indicators] == [
        ("judgment", 1),
        ("alternative", 1),
    ]


async def test_a_check_is_not_held_to_the_sections(house, fake_backend):
    """R-CRL147-3: a check maps a report someone else wrote; the structurer is not asked for
    the sections and the engine does not fail tc.3 or tc.4 for them."""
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
    assert "assumptions" not in structurer.json_schema["properties"]
    assert not [
        f
        for f in rec.findings
        if f.rule_id in ("icd203.tc.3", "icd203.tc.4") and f.evidence.startswith(ENGINE_CHECK)
    ]
    assert rec.pack_snapshot["template"]["section_order"].count("assumptions") == 1


async def test_a_check_is_not_held_to_the_sections_after_an_overflow_retry(house, fake_backend):
    """R-CRL147-3 through the spec §7.5 retry: the halved retry re-reads the pack the stages
    use, and a check's pack still has neither section."""
    fake_backend.script("structurer", ContextOverflowError("too big"))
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
    structurers = [r for r in fake_backend.requests if "structur" in r.messages[0].content]
    assert len(structurers) == 2
    assert "assumptions" not in structurers[-1].json_schema["properties"]
    assert not [
        f
        for f in rec.findings
        if f.rule_id in ("icd203.tc.3", "icd203.tc.4") and f.evidence.startswith(ENGINE_CHECK)
    ]


async def test_an_edited_report_keeps_the_assumption_of_a_carried_claim(house, fake_backend):
    """CRL-168 with the sections: the derived report keeps the delivered entries of the claims
    it carries over, and drops one whose claim the analyst deleted."""
    scenario = Scenario.model_validate(
        {
            "name": "edited-with-assumptions",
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
    assert [a.claim_id for a in rec.report.assumptions] == ["c97"]
    assert len(rec.report.indicators) == 2
    data = scenario.model_dump(mode="json")
    data["name"] = "edited-without-assumption"
    data["edits"].append({"old": "reporting is current.1", "new": ""})
    gone = Scenario.model_validate(data)
    rec = await run_scenario(
        gone, house, backends={"fake": fake_backend}, prompts=PromptLibrary(), log=CallLog()
    )
    assert rec.state is RunState.COMPLETED and rec.report is not None
    assert rec.report.assumptions == []
    assert rec.report.metadata.edits is not None
    assert "c97" in [r.claim_id for r in rec.report.metadata.edits.removed_claims]


# --- criterion 4: the renders -----------------------------------------------------------------


def _with_entries(report):
    claims = [
        *report.claims,
        Claim(id="c2", text="Demand holds.", kind=ClaimKind.ASSUMPTION, evidence=["src1/u1"]),
    ]
    return report.model_copy(
        update={
            "claims": claims,
            "key_judgments": [
                *report.key_judgments,
                KeyJudgment(text="Hubs move.", confidence=Confidence.LOW, claim_ids=["c2"]),
            ],
            "alternatives": [
                Alternative(hypothesis="Flat.", assessment="Unlikely.", claim_ids=["c1"])
            ],
            "assumptions": [
                KeyAssumption(
                    claim_id="c2", if_wrong="Growth stalls.", affects_key_judgments=[2, 1]
                ),
                KeyAssumption(claim_id="c2", if_wrong="", affects_key_judgments=[1]),
                KeyAssumption(claim_id="c9", if_wrong="Unknown."),
            ],
            "indicators": [
                Indicator(text="Monthly throughput.", moves="judgment", ref=1),
                Indicator(text="Construction halts.", moves="alternative", ref=1),
                Indicator(text="Out of range.", moves="judgment", ref=9),
                Indicator(text="No such alternative.", moves="alternative", ref=4),
            ],
        }
    )


def _house_pack(tmp_path) -> object:
    return load_pack("house", packs_dir=house_pack(tmp_path / "packs"))


def test_the_outline_shows_both_sections_with_claim_links(tmp_path):
    pack = _house_pack(tmp_path)
    blocks = build_outline(_with_entries(make_report()), pack, SOURCES)
    lists = {b.role: b for b in blocks if isinstance(b, Bullets)}
    a1, a2, a3 = lists["assumptions"].items
    assert (a1.lead, a1.text, a1.claim_ids, a1.refs) == (
        "Demand holds.",
        "If wrong: Growth stalls. Key judgments 1 and 2 rest on it.",
        ("c2",),
        (1,),
    )
    assert a2.text == "If wrong: not stated. Key judgment 1 rests on it."
    assert (a3.lead, a3.text, a3.refs) == ("", "If wrong: Unknown.", ())
    i1, i2, i3, i4 = lists["indicators"].items
    assert (i1.lead, i1.text, i1.claim_ids, i1.refs) == (
        "Key judgment 1.",
        "Monthly throughput.",
        ("c1",),
        (1,),
    )
    assert (i2.lead, i2.claim_ids) == ("Alternative: Flat.", ("c1",))
    assert (i3.lead, i3.claim_ids) == ("Key judgment 9.", ())
    assert (i4.lead, i4.claim_ids) == ("Alternative 4.", ())
    titles = [b.text for b in blocks if b.kind == "heading"]
    at = titles.index("Key assumptions")
    assert titles[at : at + 3] == ["Key assumptions", "Indicators", "Gaps and indicators"]
    empty = build_outline(make_report(), pack, SOURCES)
    assert "Key assumptions" not in [b.text for b in empty if b.kind == "heading"]


def test_markdown_html_and_docx_render_both_sections_with_claim_links(tmp_path):
    """Criterion 4."""
    pack = _house_pack(tmp_path)
    report = _with_entries(make_report())
    md = render_markdown(report, pack, SOURCES, with_claim_ids=True)
    assert "## Key assumptions" in md and "## Indicators" in md
    assert (
        "- **Demand holds.** If wrong: Growth stalls. Key judgments 1 and 2 rest on it.^1^ ^[c2]"
        in md
    )
    assert "- **Key judgment 1.** Monthly throughput.^1^ ^[c1]" in md
    html = render_html(report, pack, SOURCES, with_claim_ids=True)
    assert '<ul class="assumptions">' in html and '<ul class="indicators">' in html
    assert (
        '<li data-claim-ids="c2"><strong>Demand holds.</strong> If wrong: Growth stalls. Key '
        'judgments 1 and 2 rest on it.<sup class="source-refs">1</sup>'
        '<sup class="claim-ids">c2</sup></li>'
    ) in html
    assert (
        '<li data-claim-ids="c1"><strong>Alternative: Flat.</strong> Construction halts.'
    ) in html
    data = render_docx(report, pack, SOURCES, with_claim_ids=True)
    paragraphs = Document(io.BytesIO(data)).paragraphs
    texts = [p.text for p in paragraphs]
    assert "Key assumptions" in texts and "Indicators" in texts
    line = next(p for p in paragraphs if p.text.startswith("Demand holds."))
    assert line.runs[0].bold and line.runs[-1].font.superscript and line.runs[-1].text == " c2"
    assert next(p for p in paragraphs if p.text.startswith("Key judgment 1.")).runs[-1].text == (
        " c1"
    )
