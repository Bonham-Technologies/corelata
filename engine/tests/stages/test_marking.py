"""CRL-169: with an ordered list of handling markings the engine, not the model, sets the report's
marking: the most restrictive of the markings the analyst stated for the run's sources, cited or
not."""

import json
from datetime import UTC, datetime

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from corelata.schema import PriorJudgment, PriorReport, ReportBody, SourceStatement
from corelata.stages.context import ReturnedReport, StageError
from corelata.stages.convey import run_conveyor
from corelata.stages.marking import (
    RULE_SOURCES,
    RULE_SOURCES_AND_REPORTS,
    RULE_SOURCES_AND_RETURNED,
    RULE_SOURCES_REPORTS_AND_RETURNED,
    apply_marking,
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


def earlier(run_id: str, marking: str | None) -> PriorReport:
    """An earlier accepted report of the project, as the writer is given it, carrying `marking`."""
    return PriorReport(
        run_id=run_id,
        title=f"Report {run_id}",
        accepted_at=datetime(2026, 11, 12, tzinfo=UTC),
        key_judgments=[PriorJudgment(text="Varna grows.", confidence="moderate")],
        handling_marking=marking,
    )


def returned(marking: str | None, run_id: str | None = "r-returned") -> ReturnedReport:
    """The report a return's rerun revises, as the worker reads it: its marking, None when the
    run or its report is gone."""
    return ReturnedReport(run_id=run_id, handling_marking=marking)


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
        "rule": RULE_SOURCES,
        "sources": {"src1": "CUI", "src2": "SECRET", "src3": "CUI"},
    }


async def test_without_an_order_the_model_still_chooses(make_ctx, fake_backend):
    ctx = make_ctx(marked("src1", "UNCLASSIFIED"))
    assert "handling_marking" in report_schema(ctx)["required"]
    body = await run_writer(ctx, iteration=0, prior=None, findings=[])
    assert body.handling_marking == "UNCLASSIFIED"
    assert ctx.marking is None


async def test_an_uncited_source_raises_the_banner(make_ctx, fake_backend, pack):
    """Every source of the run reaches the report (its entry in the sources section, the source
    summary, the units the writer reads), so an uncited one counts as much as a cited one."""
    ctx = make_ctx(marked("src1", "CUI"), marked("src2", "SECRET", "Rail link opened."))
    ctx.pack = ordered(pack)
    body = _body(ctx, {"c1": ["src1/u1"], "c2": ["src1/u2"]})
    data = body.model_dump()
    data["handling_marking"] = "UNCLASSIFIED"  # a model's stray marking is not kept
    fake_backend.script("writer", json.dumps(data))
    out = await run_writer(ctx, iteration=0, prior=None, findings=[])
    assert {r.split("/")[0] for c in out.claims for r in c.evidence} == {"src1"}
    assert out.handling_marking == "SECRET"
    assert ctx.marking.source_id == "src2"
    assert ctx.marking.sources == {"src1": "CUI", "src2": "SECRET"}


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


def test_no_cited_source_still_counts_every_source(make_ctx, pack):
    ctx = make_ctx(marked("src1", "CUI"), marked("src2", "SECRET", "Rail link opened."))
    basis = derive_marking(ctx.sources, ordered(pack).lexicon)
    assert (basis.marking, basis.source_id, basis.rule) == ("SECRET", "src2", RULE_SOURCES)


def test_the_deciding_source_is_the_first_with_the_marking(make_ctx, pack):
    ctx = make_ctx(marked("src1", "CUI"), marked("src2", "CUI", "Rail link opened."))
    basis = derive_marking(ctx.sources, ordered(pack).lexicon)
    assert (basis.marking, basis.source_id) == ("CUI", "src1")


def test_derivation_fails_closed(make_ctx, pack):
    """Unreachable after the start check, but never a silent default: a source with no marking,
    or one off the list, stops the stage."""
    lexicon = ordered(pack).lexicon
    ctx = make_ctx(marked("src1", "CUI"), text_source("src2", "Rail link opened."))
    with pytest.raises(StageError, match="source src2 has no stated handling marking"):
        derive_marking(ctx.sources, lexicon)
    ctx = make_ctx(marked("src1", "TOP SECRET"))
    with pytest.raises(StageError, match="'TOP SECRET' is not in the lexicon's ordered list"):
        derive_marking(ctx.sources, lexicon)


async def test_an_earlier_report_the_writer_reads_raises_the_banner(make_ctx, fake_backend, pack):
    """`changes_from_previous` quotes an earlier report's key judgments verbatim, so its marking
    counts as a source's does; the trace names the earlier report that decided."""
    ctx = make_ctx(marked("src1", "CUI"))
    ctx.pack = ordered(pack)
    ctx.prior_reports = [earlier("r-newer", "CUI"), earlier("r-older", "SECRET")]
    out = await run_writer(ctx, iteration=0, prior=None, findings=[])
    assert out.handling_marking == "SECRET"
    assert ctx.marking.model_dump() == {
        "marking": "SECRET",
        "source_id": None,
        "prior_report_id": "r-older",
        "rule": RULE_SOURCES_AND_REPORTS,
        "sources": {"src1": "CUI"},
        "prior_reports": {"r-newer": "CUI", "r-older": "SECRET"},
    }


def test_a_source_decides_before_an_earlier_report_with_the_same_marking(make_ctx, pack):
    ctx = make_ctx(marked("src1", "UNCLASSIFIED"), marked("src2", "SECRET", "Rail link opened."))
    lexicon = ordered(pack).lexicon
    basis = derive_marking(ctx.sources, lexicon, [earlier("r1", "SECRET")])
    assert (basis.marking, basis.source_id, basis.prior_report_id) == ("SECRET", "src2", None)
    assert basis.rule == RULE_SOURCES_AND_REPORTS
    # without earlier reports the basis dumps as it did, naming no report
    plain = derive_marking(ctx.sources, lexicon).model_dump()
    assert "prior_reports" not in plain and "prior_report_id" not in plain


def test_an_earlier_report_off_the_list_fails_closed(make_ctx, pack):
    """An earlier report accepted under another list, or carrying no marking, stops the run at
    its start and the derivation, rather than be left out of the banner."""
    lexicon = ordered(pack).lexicon
    ctx = make_ctx(marked("src1", "CUI"))
    for marking in ("TOP SECRET", None):
        with pytest.raises(StageError, match="earlier report r1: handling marking"):
            derive_marking(ctx.sources, lexicon, [earlier("r1", marking)])
    errors = run_marking_errors(ctx.sources, lexicon, [earlier("r1", "TOP SECRET")])
    assert errors == [
        "earlier report r1: handling marking 'TOP SECRET' is not in the lexicon's ordered list "
        f"({', '.join(ORDER)}); run without project memory "
        "(pipeline.prior_judgments.max_reports: 0) or add the marking to the list"
    ]
    assert run_marking_errors(ctx.sources, lexicon, [earlier("r1", "SECRET")]) == []
    # without an order the model chooses the marking and earlier reports are not checked
    plain = [marked("src1", "UNCLASSIFIED")]
    assert run_marking_errors(plain, pack.lexicon, [earlier("r1", None)]) == []


async def test_a_returns_rerun_counts_the_returned_reports_marking(make_ctx, fake_backend, pack):
    """A return hands the rerun's writer each disputed claim's text verbatim (CRL-139), so the
    returned report's marking counts even when the rerun no longer reads what raised it (an
    earlier report it no longer reads); the trace names the returned report that decided."""
    ctx = make_ctx(marked("src1", "CUI"))
    ctx.pack = ordered(pack)
    ctx.returned = returned("SECRET")
    out = await run_writer(ctx, iteration=0, prior=None, findings=[])
    assert out.handling_marking == "SECRET"
    assert ctx.marking.model_dump() == {
        "marking": "SECRET",
        "source_id": None,
        "rule": RULE_SOURCES_AND_RETURNED,
        "sources": {"src1": "CUI"},
        "returned_report_id": "r-returned",
        "returned_report_marking": "SECRET",
    }


def test_a_source_or_earlier_report_decides_before_the_returned_report(make_ctx, pack):
    lexicon = ordered(pack).lexicon
    ctx = make_ctx(marked("src1", "SECRET"))
    basis = derive_marking(ctx.sources, lexicon, [earlier("r1", "SECRET")], returned("SECRET"))
    assert (basis.source_id, basis.prior_report_id) == ("src1", None)
    assert basis.rule == RULE_SOURCES_REPORTS_AND_RETURNED
    assert (basis.returned_report_id, basis.returned_report_marking) == ("r-returned", "SECRET")
    ctx = make_ctx(marked("src1", "CUI"))
    basis = derive_marking(ctx.sources, lexicon, [earlier("r1", "SECRET")], returned("SECRET"))
    assert (basis.source_id, basis.prior_report_id) == (None, "r1")
    # a returned report below the banner is still recorded as counted
    basis = derive_marking(ctx.sources, lexicon, (), returned("UNCLASSIFIED"))
    assert (basis.marking, basis.source_id, basis.returned_report_marking) == (
        "CUI",
        "src1",
        "UNCLASSIFIED",
    )


def test_a_returned_report_off_the_list_or_unrecorded_fails_closed(make_ctx, pack):
    """The returned report's marking unknown (its run or report gone) or off the ordered list
    stops the run at its start and the derivation, rather than be left out of the banner."""
    lexicon = ordered(pack).lexicon
    ctx = make_ctx(marked("src1", "CUI"))
    for parent in (returned("TOP SECRET"), returned(None), returned(None, run_id=None)):
        with pytest.raises(StageError, match="returned report .*: handling marking"):
            derive_marking(ctx.sources, lexicon, (), parent)
    assert run_marking_errors(ctx.sources, lexicon, (), returned("TOP SECRET")) == [
        "returned report r-returned: handling marking 'TOP SECRET' is not in the lexicon's "
        f"ordered list ({', '.join(ORDER)}); start a new run over the sources instead of "
        "returning this one"
    ]
    assert run_marking_errors(ctx.sources, lexicon, (), returned(None, run_id=None)) == [
        "returned report (deleted): handling marking not recorded; start a new run over the "
        "sources instead of returning this one"
    ]
    assert run_marking_errors(ctx.sources, lexicon, (), returned("SECRET")) == []
    # without an order the model chooses the marking and the returned report is not checked
    plain = [marked("src1", "UNCLASSIFIED")]
    assert run_marking_errors(plain, pack.lexicon, (), returned(None)) == []
    body = _body(make_ctx(*plain), {"c1": ["src1/u1"]})
    assert apply_marking(plain, pack.lexicon, body, (), returned(None)) == (body, None)


@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
@given(
    markings=st.lists(st.sampled_from(ORDER), min_size=1, max_size=6),
    earlier_markings=st.lists(st.sampled_from(ORDER), max_size=3),
    returned_marking=st.none() | st.sampled_from(ORDER),
    data=st.data(),
)
def test_the_banner_never_falls_below_any_run_source(
    markings, earlier_markings, returned_marking, data, pack
):
    """Criterion 5, for every source of the run, every earlier report the writer reads and, on a
    return's rerun, the returned report: whatever their markings and whichever of the sources the
    claims cite."""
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
    reports = [earlier(f"r{i}", m) for i, m in enumerate(earlier_markings, 1)]
    parent = returned(returned_marking) if returned_marking else None
    out, basis = apply_marking(sources, lexicon, body, reports, parent)
    assert out.handling_marking == basis.marking
    rank = ORDER.index
    stated = [s.stated.handling_marking for s in sources] + earlier_markings
    stated += [returned_marking] if returned_marking else []
    assert all(rank(basis.marking) >= rank(m) for m in stated)
    assert basis.marking in stated
    if basis.source_id is not None:
        deciding = next(s for s in sources if s.id == basis.source_id)
        assert deciding.stated.handling_marking == basis.marking
    elif basis.prior_report_id is not None:
        deciding = next(r for r in reports if r.run_id == basis.prior_report_id)
        assert deciding.handling_marking == basis.marking
        assert basis.marking not in {s.stated.handling_marking for s in sources}
    else:
        assert basis.marking == returned_marking == basis.returned_report_marking
        assert basis.marking not in {s.stated.handling_marking for s in sources}
        assert basis.marking not in earlier_markings
