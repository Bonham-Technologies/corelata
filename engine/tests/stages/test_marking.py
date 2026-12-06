"""CRL-169: with an ordered list of handling markings the engine, not the model, sets the report's
marking: the most restrictive of the markings the analyst stated for the sources its claims
cite."""

import json

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from corelata.schema import ReportBody, SourceStatement
from corelata.stages.context import StageError
from corelata.stages.convey import run_conveyor
from corelata.stages.marking import (
    RULE_ALL,
    RULE_CITED,
    derive_marking,
    missing_marking_errors,
    run_marking_errors,
)
from corelata.stages.stated import statement_errors
from corelata.stages.write import report_schema, run_writer
from corelata.testing.sources import text_source
from corelata.testing.synthetic import synthetic_response
from tests.stages.conftest import PORT

ORDER = ["UNCLASSIFIED", "CUI", "CONFIDENTIAL", "SECRET"]
LEAST_TO_MOST = "least_to_most_restrictive"


def ordered(pack, markings=ORDER):
    lexicon = pack.lexicon.model_copy(
        update={
            "handling_markings": list(markings),
            "handling_markings_order": "least_to_most_restrictive",
        }
    )
    return pack.model_copy(update={"lexicon": lexicon})


def marked(source_id: str, marking: str, *texts: str, name: str | None = None):
    source = text_source(source_id, *(texts or PORT), name=name or f"{source_id}.txt")
    return source.model_copy(update={"stated": SourceStatement(handling_marking=marking)})


def _body(ctx, cited: dict[str, list[str]]) -> ReportBody:
    """A valid writer reply whose claims cite exactly the refs given per claim id."""
    data = synthetic_response(
        {
            "task": "writer",
            "value_statement": ctx.value_statement,
            "lexicon": ctx.pack.lexicon.model_view(),
            "units": ctx.unit_payload(ctx.index.refs()),
            "sources": ctx.source_payload(),
            "template": ctx.pack.template.model_dump(),
        }
    )
    data["claims"] = [
        {"id": cid, "text": f"Claim {cid}.", "kind": "fact", "evidence": refs}
        for cid, refs in cited.items()
    ]
    data["key_judgments"][0]["claim_ids"] = [next(iter(cited))]
    data["analysis"] = [
        {"heading": "Analysis", "paragraphs": [{"text": "Text.", "claim_ids": list(cited)}]}
    ]
    data["alternatives"] = []
    data.pop("changes_from_previous", None)
    return ReportBody.model_validate(data)


def test_a_lexicon_without_an_order_hashes_and_dumps_as_before(pack):
    assert pack.lexicon.handling_markings_order is None
    assert "handling_markings_order" not in pack.lexicon.model_dump()
    assert not pack.lexicon.orders_markings
    lexicon = ordered(pack).lexicon
    assert lexicon.orders_markings
    assert lexicon.model_dump()["handling_markings_order"] == "least_to_most_restrictive"
    assert "handling_markings_order" not in lexicon.model_view()  # only the engine reads it


def test_an_ordered_list_may_not_repeat_a_marking(pack):
    from corelata.standards.schema import Lexicon

    data = {**pack.lexicon.model_dump(), "handling_markings_order": LEAST_TO_MOST}
    with pytest.raises(ValueError, match="'SECRET' twice"):
        Lexicon.model_validate({**data, "handling_markings": ["SECRET", "UNCLASSIFIED", "SECRET"]})
    unordered = {**pack.lexicon.model_dump(), "handling_markings": ["A", "A"]}
    assert Lexicon.model_validate(unordered).handling_markings == ["A", "A"]  # as before


def test_a_stated_marking_is_checked_against_the_pack_list(pack):
    good = SourceStatement(handling_marking="UNCLASSIFIED")
    assert statement_errors(good, pack.lexicon, "source a.txt") == []
    bad = SourceStatement(handling_marking="TOP SECRET")
    [error] = statement_errors(bad, pack.lexicon, "source a.txt")
    assert error == (
        "source a.txt: handling marking 'TOP SECRET' is not in the lexicon (allowed: UNCLASSIFIED)"
    )
    assert SourceStatement(handling_marking="  SECRET ").values() == {"handling_marking": "SECRET"}


def test_a_source_without_a_marking_is_named(pack):
    a = ("source a.txt", SourceStatement(handling_marking="UNCLASSIFIED"))
    b = ("source b.txt", SourceStatement(origin="Reuters"))
    # without an order: nothing stated anywhere is today's behaviour; a mix is refused
    assert missing_marking_errors([("source b.txt", SourceStatement())], pack.lexicon) == []
    [error] = missing_marking_errors([a, b], pack.lexicon)
    assert error.startswith("source b.txt: no handling marking is stated")
    assert "another source of the run has one" in error
    # with an order every source needs one, even when none has
    lexicon = ordered(pack).lexicon
    errors = missing_marking_errors([b, ("source c.txt", SourceStatement())], lexicon)
    assert [e.split(":")[0] for e in errors] == ["source b.txt", "source c.txt"]
    assert "the pack sets the report's handling marking from its sources'" in errors[0]
    assert missing_marking_errors([a], lexicon) == []


def test_the_run_check_covers_unknown_markings_too(pack):
    lexicon = ordered(pack).lexicon
    sources = [marked("src1", "TOP SECRET", name="a.txt"), text_source("src2", "x", name="b.txt")]
    errors = run_marking_errors(sources, lexicon)
    assert errors == [
        "source a.txt: handling marking 'TOP SECRET' is not in the lexicon "
        f"(allowed: {', '.join(ORDER)})",
        "source b.txt: no handling marking is stated; the pack sets the report's handling "
        "marking from its sources', so state one for every source of the run",
    ]


async def test_the_writer_schema_drops_the_marking_and_the_engine_sets_it(
    make_ctx, fake_backend, pack
):
    ctx = make_ctx(
        marked("src1", "CUI"), marked("src2", "SECRET", "Rail link opened."), marked("src3", "CUI")
    )
    ctx.pack = ordered(pack)
    assert "handling_marking" not in report_schema(ctx)["properties"]
    assert "handling_marking" not in report_schema(ctx)["required"]
    body = await run_writer(ctx, iteration=0, prior=None, findings=[])
    sent = fake_backend.requests[0].json_schema
    assert "handling_marking" not in sent["properties"]
    assert type(body) is ReportBody
    assert body.handling_marking == "SECRET"
    assert ctx.marking is not None
    assert ctx.marking.model_dump() == {
        "marking": "SECRET",
        "source_id": "src2",
        "rule": RULE_CITED,
        "sources": {"src1": "CUI", "src2": "SECRET", "src3": "CUI"},
    }


async def test_without_an_order_the_model_still_chooses(make_ctx, fake_backend):
    ctx = make_ctx(marked("src1", "UNCLASSIFIED"))
    assert "handling_marking" in report_schema(ctx)["required"]
    body = await run_writer(ctx, iteration=0, prior=None, findings=[])
    assert body.handling_marking == "UNCLASSIFIED"
    assert ctx.marking is None


async def test_an_uncited_source_does_not_raise_the_banner(make_ctx, fake_backend, pack):
    ctx = make_ctx(marked("src1", "CUI"), marked("src2", "SECRET", "Rail link opened."))
    ctx.pack = ordered(pack)
    body = _body(ctx, {"c1": ["src1/u1"], "c2": ["src1/u2"]})
    data = body.model_dump()
    data["handling_marking"] = "UNCLASSIFIED"  # a model's stray marking is not kept
    fake_backend.script("writer", json.dumps(data))
    out = await run_writer(ctx, iteration=0, prior=None, findings=[])
    assert out.handling_marking == "CUI"
    assert ctx.marking.source_id == "src1" and ctx.marking.sources == {"src1": "CUI"}


async def test_the_conveyor_cannot_change_the_marking(make_ctx, fake_backend, pack):
    ctx = make_ctx(marked("src1", "CONFIDENTIAL"))
    ctx.pack = ordered(pack)
    draft = await run_writer(ctx, iteration=0, prior=None, findings=[])
    data = draft.model_dump()
    data["handling_marking"] = "UNCLASSIFIED"
    fake_backend.script("conveyor", json.dumps(data))
    out = await run_conveyor(ctx, iteration=0, draft=draft, findings=[])
    assert out.handling_marking == "CONFIDENTIAL"
    assert "handling_marking" not in fake_backend.requests[-1].json_schema["properties"]


def test_no_cited_source_falls_back_to_every_source(make_ctx, pack):
    ctx = make_ctx(marked("src1", "CUI"), marked("src2", "SECRET", "Rail link opened."))
    lexicon = ordered(pack).lexicon
    body = _body(ctx, {"c1": []})
    basis = derive_marking(ctx.sources, lexicon, body)
    assert (basis.marking, basis.source_id, basis.rule) == ("SECRET", "src2", RULE_ALL)


def test_the_deciding_source_is_the_first_with_the_marking(make_ctx, pack):
    ctx = make_ctx(marked("src1", "CUI"), marked("src2", "CUI", "Rail link opened."))
    body = _body(ctx, {"c1": ["src2/u1"], "c2": ["src1/u1"]})
    basis = derive_marking(ctx.sources, ordered(pack).lexicon, body)
    assert (basis.marking, basis.source_id) == ("CUI", "src1")


def test_derivation_fails_closed(make_ctx, pack):
    """Unreachable after the start check, but never a silent default: a cited source with no
    marking, or one off the list, stops the stage."""
    lexicon = ordered(pack).lexicon
    ctx = make_ctx(marked("src1", "CUI"), text_source("src2", "Rail link opened."))
    with pytest.raises(StageError, match="source src2 has no stated handling marking"):
        derive_marking(ctx.sources, lexicon, _body(ctx, {"c1": ["src2/u1"]}))
    ctx = make_ctx(marked("src1", "TOP SECRET"))
    with pytest.raises(StageError, match="'TOP SECRET' is not in the lexicon's ordered list"):
        derive_marking(ctx.sources, lexicon, _body(ctx, {"c1": ["src1/u1"]}))
    ctx = make_ctx(marked("src1", "CUI"))
    with pytest.raises(StageError, match="cites 'src9/u1', a unit of no source of the run"):
        derive_marking(ctx.sources, lexicon, _body(ctx, {"c1": ["src9/u1"]}))


@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
@given(
    markings=st.lists(st.sampled_from(ORDER), min_size=1, max_size=6),
    data=st.data(),
)
def test_the_banner_never_falls_below_a_cited_source(markings, data, pack):
    """Criterion 5: whatever the sources' markings and whichever of them the claims cite."""
    lexicon = ordered(pack).lexicon
    sources = [marked(f"src{i}", m, f"Unit of source {i}.") for i, m in enumerate(markings, 1)]
    cited = data.draw(st.lists(st.sampled_from(sources), unique_by=lambda s: s.id))
    claims = {f"c{i}": [f"{s.id}/u1"] for i, s in enumerate(cited, 1)} or {"c1": []}
    body = ReportBody.model_validate(
        {
            "title": "t",
            "handling_marking": "",
            "key_judgments": [{"text": "k", "confidence": "low", "claim_ids": ["c1"]}],
            "scope_note": "",
            "sources": [{"source_id": s.id, "descriptor": "d"} for s in sources],
            "analysis": [],
            "alternatives": [],
            "gaps_and_indicators": [],
            "claims": [
                {"id": cid, "text": "x", "kind": "fact", "evidence": refs}
                for cid, refs in claims.items()
            ],
        }
    )
    basis = derive_marking(sources, lexicon, body)
    rank = ORDER.index
    considered = cited or sources
    assert all(rank(basis.marking) >= rank(s.stated.handling_marking) for s in considered)
    assert basis.marking in {s.stated.handling_marking for s in considered}
    deciding = next(s for s in sources if s.id == basis.source_id)
    assert deciding.stated.handling_marking == basis.marking
