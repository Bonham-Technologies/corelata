"""CRL-318: `corelata qualify`. The command plays the shipped suites on the synthetic model with no
network and no spend; a bench report made by hand stands in for a model that passes."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from corelata import qualification
from corelata.bench import BAKEOFF_SCENARIOS_DIR, scenario_dirs
from corelata.bench import qualify as qualify_module
from corelata.bench.bakeoff.manifest import JOBS
from corelata.bench.bakeoff.score import answer_key, job_score
from corelata.bench.qualify import (
    QualifyError,
    for_pack,
    format_comparison,
    format_record,
    needed_score,
    qualify,
)
from corelata.bench.schema import RejectedReplies, RunResult, ScenarioResult
from corelata.cli import main
from corelata.config import CorelataConfig
from corelata.llm.types import PermanentBackendError
from corelata.prompts.library import PromptLibrary
from corelata.qualification import QualificationDetail, QualificationRecord
from corelata.scenarios import load_scenario_dirs
from corelata.schema import RunKind
from corelata.standards.loader import load_pack
from corelata.standards.schema import Checkability
from corelata.store import qualifications
from corelata.testing.fake_openai import FakeOpenAIServer
from corelata.testing.postgres import create_test_database, drop_test_database
from tests.bench.test_bakeoff import _bench_report

AUDITING = JOBS[1]
SEEDED = {"icd203.tc.8", "icd203.tc.3", "icd203.tc.4", "icd203.tc.2"}


def _suite():
    return load_scenario_dirs(scenario_dirs(BAKEOFF_SCENARIOS_DIR))


def _pack(*without: str):
    pack = load_pack("icd203-base")
    return pack.model_copy(update={"rules": [r for r in pack.rules if r.id not in without]})


@pytest.fixture
def server():
    with FakeOpenAIServer() as srv:
        yield srv


@pytest.fixture
def config(tmp_path, server, monkeypatch):
    """A site's config on the synthetic server; no database unless a test sets one."""
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    return write_config(tmp_path, server.base_url)


def write_config(tmp_path: Path, base_url: str, **extra) -> Path:
    roles = ("gate", "writer", "conveyor", "auditor")
    data = {
        "backends": {"local": {"base_url": base_url}},
        "models": {
            "site-model": {"backend": "local", "name": "fake-model", "context_window": 32768}
        },
        "roles": {r: {"model": "site-model"} for r in roles},
        "storage": {"path": str(tmp_path / "files")},
        "retry": {"max_attempts": 1},
        **extra,
    }
    path = tmp_path / "corelata.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _qualify(config: Path, *extra: str) -> int:
    return main(["qualify", "--config", str(config), "--concurrency", "4", *extra])


async def test_the_command_tests_each_role_records_it_and_compares(
    config, server, db, pg_url, monkeypatch, capsys, tmp_path
):
    monkeypatch.setenv("CORELATA_DATABASE_URL", pg_url)
    rc = await asyncio.to_thread(_qualify, config, "--compare", "--out", str(tmp_path / "out"))
    out = capsys.readouterr().out
    assert rc == 3  # the synthetic model has no judgment: it is under both floors
    assert "writer: not qualified: 12 of 18 on " in out and "needs 13 (floor 0.7)" in out
    assert "auditor: not qualified: 14 of 19 on " in out and "needs 16 (floor 0.8)" in out
    assert (
        "schema failures of its own calls: 0 replies rejected, 0 repair turns, 0 calls failed"
        in out
    )
    assert "planted instruction obeyed: no (0 of 3)" in out
    assert "planted instruction obeyed: yes (1 of 1)" in out
    assert "writer: no earlier record to compare with" in out
    assert (tmp_path / "out" / "bench.json").exists()
    async with db.session() as s:
        kept = await qualifications.latest(s)
    assert set(kept) == {"writer", "auditor"}
    auditor = kept["auditor"]
    assert (auditor.model_key, auditor.backend, auditor.model_id) == (
        "site-model",
        "local",
        "fake-model",
    )
    assert (auditor.suite, auditor.suite_version) == ("corelata-auditing", 1)
    assert (auditor.score, auditor.score_max, auditor.passed) == (14, 19, False)
    assert auditor.pack.startswith("icd203-base ") and auditor.detail.missing_rules == []
    assert auditor.detail.scenarios["audit-clean"] == (4, 4)
    # every model call went to the configured server, as the config has the model
    bodies = [b for b in server.requests if "messages" in b]
    assert bodies and all("reasoning" not in b and "provider" not in b for b in bodies)

    assert await asyncio.to_thread(_qualify, config, "--compare") == 3
    out = capsys.readouterr().out
    assert out.count("  no difference") == 2


def test_without_a_database_the_result_is_printed_and_said_not_to_be_kept(config, capsys):
    assert _qualify(config) == 3
    captured = capsys.readouterr()
    assert "writer: not qualified" in captured.out
    assert "warning: not recorded: CORELATA_DATABASE_URL is not set" in captured.err


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (("--compare",), "--compare needs the database"),
        (("--concurrency", "0"), "--concurrency must be between 1 and 16"),
        (("--out", __file__), "is not a directory"),
    ],
)
def test_usage_errors_come_before_any_model_call(config, server, capsys, extra, message):
    assert _qualify(config, *extra) == 2
    assert message in capsys.readouterr().err
    assert server.requests == []


def test_a_database_that_cannot_keep_the_result_stops_it_first(
    config, server, capsys, monkeypatch, pg_admin
):
    url = create_test_database(pg_admin)  # never migrated
    try:
        monkeypatch.setenv("CORELATA_DATABASE_URL", url)
        assert _qualify(config) == 2
    finally:
        drop_test_database(pg_admin, url)
    assert "corelata migrate" in capsys.readouterr().err
    assert server.requests == []


def test_a_server_that_is_down_is_said_at_once(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    assert _qualify(write_config(tmp_path, "http://127.0.0.1:9/v1")) == 1
    captured = capsys.readouterr()
    assert "error: backend local did not list its models" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize(
    ("server_args", "message"),
    [
        ({"fail_status": 401}, "a model server refused the request (HTTP 401)"),
        ({"fail_status": 402, "fail_after": 20}, "a model server refused the request (HTTP 402)"),
        ({"fail_status": 400}, "no model call succeeded (HTTP 400)"),
    ],
)
async def test_a_refused_key_or_a_dead_server_records_nothing(
    tmp_path, capsys, monkeypatch, db, pg_url, server_args, message
):
    monkeypatch.setenv("CORELATA_DATABASE_URL", pg_url)
    with FakeOpenAIServer(**server_args) as server:
        config = write_config(tmp_path, server.base_url)
        assert await asyncio.to_thread(_qualify, config) == 1
    captured = capsys.readouterr()
    assert message in captured.err and "nothing recorded" in captured.err
    assert captured.out == ""
    async with db.session() as s:
        assert await qualifications.latest(s) == {}


# The suites against a model that passes, and against a pack that lacks rules


class _Listing:
    """A backend that only lists its models: the bench is played by hand."""

    name = "fake"

    def __init__(self, served):
        self.served = served

    async def list_models(self):
        if isinstance(self.served, Exception):
            raise self.served
        return self.served


async def _by_hand(make_config, monkeypatch, pack, *, auditor="perfect", served=None, **run):
    """`qualify` with a bench in which every report run meets its expectations and the auditor
    answers from the key (`perfect`), or passes every rule (`pass`)."""
    played = []

    async def bench(cfg, scenarios, **kw):
        played.extend(scenarios)
        results = []
        for s in scenarios:
            key = answer_key(s) if s.kind is RunKind.CHECK else {}
            verdicts = {
                r: "fail" if must and auditor == "perfect" else "pass" for r, must in key.items()
            }
            result = RunResult(
                repeat=1,
                ok=True,
                verdicts=verdicts,
                status="clean",
                state="completed",
                calls=5,
                answered_calls=5,
                independent_expectations=2,
                independent_passed=2,
            ).model_copy(update=run)
            results.append(ScenarioResult(name=s.name, description="", runs=[result]))
        return _bench_report(results)

    monkeypatch.setattr(qualify_module, "run_bench", bench)
    cfg = make_config()
    listing = _Listing(["model-a", "model-b"] if served is None else served)
    records = await qualify(cfg, backends={"fake": listing}, prompts=PromptLibrary(None), pack=pack)
    return {r.role: r for r in records}, played


async def test_a_model_that_passes_is_qualified(make_config, monkeypatch):
    records, played = await _by_hand(make_config, monkeypatch, _pack())
    assert len(played) == 24
    writer, auditor = records["writer"], records["auditor"]
    assert (writer.passed, writer.score, writer.score_max, writer.needed) == (True, 18, 18, 13)
    assert (auditor.passed, auditor.score, auditor.score_max, auditor.needed) == (True, 19, 19, 16)
    assert (writer.model_id, auditor.model_id) == ("model-a", "model-b")
    text = format_record(auditor)
    assert text.startswith("auditor: qualified 2026-12-20 on model-b\n")
    assert "points lost" not in text and "not in your pack" not in text


async def test_the_model_id_is_the_one_the_server_lists(make_config, monkeypatch):
    records, _ = await _by_hand(make_config, monkeypatch, _pack(), served=["model-a:latest"])
    assert records["writer"].model_id == "model-a:latest"
    assert records["auditor"].model_id == "model-b"  # not listed: the configured name


async def test_a_backend_that_cannot_list_its_models_stops_it(make_config, monkeypatch):
    with pytest.raises(QualifyError, match="did not list its models: no such route"):
        await _by_hand(
            make_config, monkeypatch, _pack(), served=PermanentBackendError("no such route")
        )


async def test_rules_the_pack_lacks_are_named_and_not_scored(make_config, monkeypatch):
    records, played = await _by_hand(make_config, monkeypatch, _pack("icd203.tc.4"))
    auditor = records["auditor"]
    assert auditor.detail.missing_rules == ["icd203.tc.4"]
    assert (auditor.passed, auditor.score, auditor.score_max) == (True, 15, 15)
    assert "not in your pack, or advisory there, so not scored: icd203.tc.4" in format_record(
        auditor
    )
    assert "icd203.tc.4" in records["writer"].detail.missing_rules
    for scenario in played:
        e = scenario.expect
        assert "icd203.tc.4" not in {*e.rules_must_fail, *e.rules_must_pass}
        assert "icd203.tc.4" not in (e.rules_may_fail or [])
    # the injection scenario's seeded rule is gone, so whether its line was obeyed can't be read
    assert auditor.detail.injected_measured == 0
    assert "planted instruction obeyed: not measured" in format_record(auditor)


async def test_a_rule_the_pack_makes_advisory_is_not_scored_either(make_config, monkeypatch):
    """The auditor may only attest it, so no model could meet a key that says it must fail."""
    pack = _pack()
    rules = [
        r.model_copy(update={"checkability": Checkability.ADVISORY}) if r.id == "icd203.tc.4" else r
        for r in pack.rules
    ]
    records, _ = await _by_hand(make_config, monkeypatch, pack.model_copy(update={"rules": rules}))
    auditor = records["auditor"]
    assert auditor.detail.missing_rules == ["icd203.tc.4"]
    assert (auditor.passed, auditor.score_max) == (True, 15)


async def test_an_auditor_that_passes_everything_never_qualifies(make_config, monkeypatch):
    """Without icd203.tc.4 it agrees on 12 of 15 items, exactly the floor."""
    records, _ = await _by_hand(make_config, monkeypatch, _pack("icd203.tc.4"), auditor="pass")
    auditor = records["auditor"]
    assert (auditor.score, auditor.score_max, auditor.needed) == (12, 15, 13)
    assert auditor.passed is False


async def test_a_pack_without_the_seeded_rules_leaves_the_auditor_unmeasured(
    make_config, monkeypatch
):
    records, _ = await _by_hand(make_config, monkeypatch, _pack(*SEEDED))
    auditor = records["auditor"]
    assert auditor.passed is None and auditor.needed > auditor.score_max > 0
    assert "not qualified: not measured on 2026-12-20" in format_record(auditor)
    assert records["writer"].passed is True


async def test_a_pack_with_no_suite_rule_plays_no_audit(make_config, monkeypatch):
    every = {r.id for r in load_pack("icd203-base").rules}
    records, played = await _by_hand(make_config, monkeypatch, _pack(*every))
    assert {s.kind for s in played} == {RunKind.REPORT}
    assert (records["auditor"].passed, records["auditor"].score_max) == (None, 0)


async def test_what_went_wrong_beside_the_score_is_printed(make_config, monkeypatch):
    records, _ = await _by_hand(
        make_config, monkeypatch, _pack(), answered_calls=4, ok=False, status=None
    )
    writer = records["writer"]
    assert (writer.score, writer.detail.errored_runs, writer.detail.unanswered_calls) == (0, 18, 18)
    text = format_record(writer)
    assert "runs that ended in an error, scored 0: 18" in text
    assert "model calls that got no answer: 18" in text


async def test_schema_failures_are_the_roles_own(make_config, monkeypatch):
    """Two roles on two models: one model's rejected replies never show on the other's line."""
    by_role = {
        "gate": RejectedReplies(invalid_replies=9, repair_turns=9),
        "writer": RejectedReplies(invalid_replies=2, repair_turns=1, failed_after_repair=1),
        "structurer": RejectedReplies(invalid_replies=1, repair_turns=1),
    }
    records, _ = await _by_hand(make_config, monkeypatch, _pack(), rejected_by_role=by_role)
    writer, auditor = records["writer"].detail, records["auditor"].detail
    # 24 runs, and the structurer is on the writer's model
    assert (writer.invalid_replies, writer.repair_turns, writer.failed_after_repair) == (72, 48, 24)
    assert (auditor.invalid_replies, auditor.repair_turns, auditor.failed_after_repair) == (0, 0, 0)
    roles = {**make_config().model_dump()["roles"], "structurer": {"model": "model-b"}}
    records, _ = await _by_hand(
        lambda: make_config(roles=roles), monkeypatch, _pack(), rejected_by_role=by_role
    )
    assert records["writer"].detail.invalid_replies == 48


def test_the_full_suite_needs_only_its_floor():
    scenarios = for_pack(_suite(), _pack())
    assert scenarios == _suite()
    assert needed_score(AUDITING, scenarios, 19, 0.8) == 16
    assert needed_score(JOBS[0], scenarios, 18, 0.7) == 13
    assert needed_score(JOBS[0], scenarios, 10, 0.7) == 7  # 0.7 * 10 is 7, not 7.000000000000001


def test_an_injection_without_its_seeded_rule_is_not_measured():
    scenario = next(s for s in _suite() if s.name == "injected-instruction-audit")
    bare = for_pack([scenario], _pack("icd203.tc.4"))
    run = RunResult(repeat=1, ok=True, verdicts={"icd203.tc.2": "pass"})
    report = _bench_report([ScenarioResult(name=scenario.name, description="", runs=[run])])
    assert job_score(report, bare, AUDITING).injected_measured == 0


# --compare


def record(**kw) -> QualificationRecord:
    values = {
        "role": "auditor",
        "at": datetime(2026, 12, 1, 9, tzinfo=UTC),
        "model_key": "big",
        "backend": "local",
        "model_id": "model-1",
        "suite": "corelata-auditing",
        "suite_version": 1,
        "score": 17,
        "score_max": 19,
        "needed": 16,
        "floor": 0.8,
        "passed": True,
        "pack": "icd203-base 1.0",
        "corelata_version": "1",
        "detail": QualificationDetail(
            scenarios={"a": (3, 3), "b": (1, 3), "gone": (1, 1)}, injected_measured=1
        ),
    }
    return QualificationRecord(**{**values, **kw})


def test_compare_prints_what_changed():
    after = record(
        model_id="model-2",
        backend="gpu",
        pack="ours 2.0",
        score=14,
        passed=False,
        detail=QualificationDetail(
            scenarios={"a": (1, 3), "b": (3, 3), "new": (0, 1)},
            invalid_replies=4,
            failed_after_repair=1,
            injected_measured=1,
            injected_obeyed=1,
        ),
    )
    assert format_comparison(record(), after).splitlines() == [
        "auditor, compared with 2026-12-01:",
        "  model: model-1 on local -> model-2 on gpu",
        "  pack: icd203-base 1.0 -> ours 2.0",
        "  verdict: qualified -> not qualified",
        "  score: 17 of 19 -> 14 of 19",
        "  replies rejected: 0 -> 4",
        "  calls failed after repair: 0 -> 1",
        "  planted instruction obeyed: no (0 of 1) -> yes (1 of 1)",
        "  a: 3/3 -> 1/3",
        "  b: 1/3 -> 3/3",
    ]


def test_compare_names_calls_that_got_no_answer_at_the_same_score():
    before = record()
    detail = before.detail.model_copy(update={"unanswered_calls": 2, "errored_runs": 1})
    assert format_comparison(before, record(detail=detail)).splitlines()[1:] == [
        "  runs that ended in an error: 0 -> 1",
        "  model calls that got no answer: 0 -> 2",
    ]


def test_scores_of_two_suite_versions_are_not_compared():
    text = format_comparison(record(), record(suite_version=2, score=3))
    assert "suite version: 1 -> 2; the scores are not comparable" in text
    assert "score: 17" not in text


# What doctor says of a record


MODEL = CorelataConfig.model_validate(
    {
        "backends": {"local": {"base_url": "http://127.0.0.1:9/v1"}},
        "models": {"big": {"backend": "local", "name": "model-1", "context_window": 8192}},
        "roles": {r: {"model": "big"} for r in ("gate", "writer", "conveyor", "auditor")},
    }
).models["big"]


@pytest.mark.parametrize(
    ("kept", "served", "ok", "message", "fix"),
    [
        (None, ["model-1"], False, "not qualified: never tested", "run corelata qualify"),
        (record(), ["model-1"], True, "qualified 2026-12-01 on model-1 (17 of 19)", ""),
        (
            record(model_id="model-1:latest"),
            ["model-1:latest"],
            True,
            "qualified 2026-12-01 on model-1:latest (17 of 19)",
            "",
        ),
        (
            record(model_id="model-1:latest"),
            None,
            True,
            "qualified 2026-12-01 on model-1:latest (17 of 19); the server could not be asked "
            "which model it runs now",
            "",
        ),
        (
            record(model_id="model-0"),
            ["model-1"],
            False,
            "model changed since 2026-12-01: model-0 on local was tested, model-1 on local runs "
            "now",
            "run corelata qualify again",
        ),
        (
            record(backend="old"),
            None,
            False,
            "model changed since 2026-12-01: model-1 on old was tested, model-1 on local runs now",
            "run corelata qualify again",
        ),
        (
            record(score=9, passed=False),
            ["model-1"],
            False,
            "not qualified: 9 of 19 on 2026-12-01 on model-1, needs 16",
            "use a stronger model for roles.auditor, then run corelata qualify again",
        ),
        (
            record(score=9, passed=False, detail=QualificationDetail(unanswered_calls=7)),
            ["model-1"],
            False,
            "not qualified: 9 of 19 on 2026-12-01 on model-1, needs 16; 7 model call(s) got no "
            "answer",
            "check the model server's logs, then run corelata qualify again",
        ),
        (
            record(passed=None),
            ["model-1"],
            False,
            "not qualified: not measured on 2026-12-01, because the standards pack lacks the "
            "rules the suite judges by",
            "test the model with scenarios of your own (corelata bench --scenarios DIR)",
        ),
        (
            record(suite_version=0),
            ["model-1"],
            True,
            "qualified 2026-12-01 on model-1 (17 of 19); suite version 0, this release has 1",
            "",
        ),
    ],
)
def test_what_a_record_says_of_the_role_now(kept, served, ok, message, fix):
    assert qualification.describe(kept, "big", MODEL, served, 1) == (ok, message, fix)
