import hashlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from corelata.llm.schema import strict_json_schema
from corelata.schema import ReportBody, ReportBodyWithChanges
from corelata.stages.audit_schema import ENUM_LIMIT
from corelata.stages.report_schema import report_output_type
from corelata.stages.structure import structure_schema
from corelata.stages.write import report_schema
from corelata.standards.loader import load_pack

REFS = ["src1/u1", "src1/u2", "src2/u1"]
SOURCES = ["src1", "src2"]


def _body(evidence: list[str], source_id: str = "src1") -> dict:
    return {
        "title": "t",
        "handling_marking": "UNCLASSIFIED",
        "key_judgments": [{"text": "k", "confidence": "moderate", "claim_ids": ["c1"]}],
        "scope_note": "s",
        "sources": [{"source_id": source_id, "descriptor": "open-source report"}],
        "analysis": [{"heading": "h", "paragraphs": [{"text": "p", "claim_ids": ["c1"]}]}],
        "alternatives": [],
        "gaps_and_indicators": [],
        "claims": [{"id": "c1", "text": "t", "kind": "fact", "evidence": evidence}],
    }


GOLDEN_OFF = Path(__file__).parent / "golden" / "report-body-quotes-off.json"


ACCESS = ["direct", "indirect", "unknown"]


def test_the_schema_is_report_body_with_one_enum_each_for_unit_refs_and_source_ids():
    model = report_output_type(
        REFS,
        SOURCES,
        quotes=True,
        access_terms=ACCESS,
        summary=True,
        assumptions=True,
        indicators=True,
        hypotheses=True,
    )
    assert model.__name__ == "ReportBody"  # the schema name the server sees
    want = ReportBody.model_json_schema()
    del want["properties"]["changes_from_previous"]  # no earlier reports
    del want["$defs"]["JudgmentChange"], want["$defs"]["ChangeKind"]
    del want["$defs"]["Claim"]["properties"]["derived"]  # CRL-232: the writer's call only
    want["$defs"]["Claim"]["properties"]["evidence"]["items"] = {"$ref": "#/$defs/UnitRef"}
    want["$defs"]["UnitRef"] = {"enum": REFS, "title": "UnitRef", "type": "string"}
    want["$defs"]["Quote"]["properties"]["ref"] = {"$ref": "#/$defs/UnitRef"}
    want["$defs"]["SourceEntry"]["properties"]["source_id"] = {"$ref": "#/$defs/SourceId"}
    want["$defs"]["SourceEntry"]["properties"]["access"] = {"$ref": "#/$defs/SourceAccess"}
    want["$defs"]["SourceEntry"]["required"].append("access")
    want["$defs"]["SourceId"] = {"enum": SOURCES, "title": "SourceId", "type": "string"}
    want["$defs"]["SourceAccess"] = {"enum": ACCESS, "title": "SourceAccess", "type": "string"}
    summary = want["$defs"]["SourceSummaryStatement"]["properties"]
    for name in ("key_sources", "conflicting_sources"):
        summary[name]["items"] = {"$ref": "#/$defs/SourceId"}
    want["properties"]["source_summary"] = {"$ref": "#/$defs/SourceSummaryStatement"}
    want["required"].append("source_summary")
    # CRL-149: the main judgment's column of the hypotheses matrix is asked for, not optional
    want["properties"]["main_judgment_evidence"] = {"$ref": "#/$defs/HypothesisEvidence"}
    want["required"].append("main_judgment_evidence")
    got = model.model_json_schema()
    assert got == want  # same fields, descriptions and required lists; three new defs
    fields = [f for f in ReportBody.model_fields if f != "changes_from_previous"]
    assert list(got["properties"]) == fields  # field order kept
    entry = got["$defs"]["SourceEntry"]["properties"]
    assert list(entry) == [
        "source_id",
        "descriptor",
        "reliability_note",
        "date_of_information",
        "origin",
        "access",
    ]
    assert json.dumps(got).count('"src2"') == 1  # the source ids are emitted once
    assert list(got["$defs"]["Claim"]["properties"])[-1] == "quotes"


def test_without_source_details_or_summary_the_schema_is_the_one_sent_before_them():
    """CRL-96: a pack whose lexicon has no `source_access` and whose template has no
    `source_summary` section sends the schema of the release before."""
    quoting = report_output_type(REFS, SOURCES, quotes=True).model_json_schema()
    assert list(quoting["$defs"]["SourceEntry"]["properties"]) == [
        "source_id",
        "descriptor",
        "reliability_note",
    ]
    assert "source_summary" not in quoting["properties"]
    assert "SourceSummaryStatement" not in quoting["$defs"]
    only_summary = report_output_type(REFS, SOURCES, summary=True).model_json_schema()
    assert "access" not in only_summary["$defs"]["SourceEntry"]["properties"]
    assert only_summary["required"][-1] == "source_summary"
    only_details = report_output_type(REFS, SOURCES, access_terms=ACCESS).model_json_schema()
    assert "source_summary" not in only_details["properties"]


def test_source_details_and_summary_are_inside_the_strict_subset():
    model = report_output_type(REFS, SOURCES, access_terms=ACCESS, summary=True)
    strict = strict_json_schema(model.model_json_schema())
    entry = strict["$defs"]["SourceEntry"]
    assert entry["required"] == list(entry["properties"]) and not entry["additionalProperties"]
    summary = strict["$defs"]["SourceSummaryStatement"]
    assert summary["required"] == [
        "strengths_and_weaknesses",
        "key_sources",
        "corroboration",
        "conflicting_sources",
    ]
    assert summary["additionalProperties"] is False
    assert strict["required"][-1] == "source_summary"
    assert "default" not in json.dumps(strict)


def test_access_and_summary_sources_are_enums():
    model = report_output_type(REFS, SOURCES, access_terms=ACCESS, summary=True)
    data = _body(["src1/u1"])
    data["sources"][0]["access"] = "telepathic"
    data["source_summary"] = {
        "strengths_and_weaknesses": "s",
        "key_sources": ["src9"],
        "corroboration": "c",
        "conflicting_sources": ["src1", "src2"],
    }
    with pytest.raises(ValidationError) as e:
        model.model_validate(data)
    locs = {err["loc"] for err in e.value.errors()}
    assert locs == {("sources", 0, "access"), ("source_summary", "key_sources", 0)}
    data["sources"][0]["access"] = "direct"
    data["source_summary"]["key_sources"] = ["src1"]
    body = ReportBody.model_validate(model.model_validate(data).model_dump())
    assert body.source_summary is not None and body.source_summary.conflicting_sources == SOURCES
    assert body.sources[0].access == "direct"


def test_without_quotes_the_schema_is_the_one_sent_before_quotes_existed():
    """CRL-93: `evidence_quotes: off` sends byte for byte the schema of the release before; the
    golden file was generated from that release's `report_output_type(REFS, SOURCES)`."""
    got = report_output_type(REFS, SOURCES).model_json_schema()
    assert json.dumps(got, indent=2) + "\n" == GOLDEN_OFF.read_text()
    assert "quotes" not in json.dumps(got) and "Quote" not in got["$defs"]


def test_the_quote_schema_is_inside_the_strict_subset():
    strict = strict_json_schema(report_output_type(REFS, SOURCES, quotes=True).model_json_schema())
    quote = strict["$defs"]["Quote"]
    assert quote["required"] == ["ref", "text"] and quote["additionalProperties"] is False
    claim = strict["$defs"]["Claim"]
    assert claim["required"][-1] == "quotes" and claim["additionalProperties"] is False

    def refs_alone(node: object) -> None:  # OpenAI refuses keywords beside a $ref
        if isinstance(node, dict):
            assert "$ref" not in node or len(node) == 1, node
            for v in node.values():
                refs_alone(v)
        elif isinstance(node, list):
            for v in node:
                refs_alone(v)

    refs_alone(strict)


def test_a_quote_names_a_unit_of_the_run():
    model = report_output_type(REFS, SOURCES, quotes=True)
    data = _body(["src1/u1"])
    data["claims"][0]["quotes"] = [{"ref": "src9/u1", "text": "words"}]
    with pytest.raises(ValidationError) as e:
        model.model_validate(data)
    [err] = e.value.errors()
    assert err["loc"] == ("claims", 0, "quotes", 0, "ref") and err["type"] == "enum"
    data["claims"][0]["quotes"] = [{"ref": "src1/u1", "text": "words"}]
    model.model_validate(data)
    none = report_output_type([], SOURCES, quotes=True).model_json_schema()
    assert none["$defs"]["Claim"]["properties"]["quotes"]["maxItems"] == 0
    many = [f"src1/u{i}" for i in range(1, ENUM_LIMIT + 2)]
    above = report_output_type(many, SOURCES, quotes=True).model_json_schema()
    assert above["$defs"]["Quote"]["properties"]["ref"] == {"title": "Ref", "type": "string"}


def test_evidence_is_plain_strings_above_the_limit_and_empty_without_refs():
    many = [f"src1/u{i}" for i in range(1, ENUM_LIMIT + 2)]
    above = report_output_type(many, SOURCES).model_json_schema()
    assert above["$defs"]["Claim"]["properties"]["evidence"]["items"] == {"type": "string"}
    assert "UnitRef" not in above["$defs"]
    at_limit = report_output_type(many[:ENUM_LIMIT], SOURCES).model_json_schema()
    assert len(at_limit["$defs"]["UnitRef"]["enum"]) == ENUM_LIMIT
    none = report_output_type([], SOURCES)
    claim = none.model_json_schema()["$defs"]["Claim"]["properties"]["evidence"]
    assert claim["maxItems"] == 0
    none.model_validate(_body([]))
    with pytest.raises(ValidationError, match="too_long|at most 0"):
        none.model_validate(_body(["src1/u1"]))


def test_source_ids_are_a_plain_string_above_the_limit():
    many = [f"src{i}" for i in range(1, ENUM_LIMIT + 2)]
    above = report_output_type(REFS, many).model_json_schema()
    source_id = above["$defs"]["SourceEntry"]["properties"]["source_id"]
    assert source_id == {"title": "Source Id", "type": "string"}
    assert "SourceId" not in above["$defs"]
    at_limit = report_output_type(REFS, many[:ENUM_LIMIT]).model_json_schema()
    assert len(at_limit["$defs"]["SourceId"]["enum"]) == ENUM_LIMIT
    report_output_type(REFS, many).model_validate(_body(["src1/u1"], source_id="src9"))


def test_a_source_id_or_an_invented_ref_is_not_a_unit():
    model = report_output_type(REFS, SOURCES)
    for bad in ("src1", "src9/u1"):
        with pytest.raises(ValidationError) as e:
            model.model_validate_json(json.dumps(_body([bad])))
        [err] = e.value.errors()
        assert err["loc"] == ("claims", 0, "evidence", 0) and err["type"] == "enum", bad


def test_an_invented_source_id_is_not_a_source():
    model = report_output_type(REFS, SOURCES)
    for bad in ("src9", "src1/u1"):
        with pytest.raises(ValidationError) as e:
            model.model_validate_json(json.dumps(_body(["src1/u1"], source_id=bad)))
        [err] = e.value.errors()
        assert err["loc"] == ("sources", 0, "source_id") and err["type"] == "enum", bad


def test_the_claim_id_validator_still_runs_on_the_per_call_type():
    data = _body(["src1/u1"])
    data["key_judgments"][0]["claim_ids"] = ["c9"]
    with pytest.raises(ValidationError, match="unknown claim id 'c9'"):
        report_output_type(REFS, SOURCES).model_validate(data)


PRIOR = ["r-new", "r-old"]


def test_with_earlier_reports_the_schema_adds_changes_naming_them():
    """CRL-97: the writer that read earlier accepted reports may only name their run ids, one
    `PriorRunId` enum; the rest of the schema is the one without them."""
    without = report_output_type(REFS, SOURCES).model_json_schema()
    got = report_output_type(REFS, SOURCES, prior_run_ids=PRIOR).model_json_schema()
    assert list(got["properties"]) == list(ReportBodyWithChanges.model_fields)
    assert list(got["properties"])[-1] == "changes_from_previous"
    changes = got["properties"].pop("changes_from_previous")
    assert changes["items"] == {"$ref": "#/$defs/JudgmentChange"}
    change = got["$defs"].pop("JudgmentChange")
    assert change["properties"]["prior_run_id"] == {"$ref": "#/$defs/PriorRunId"}
    assert change["properties"]["change"] == {"$ref": "#/$defs/ChangeKind"}
    assert got["$defs"].pop("PriorRunId") == {
        "enum": PRIOR,
        "title": "PriorRunId",
        "type": "string",
    }
    assert got["$defs"].pop("ChangeKind")["enum"] == ["consistent", "changed"]
    assert got == without


def test_with_earlier_reports_and_a_source_summary_the_schema_has_both():
    """CRL-96 with CRL-97: each adds its own field; the body keeps `ReportBody`'s field order."""
    got = report_output_type(
        REFS, SOURCES, prior_run_ids=PRIOR, access_terms=["unknown"], summary=True
    ).model_json_schema()
    # every field but CRL-147's key assumptions and indicators and CRL-149's main judgment
    # evidence, which this template does not have
    assert list(got["properties"]) == list(ReportBody.model_fields)[:-3]
    assert got["properties"]["source_summary"] == {"$ref": "#/$defs/SourceSummaryStatement"}
    assert "PriorRunId" in got["$defs"] and "SourceAccess" in got["$defs"]
    strict_json_schema(got)


def test_the_changes_schema_is_inside_the_strict_subset():
    strict = strict_json_schema(
        report_output_type(REFS, SOURCES, quotes=True, prior_run_ids=PRIOR).model_json_schema()
    )
    change = strict["$defs"]["JudgmentChange"]
    assert change["required"] == [
        "prior_run_id",
        "prior_judgment",
        "change",
        "explanation",
        "claim_ids",
    ]
    assert change["additionalProperties"] is False
    assert strict["required"][-1] == "changes_from_previous"

    def refs_alone(node: object) -> None:  # OpenAI refuses keywords beside a $ref
        if isinstance(node, dict):
            assert "$ref" not in node or len(node) == 1, node
            for v in node.values():
                refs_alone(v)
        elif isinstance(node, list):
            for v in node:
                refs_alone(v)

    refs_alone(strict)


def test_a_reply_with_changes_parses_as_the_canonical_body_and_claim_ids_resolve():
    body = _body(["src1/u1"])
    body["changes_from_previous"] = [
        {
            "prior_run_id": "r-new",
            "prior_judgment": "Capacity will grow.",
            "change": "changed",
            "explanation": "The financing stalled.",
            "claim_ids": ["c9"],
        }
    ]
    with pytest.raises(ValidationError, match="unknown claim id 'c9'"):
        ReportBody.model_validate(body)
    body["changes_from_previous"][0]["claim_ids"] = ["c1"]
    parsed = ReportBody.model_validate(body)
    assert parsed.changes_from_previous[0].change.value == "changed"
    assert "changes_from_previous" in parsed.model_dump()
    assert "changes_from_previous" not in ReportBody.model_validate(_body(["src1/u1"])).model_dump()


NO_TERM = {"type": "null"}  # what `Claim.likelihood_term` may be besides a term (CRL-310)

# CRL-232: sha256 of each schema's sorted JSON, taken on main before the writer's `derived`
# marker existed (the conveyor with two draft claims, the structurer with two sentences)
BEFORE_DERIVED = {
    ("conveyor", "off"): "e91962a290bf9c77495e150409beade5e63d8c88750db29063d60dea7449ba1d",
    ("conveyor", "required"): "bbff769c3ded915610ad20ea740bc7235192960811c79a35f9242f9dd1db7727",
    ("structurer", "off"): "fbc73f5cc7578de944c43fe97d588b20d0d138b2802d673a08e03bba9c9585f4",
    ("structurer", "required"): "7e66aab8a12eae5c416af7a7d2cbd1bfee3581b4f1a6e6017774e62c675df29b",
}


def _digest(schema: dict) -> str:
    return hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()


@pytest.mark.parametrize("quotes", ["off", "required"])
def test_the_conveyors_and_structurers_schemas_are_those_sent_before_the_marker(
    make_ctx, make_config, quotes
):
    """CRL-232: only the writer is asked whether a claim is derived; the conveyor's and the
    structurer's per-call schemas are, quotes on and off, the ones sent before."""
    ctx = make_ctx(cfg=make_config(pipeline={"evidence_quotes": quotes}))
    conveyor = report_schema(ctx, ["c1", "c2"])
    structurer = structure_schema(ctx, ["One sentence.", "Another sentence."])
    # CRL-310: the one difference since, the conveyor's likelihood term as an enum
    del conveyor["$defs"]["LikelihoodTerm"]
    term = conveyor["$defs"]["Claim"]["properties"]["likelihood_term"]
    assert term.pop("anyOf")[0] == {"$ref": "#/$defs/LikelihoodTerm"}
    term.update(anyOf=[{"type": "string"}, NO_TERM], title="Likelihood Term")
    assert "derived" not in json.dumps(conveyor) and "derived" not in json.dumps(structurer)
    assert _digest(conveyor) == BEFORE_DERIVED["conveyor", quotes]
    assert _digest(structurer) == BEFORE_DERIVED["structurer", quotes]


@pytest.mark.parametrize("quotes", [False, True])
def test_the_writers_schema_requires_a_boolean_derived_marker(quotes):
    """CRL-232: `derived=True` (the writer's call) adds a required, non-null `derived` boolean
    to the claim, after every other field, inside the strict subset; without it the schema is
    unchanged."""
    plain = report_output_type(REFS, SOURCES, quotes=quotes).model_json_schema()
    marked = report_output_type(REFS, SOURCES, quotes=quotes, derived=True).model_json_schema()
    claim = marked["$defs"]["Claim"]
    assert list(claim["properties"])[-1] == "derived" and "derived" in claim["required"]
    assert claim["properties"]["derived"]["type"] == "boolean"
    assert claim["properties"]["derived"]["description"].startswith("true only when")
    del claim["properties"]["derived"]
    claim["required"].remove("derived")
    assert marked == plain
    strict = strict_json_schema(
        report_output_type(REFS, SOURCES, quotes=quotes, derived=True).model_json_schema()
    )
    derived = strict["$defs"]["Claim"]["properties"]["derived"]
    assert derived["type"] == "boolean" and "anyOf" not in derived
    assert strict["$defs"]["Claim"]["required"][-1] == "derived"


PHIA_PACKS = Path(__file__).parents[3] / "docs" / "examples" / "phia" / "packs"


@pytest.mark.parametrize("writer", [True, False], ids=["writer", "conveyor"])
@pytest.mark.parametrize(
    ("name", "packs_dir", "terms"),
    [
        (
            "icd203-base",
            None,
            [
                "almost no chance",
                "very unlikely",
                "unlikely",
                "roughly even chance",
                "likely",
                "very likely",
                "almost certain",
            ],
        ),
        (
            "phia-base",
            PHIA_PACKS,
            [
                "remote chance",
                "highly unlikely",
                "unlikely",
                "realistic possibility",
                "likely",
                "highly likely",
                "almost certain",
            ],
        ),
    ],
)
def test_a_claims_likelihood_term_is_null_or_one_of_the_packs(
    make_ctx, writer, name, packs_dir, terms
):
    """CRL-310: a `json_schema` server cannot generate a term outside the lexicon ("high"). The
    PHIA pack's synonyms ("probable") are not offered: a claim records its band's term."""
    ctx = make_ctx()
    ctx.pack = load_pack(name, packs_dir=packs_dir) if packs_dir else load_pack(name)
    schema = report_schema(ctx, derived=True) if writer else report_schema(ctx, ["c1"])
    assert schema["$defs"]["LikelihoodTerm"]["enum"] == terms
    strict = strict_json_schema(schema)
    claim = strict["$defs"]["Claim"]
    assert "likelihood_term" in claim["required"]
    assert claim["properties"]["likelihood_term"] == {
        "anyOf": [{"$ref": "#/$defs/LikelihoodTerm"}, NO_TERM],
        "description": ReportBody.model_json_schema()["$defs"]["Claim"]["properties"][
            "likelihood_term"
        ]["description"],
    }


def test_without_likelihood_terms_the_schema_is_the_one_sent_before_them(make_ctx):
    """CRL-310: an empty enum is no schema, so a pack with no likelihood terms keeps the plain
    string and the validator refuses any term."""
    ctx = make_ctx()
    lexicon = ctx.pack.lexicon.model_copy(update={"likelihood": []})
    ctx.pack = ctx.pack.model_copy(update={"lexicon": lexicon})
    schema = report_schema(ctx)
    assert "LikelihoodTerm" not in schema["$defs"]
    term = schema["$defs"]["Claim"]["properties"]["likelihood_term"]
    assert term["anyOf"] == [{"type": "string"}, NO_TERM]


@pytest.mark.parametrize("quotes", [False, True])
def test_the_likelihood_enum_changes_nothing_else_in_the_schema(quotes):
    """CRL-310: the fields, their order and every other definition are as without it."""
    plain = report_output_type(REFS, SOURCES, quotes=quotes).model_json_schema()
    got = report_output_type(
        REFS, SOURCES, quotes=quotes, likelihood_terms=["likely", "unlikely"]
    ).model_json_schema()
    assert list(got["$defs"]["Claim"]["properties"]) == list(plain["$defs"]["Claim"]["properties"])
    assert got["$defs"].pop("LikelihoodTerm")["enum"] == ["likely", "unlikely"]
    term = got["$defs"]["Claim"]["properties"]["likelihood_term"]
    term.update(anyOf=[{"type": "string"}, NO_TERM], title="Likelihood Term")
    assert got == plain


def test_a_term_a_lexicon_lists_twice_is_in_the_enum_once():
    """CRL-310: a lexicon without synonyms may name a term twice (R-CRL173-2), and a strict server
    may refuse an enum that repeats a value."""
    schema = report_output_type(
        REFS, SOURCES, likelihood_terms=["likely", "unlikely", "likely"]
    ).model_json_schema()
    assert schema["$defs"]["LikelihoodTerm"]["enum"] == ["likely", "unlikely"]


def test_a_wrong_likelihood_term_does_not_fit_the_per_call_type():
    """CRL-310: "high", the reply that failed three rehearsal runs, is outside the enum; null and
    a lexicon term are inside it."""
    model = report_output_type(REFS, SOURCES, likelihood_terms=["likely", "unlikely"])
    body = _body(["src1/u1"])
    for term in (None, "likely"):
        body["claims"][0]["likelihood_term"] = term
        model.model_validate(body)
    body["claims"][0]["likelihood_term"] = "high"
    with pytest.raises(ValidationError, match="likelihood_term"):
        model.model_validate(body)
