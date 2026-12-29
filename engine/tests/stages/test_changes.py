"""CRL-317: what new sources change of the project's accepted reports: the input, the checks on
the answer and what is stored of it."""

import json
from datetime import UTC, datetime

import pytest

from corelata.llm.agent import StructuredOutputError
from corelata.llm.payload import parse_input
from corelata.llm.schema import strict_json_schema
from corelata.schema import (
    ChangeEffect,
    ChangesResult,
    CheckedAssumption,
    CheckedIndicator,
    CheckedReport,
    PriorJudgment,
)
from corelata.stages.changes import report_entry, run_changes
from corelata.stages.context import StageError
from corelata.testing.sources import text_source

NEWS = (
    "Container traffic through Varna fell by half after the CONTRADICTS strike.",
    "A second berth opened, as OBSERVED by the harbour master.",
    "Varna's container capacity grew again.",
    "Weather was mild.",
)


def _report(run_id: str = "r1", *judgments: str, **parts) -> CheckedReport:
    texts = judgments or ("Varna's container capacity likely grows.", "Rail lags behind.")
    parts = {
        "assumptions": [CheckedAssumption(text="The bank keeps lending.", if_wrong="It stalls.")],
        "indicators": [
            CheckedIndicator(text="A second berth opens.", judgment=2),
            CheckedIndicator(text="Tolls change."),
        ],
    } | parts
    return CheckedReport(
        run_id=run_id,
        title="T",
        accepted_at=datetime(2026, 11, 2, 23, tzinfo=UTC),
        key_judgments=[PriorJudgment(text=t, confidence="moderate") for t in texts],
        **parts,
    )


@pytest.fixture
def ctx(make_ctx, make_config):
    cfg = make_config(pipeline={"prior_judgments": {"max_reports": 3, "budget_tokens": 2000}})
    return make_ctx(text_source("src1", *NEWS), statement="", cfg=cfg)


def _payload(fake_backend, n: int = 0) -> dict:
    return parse_input([m.model_dump() for m in fake_backend.requests[n].messages])


def _answer(**changes) -> str:
    entry = {
        "run_id": "r1",
        "judgment": 1,
        "effect": "supports",
        "indicator": None,
        "evidence": ["src1/u3"],
        "reason": "Because.",
    } | changes
    return json.dumps({"changes": [entry]})


def test_the_entry_numbers_what_the_answer_names():
    assert report_entry(_report()) == {
        "run_id": "r1",
        "title": "T",
        "date": "2026-11-02",
        "key_judgments": [
            {"n": 1, "text": "Varna's container capacity likely grows.", "confidence": "moderate"},
            {"n": 2, "text": "Rail lags behind.", "confidence": "moderate"},
        ],
        "assumptions": [{"text": "The bank keeps lending.", "if_wrong": "It stalls."}],
        "indicators": [
            {"n": 1, "text": "A second berth opens.", "judgment": 2},
            {"n": 2, "text": "Tolls change."},
        ],
    }


async def test_each_effect_carries_the_judgment_the_passages_and_the_reason(ctx, fake_backend):
    reports, found = await run_changes(ctx, [_report()])
    assert [(r.run_id, r.cut) for r in reports] == [("r1", False)]
    assert [(f.judgment, f.effect, [p.ref for p in f.passages]) for f in found] == [
        (1, ChangeEffect.CONTRADICTS, ["src1/u1"]),
        (1, ChangeEffect.SUPPORTS, ["src1/u3"]),
        (2, ChangeEffect.INDICATOR_OBSERVED, ["src1/u2"]),
    ]
    assert found[0].judgment_text == "Varna's container capacity likely grows."
    assert found[0].confidence == "moderate" and found[0].indicator is None
    assert found[2].indicator == "A second berth opens."
    passage = found[0].passages[0]
    assert (passage.text, passage.source_name) == (NEWS[0], ctx.sources[0].name)
    assert passage.locator and not passage.suspect and found[0].reason
    [call] = ctx.runner.log.records
    assert (call.role, call.prompt_id) == ("gate", "changes")
    payload = _payload(fake_backend)
    assert payload["task"] == "changes" and payload["reports"] == [report_entry(_report())]
    # the passages that share words with the judgments and indicators come first
    assert payload["units"][-1]["ref"] == "src1/u4"


async def test_nothing_that_bears_on_a_judgment_is_an_answer(make_ctx, make_config):
    cfg = make_config(pipeline={"prior_judgments": {"max_reports": 3}})
    ctx = make_ctx(text_source("src1", "Weather was mild."), statement="", cfg=cfg)
    reports, found = await run_changes(ctx, [_report()])
    assert len(reports) == 1 and found == []


async def test_the_oldest_reports_are_cut_and_never_sent(ctx, fake_backend):
    long = _report("old", "x" * 9000)
    reports, _ = await run_changes(ctx, [_report(), long, _report("older"), _report("oldest")])
    assert [(r.run_id, r.cut) for r in reports] == [("r1", False), ("old", True), ("older", True)]
    assert [r["run_id"] for r in _payload(fake_backend)["reports"]] == ["r1"]


async def test_a_newest_report_over_the_budget_says_which_setting(ctx, fake_backend):
    with pytest.raises(StageError, match=r"prior_judgments\.budget_tokens \(2000\); raise it"):
        await run_changes(ctx, [_report("r1", "x" * 9000)])
    assert fake_backend.requests == []


async def test_reports_that_leave_no_room_in_the_window_name_both_settings(
    make_ctx, make_config, fake_backend
):
    base = make_config()
    window = base.models[base.roles.model_for("gate")].context_window
    cfg = make_config(
        pipeline={
            "gate_unit_budget_tokens": window - 2000,
            "prior_judgments": {"max_reports": 1},
        }
    )
    ctx = make_ctx(text_source("src1", *NEWS), statement="", cfg=cfg)
    with pytest.raises(StageError) as e:
        await run_changes(ctx, [_report()])
    assert "pipeline.gate_unit_budget_tokens" in str(e.value)
    assert "pipeline.prior_judgments.budget_tokens" in str(e.value)
    assert fake_backend.requests == []


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"run_id": "r9"}, "'r9' is not the run_id of a report given"),
        ({"judgment": 3}, "judgment 3 is not a key judgment of report r1, which has 2"),
        ({"judgment": 0}, "judgment 0 is not a key judgment"),
        ({"evidence": []}, "cite at least one ref"),
        ({"evidence": ["src1/u99"]}, "'src1/u99' is not a unit id"),
        ({"reason": " \x00 "}, "give one sentence as the reason"),
        ({"indicator": 1}, 'indicator must be null with effect "supports"'),
        ({"effect": "indicator_observed"}, 'effect "indicator_observed" needs the number'),
        ({"effect": "indicator_observed", "indicator": 3}, "one of the 2 indicators"),
        (
            {"effect": "indicator_observed", "indicator": 1},
            "indicator 1 bears on key judgment 2, not 1",
        ),
    ],
)
async def test_a_wrong_answer_gets_the_repair_turn_and_then_fails(
    ctx, fake_backend, changes, error
):
    fake_backend.script("changes", _answer(**changes), _answer(**changes))
    with pytest.raises(StructuredOutputError) as e:
        await run_changes(ctx, [_report()])
    assert error in str(e.value)
    assert (
        len(fake_backend.requests) == 2 and error in fake_backend.requests[1].messages[-1].content
    )


async def test_a_repeated_entry_is_refused_and_one_refs_given_twice_are_kept_once(
    ctx, fake_backend
):
    entry = json.loads(_answer(evidence=["src1/u3", "src1/u3"], reason="One\n line. "))
    twice = json.dumps({"changes": entry["changes"] * 2})
    fake_backend.script("changes", twice, json.dumps(entry))
    _, [found] = await run_changes(ctx, [_report()])
    assert "repeats an earlier entry" in fake_backend.requests[1].messages[-1].content
    assert [p.ref for p in found.passages] == ["src1/u3"] and found.reason == "One line."


async def test_an_indicator_that_names_no_judgment_takes_the_one_answered(ctx, fake_backend):
    fake_backend.script("changes", _answer(effect="indicator_observed", indicator=2))
    _, [found] = await run_changes(ctx, [_report()])
    assert (found.judgment, found.indicator) == (1, "Tolls change.")


def test_the_schema_stays_in_the_strict_subset():
    schema = strict_json_schema(ChangesResult.model_json_schema())
    change = schema["$defs"]["SourceChange"]
    assert change["required"] == list(change["properties"])
    assert change["additionalProperties"] is False
    assert change["properties"]["effect"] == {"$ref": "#/$defs/ChangeEffect"}
    assert "default" not in json.dumps(schema)
