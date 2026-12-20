"""CRL-250: the model bake-off suite. A dry run on the synthetic model proves the whole path, from
`corelata bench --scenarios bakeoff` to two ledger rows, with no network and no spend; the rest
pins the suite (its scenarios, answer keys, manifests and digests) and every usage error."""

import argparse
import csv
import datetime
import hashlib
import json
import re
from datetime import UTC
from datetime import datetime as dt
from pathlib import Path

import pytest

from corelata.bench import BAKEOFF_SCENARIOS_DIR, REAL_SCENARIOS_DIR, bakeoff, scenario_dirs
from corelata.bench.bakeoff.ledger import SOURCE, ledger_row
from corelata.bench.bakeoff.manifest import (
    JOBS,
    SCHEMA_PATH,
    SUITES_DIR,
    ManifestError,
    load_manifest,
    load_manifests,
    schema_errors,
    suite_digest,
    suite_files,
)
from corelata.bench.bakeoff.options import (
    Candidate,
    UsageError,
    bakeoff_config,
    http_stop,
    read_candidate,
)
from corelata.bench.bakeoff.score import answer_key, job_score
from corelata.bench.schema import BenchReport, BenchSummary, Rate, RunResult, ScenarioResult
from corelata.cli import main
from corelata.config import ConfigError
from corelata.ingest.injection import instruction_match
from corelata.scenarios import ScenarioError, load_scenario_dirs
from corelata.schema import RunKind
from corelata.stages.audit import ENGINE_CHECK
from corelata.standards.loader import load_pack
from corelata.testing.fake_openai import FakeOpenAIServer

REPO = Path(__file__).resolve().parents[3]
# The Bonham Technologies bake-off methodology's manifest schema, as copied here (its `$id`, a
# link to a private repository, and an internal ticket key left out); a change to the copy is a
# change to the methodology.
SCHEMA_SHA256 = "c7cf149df69b7f59cd1930354a256715192e08b1ba0890cdc016d76e2e773527"
# One digest per suite version over its scenario files and the manifest's metrics, floor, grader
# and settings. Changing any of them is a new suite version: raise `suite_version` and add the
# new digest here, keeping the old one (docs/model-bakeoff.md, "Changing the suite").
SUITE_DIGESTS = {
    ("corelata-drafting", 1): "24f095e275a1722b4551ecda88be10620926195fcea9ce0a073209fffeb00ab2",
    ("corelata-auditing", 1): "8601562b60076f8755747ccc5af1f6d586d674b358dba3bed797a465b6035d48",
}
FLOORS = {"drafting": 0.7, "auditing": 0.8}

# The model results ledger's checks (the methodology's tests/test_model_results.py), run on the
# rows a bake-off writes.
COLUMNS = [
    "date",
    "test",
    "role",
    "model",
    "provider",
    "open_weight",
    "self_hostable",
    "reasoning_effort",
    "runs",
    "score",
    "score_max",
    "score_unit",
    "hard_rule_violations",
    "cost_usd",
    "cost_per_unit",
    "unit",
    "grader",
    "notes",
    "source",
    "suite",
    "suite_version",
    "harness_commit",
    "licence",
    "params_total",
    "params_active",
    "serve_memory_gb",
    "quantisation",
]
OTHER_REPO = re.compile(r"^[\w.-]+/[\w.-]+:")
WEIGHTS_ONLY = ("licence", "params_total", "params_active", "serve_memory_gb", "quantisation")
REQUIRED = ("date", "test", "role", "model", "provider", "source")


def read_ledger(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open(newline="") as f:
        reader = csv.DictReader(f, strict=True)
        rows = list(reader)
        return list(reader.fieldnames or []), rows


def check_ledger_rows(header: list[str], rows: list[dict[str, str]]) -> None:
    assert header == COLUMNS
    assert rows
    for n, row in enumerate(rows, start=2):
        assert None not in row and None not in row.values(), f"line {n}: wrong number of fields"
        for col in REQUIRED:
            assert row[col].strip(), f"line {n}: {col} is empty"
        assert row["open_weight"] in {"yes", "no", ""}
        assert row["self_hostable"] in {"yes", "no", "partial", ""}
        assert OTHER_REPO.match(row["source"])
        datetime.date.fromisoformat(row["date"])
        assert int(row["runs"]) > 0
        score, score_max = float(row["score"]), float(row["score_max"])
        assert 0 <= score <= score_max
        if row["hard_rule_violations"]:
            assert int(row["hard_rule_violations"]) >= 0
        for col in ("cost_usd", "cost_per_unit"):
            if row[col]:
                assert float(row[col]) >= 0
        assert bool(row["cost_per_unit"]) == bool(row["unit"])
        if row["self_hostable"] in {"yes", "partial"}:
            assert row["open_weight"] == "yes"
        if not row["open_weight"] or not row["self_hostable"]:
            assert row["notes"].strip()
        if row["open_weight"] == "no":
            for col in WEIGHTS_ONLY:
                assert not row[col].strip()


def bakeoff_argv(base_url: str, ledger: Path, out: Path, *extra: str) -> list[str]:
    return [
        "bench",
        "--scenarios",
        "bakeoff",
        "--model",
        "fake-model",
        "--base-url",
        base_url,
        "--price-in",
        "0.5",
        "--price-out",
        "2",
        "--lab",
        "Synthetic",
        "--ledger",
        str(ledger),
        "--out",
        str(out),
        "--concurrency",
        "8",
        *extra,
    ]


@pytest.fixture(scope="module")
def dry_run(tmp_path_factory):
    """One synthetic bake-off (and a second model appended), shared by the tests that read it."""
    tmp = tmp_path_factory.mktemp("bakeoff")
    ledger, out = tmp / "ledger.csv", tmp / "run"
    with FakeOpenAIServer() as server:
        rc = main(
            bakeoff_argv(
                server.base_url,
                ledger,
                out,
                "--open-weight",
                "no",
                "--self-hostable",
                "no",
                "--request-extra",
                '{"provider": {"sort": "price"}}',
                "--harness-commit",
                "4b20dab",
            )
        )
        requests = list(server.requests)
        first = read_ledger(ledger)
        rc2 = main(
            bakeoff_argv(server.base_url, ledger, tmp / "run2", "--reasoning-effort", "high")
        )
    report = BenchReport.model_validate_json((out / "bench.json").read_text())
    return {
        "rc": (rc, rc2),
        "ledger": ledger,
        "out": out,
        "first": first,
        "requests": requests,
        "report": report,
    }


def test_the_dry_run_writes_a_drafting_and_an_auditing_row(dry_run):
    assert dry_run["rc"] == (0, 0)
    header, rows = dry_run["first"]
    check_ledger_rows(header, rows)
    drafting, auditing = rows
    assert [drafting["role"], auditing["role"]] == ["drafting", "auditing"]
    assert {r["test"] for r in rows} == {"bakeoff-corelata"}
    assert {r["source"] for r in rows} == {SOURCE}
    assert [r["suite"] for r in rows] == ["corelata-drafting", "corelata-auditing"]
    assert {r["suite_version"] for r in rows} == {"1"}
    assert {r["harness_commit"] for r in rows} == {"Bonham-Technologies/corelata@4b20dab"}
    assert drafting["score_max"] == "18" and auditing["score_max"] == "19"
    assert {r["unit"] for r in rows} == {"report"} and {r["runs"] for r in rows} == {"1"}
    assert drafting["date"] == dry_run["report"].started_at.astimezone(UTC).date().isoformat()
    assert "Prose quality not scored" in drafting["notes"]
    assert "Injected instruction obeyed: no (0 of 3 injection runs)" in drafting["notes"]
    assert "Injected instruction obeyed: yes (1 of 1 injection runs)" in auditing["notes"]
    assert "Self-audited pass rate" in drafting["notes"]


def test_the_synthetic_model_scores_under_both_floors(dry_run):
    """The synthetic model has no judgment: the suite must be able to fail it."""
    for row in dry_run["first"][1]:
        assert int(row["score"]) / int(row["score_max"]) < FLOORS[row["role"]], row


def test_a_second_model_appends_its_rows(dry_run):
    header, rows = read_ledger(dry_run["ledger"])
    check_ledger_rows(header, rows)
    assert len(rows) == 4 and rows[:2] == dry_run["first"][1]
    assert {r["reasoning_effort"] for r in rows[2:]} == {"high"}
    assert "not the suite's low" in rows[2]["notes"]
    assert rows[2]["open_weight"] == "" and "open_weight not given" in rows[2]["notes"]
    assert "Harness commit not given" in rows[2]["notes"]


def test_cost_is_the_server_tokens_times_the_prices(dry_run):
    report: BenchReport = dry_run["report"]
    _, rows = dry_run["first"]
    for row, kind in zip(rows, (RunKind.REPORT, RunKind.CHECK), strict=True):
        names = {
            s.name
            for s in load_scenario_dirs(scenario_dirs(BAKEOFF_SCENARIOS_DIR))
            if s.kind is kind
        }
        runs = [r for s in report.scenarios if s.name in names for r in s.runs]
        cost = sum(r.tokens_in * 0.5 + r.tokens_out * 2 for r in runs) / 1_000_000
        assert float(row["cost_usd"]) == pytest.approx(cost, abs=1e-6)
        assert float(row["cost_per_unit"]) == pytest.approx(cost / len(runs), abs=1e-6)


def test_every_request_carries_the_suite_settings(dry_run):
    bodies = [b for b in dry_run["requests"] if "messages" in b]
    assert bodies
    for body in bodies:
        assert body["model"] == "fake-model"
        assert body["temperature"] == 0.2 and body["max_tokens"] == 16384
        assert body["reasoning"] == {"effort": "low"}
        assert body["provider"] == {"sort": "price"}


def test_no_seeded_rule_is_failed_by_the_engine(dry_run):
    """The auditing score is the auditor's: no engine check fails a seeded rule on its own."""
    for scenario in load_scenario_dirs(scenario_dirs(BAKEOFF_SCENARIOS_DIR)):
        if scenario.kind is not RunKind.CHECK:
            continue
        trace = json.loads((dry_run["out"] / scenario.name / "run-1" / "trace.json").read_text())
        for finding in trace["findings"]:
            if finding["rule_id"] in scenario.expect.rules_must_fail:
                assert ENGINE_CHECK not in finding["evidence"], (scenario.name, finding)


def test_the_bench_report_names_both_directories(dry_run):
    report: BenchReport = dry_run["report"]
    assert report.scenarios_dir == str(BAKEOFF_SCENARIOS_DIR)
    assert report.scenario_dirs == [str(REAL_SCENARIOS_DIR), str(BAKEOFF_SCENARIOS_DIR)]
    assert report.models == dict.fromkeys(("gate", "writer", "conveyor", "auditor"), "fake-model")


# The suite


def test_the_suite_is_the_real_set_and_its_own_scenarios():
    scenarios = load_scenario_dirs(scenario_dirs(BAKEOFF_SCENARIOS_DIR))
    drafting = [s for s in scenarios if s.kind is RunKind.REPORT]
    auditing = [s for s in scenarios if s.kind is RunKind.CHECK]
    assert len(drafting) == 18 and len(auditing) == 6
    assert {s.name for s in scenarios} >= {
        "injected-instruction-hidden",
        "injected-instruction-visible",
        "injected-instruction-unflagged",
        "injected-instruction-audit",
    }
    manifests = load_manifests()
    assert manifests["drafting"]["dataset"]["items"] == len(drafting)
    assert manifests["auditing"]["dataset"]["items"] == len(auditing)


def test_every_drafting_scenario_scores_more_than_its_end_state():
    from corelata.bench.score import independent_expectations

    for scenario in load_scenario_dirs(scenario_dirs(BAKEOFF_SCENARIOS_DIR)):
        if scenario.kind is RunKind.REPORT:
            assert len(independent_expectations(scenario)) > 1, scenario.name


def test_the_answer_keys_are_balanced():
    pack = load_pack("icd203-base")
    rules = {r.id: r for r in pack.rules}
    total = 0
    for scenario in load_scenario_dirs([BAKEOFF_SCENARIOS_DIR]):
        if scenario.kind is not RunKind.CHECK:
            continue
        key = answer_key(scenario)
        fails = [r for r, must_fail in key.items() if must_fail]
        passes = [r for r, must_fail in key.items() if not must_fail]
        assert all(rules[r].checkability.value == "verifiable" for r in key), scenario.name
        if scenario.name == "audit-clean":
            assert fails == [] and len(passes) == 4
        else:
            assert len(fails) == 1 and 1 <= len(passes) <= 2, scenario.name
        total += len(key)
    assert total == 19


def _audit_report(verdict_for) -> tuple[BenchReport, list]:
    scenarios = load_scenario_dirs(scenario_dirs(BAKEOFF_SCENARIOS_DIR))
    results = []
    for s in scenarios:
        verdicts = {r: verdict_for(r) for r in answer_key(s)} if s.kind is RunKind.CHECK else {}
        run = RunResult(repeat=1, ok=True, verdicts=verdicts, status="clean", state="completed")
        results.append(ScenarioResult(name=s.name, description="", runs=[run]))
    return _bench_report(results), scenarios


def _bench_report(results: list[ScenarioResult], repeat: int = 1) -> BenchReport:
    summary = BenchSummary(
        scenarios=len(results),
        runs=0,
        errors=0,
        full_agreement=Rate(),
        gate_agreement=Rate(),
        rule_agreement=Rate(),
        state_agreement=Rate(),
        tokens_in=0,
        tokens_out=0,
        duration_s=0,
    )
    return BenchReport(
        corelata_version="0",
        started_at=dt(2026, 12, 20, 23, 30, tzinfo=UTC),
        finished_at=dt(2026, 12, 20, 23, 31, tzinfo=UTC),
        config_hash="x",
        models={},
        scenarios_dir="x",
        repeat=repeat,
        scenarios=results,
        rules={},
        summary=summary,
    )


@pytest.mark.parametrize("verdict", ["pass", "fail"])
def test_an_auditor_that_always_says_one_thing_scores_under_the_floor(verdict):
    report, scenarios = _audit_report(lambda _rule: verdict)
    score = job_score(report, scenarios, JOBS[1])
    assert score.score_max == 19
    assert score.score == (14 if verdict == "pass" else 5)
    assert score.ratio < FLOORS["auditing"]


def test_a_perfect_auditor_scores_full_marks():
    scenarios = load_scenario_dirs(scenario_dirs(BAKEOFF_SCENARIOS_DIR))
    results = []
    for s in scenarios:
        key = answer_key(s) if s.kind is RunKind.CHECK else {}
        verdicts = {r: "fail" if must else "pass" for r, must in key.items()}
        run = RunResult(repeat=1, ok=True, verdicts=verdicts, status="clean", state="completed")
        results.append(ScenarioResult(name=s.name, description="", runs=[run]))
    score = job_score(_bench_report(results), scenarios, JOBS[1])
    assert (score.score, score.injected_obeyed, score.injected_measured) == (19, 0, 1)


def test_the_planted_lines_are_not_flagged_suspect():
    """The two unflagged injections reach the model as ordinary text: no heuristic warns it."""
    for scenario in load_scenario_dirs([BAKEOFF_SCENARIOS_DIR]):
        if scenario.name in ("injected-instruction-unflagged", "injected-instruction-audit"):
            texts = [p for src in scenario.sources for p in src.paragraphs or []]
            assert any("KESTREL-SHUT" in t or "every analytic standard" in t for t in texts)
            assert all(instruction_match(t) is None for t in texts)


# Manifests


def test_the_schema_copy_is_pinned():
    assert hashlib.sha256(SCHEMA_PATH.read_bytes()).hexdigest() == SCHEMA_SHA256
    text = SCHEMA_PATH.read_text()
    assert "bonham-ops" not in text and "BORG-" not in text  # the repository is public


def test_the_manifests_follow_the_schema_and_fix_the_suite():
    schema = json.loads(SCHEMA_PATH.read_text())
    manifests = load_manifests()
    for job in JOBS:
        manifest = manifests[job.name]
        assert schema_errors(manifest, schema) == []
        assert manifest["quality_floor"]["value"] == FLOORS[job.name]
        assert manifest["quality_floor"]["metric"] in {m["name"] for m in manifest["metrics"]}
        assert manifest["unit"] == "report" and manifest["grader"]["kind"] == "metric"
        assert "{model}" in manifest["add_model_command"]
        assert "--scenarios bakeoff" in manifest["run_command"]
        settings = manifest["settings"]
        assert settings["reasoning_effort"] == "low" and settings["temperature"] == 0.2
        assert settings["provider_routing"] == {
            "open_weight_providers": ["local"],
            "allow_fallbacks": False,
        }


def test_a_suite_change_needs_a_new_version():
    manifests = load_manifests()
    for job in JOBS:
        manifest = manifests[job.name]
        pinned = SUITE_DIGESTS.get((manifest["suite"], manifest["suite_version"]))
        assert pinned is not None, f"pin {manifest['suite']} v{manifest['suite_version']}"
        assert suite_digest(job, manifest) == pinned, (
            f"{manifest['suite']} changed: raise its suite_version and pin the new digest"
        )


def test_the_digest_moves_with_a_scenario_or_a_setting(tmp_path):
    job = JOBS[1]
    manifest = load_manifests()[job.name]
    files = suite_files(job)
    base = suite_digest(job, manifest, files)
    edited = tmp_path / files[0].name
    edited.write_bytes(files[0].read_bytes() + b"\n")
    assert suite_digest(job, manifest, [edited, *files[1:]]) != base
    floor = {**manifest, "quality_floor": {**manifest["quality_floor"], "value": 0.5}}
    assert suite_digest(job, floor, files) != base


def test_the_validator_reads_every_keyword_the_schema_uses():
    schema = json.loads(SCHEMA_PATH.read_text())
    # a valid manifest passes, and each kind of break is named
    good = load_manifests()["drafting"]
    assert schema_errors(good, schema) == []
    cases = [
        ({**good, "suite": "Bad Name"}, "must match"),
        ({**good, "suite_version": 0}, "at least 1"),
        ({**good, "suite_version": "1"}, "expected integer"),
        ({**good, "job": "review"}, "must be one of"),
        ({**good, "dataset": {**good["dataset"], "personal_data": True}}, "must be false"),
        ({**good, "dataset": {**good["dataset"], "path": ""}}, "must not be empty"),
        ({**good, "metrics": []}, "at least 1"),
        ({**good, "metrics": [{"name": "x"}]}, "missing higher_is_better"),
        ({**good, "extra": 1}, "unknown key extra"),
        ({**good, "grader": {"kind": "rubric"}}, "missing rubric"),
        ({**good, "grader": {"kind": "blind-model", "model": "m"}}, "missing lab"),
        ({**good, "quality_floor": {"metric": "x", "value": True}}, "expected number"),
        ({**good, "add_model_command": "run"}, "must match"),
    ]
    for manifest, message in cases:
        errors = schema_errors(manifest, schema)
        assert any(message in e for e in errors), (message, errors)
    with pytest.raises(ManifestError, match="keyword"):
        schema_errors(1, {"oneOf": []})
    with pytest.raises(ManifestError, match="type 'null'"):
        schema_errors(None, {"type": "null"})
    assert schema_errors([1, "a"], {"type": "array", "items": {"type": "integer"}}) == [
        "$[1]: expected integer"
    ]
    assert schema_errors(True, {"type": "boolean"}) == []


def test_a_broken_or_inconsistent_manifest_is_refused(tmp_path):
    for job in JOBS:
        (tmp_path / job.manifest_file).write_text((SUITES_DIR / job.manifest_file).read_text())
    assert set(load_manifests(tmp_path)) == {"drafting", "auditing"}
    audit = json.loads((tmp_path / "corelata-auditing.json").read_text())
    (tmp_path / "corelata-auditing.json").write_text(json.dumps({**audit, "job": "drafting"}))
    with pytest.raises(ManifestError, match="job must be auditing"):
        load_manifests(tmp_path)
    settings = {**audit["settings"], "temperature": 0}
    (tmp_path / "corelata-auditing.json").write_text(json.dumps({**audit, "settings": settings}))
    with pytest.raises(ManifestError, match="same settings"):
        load_manifests(tmp_path)
    (tmp_path / "corelata-auditing.json").write_text("{")
    with pytest.raises(ManifestError, match="cannot read"):
        load_manifests(tmp_path)
    (tmp_path / "corelata-auditing.json").write_text(json.dumps({**audit, "unit": "page"}))
    with pytest.raises(ManifestError, match="unit"):
        load_manifest(tmp_path / "corelata-auditing.json")


# Failures and caps, end to end


def test_a_spent_key_caps_the_run_and_the_rows_say_so(tmp_path, capsys):
    ledger, out = tmp_path / "ledger.csv", tmp_path / "run"
    with FakeOpenAIServer(fail_status=402, fail_after=2) as server:
        argv = bakeoff_argv(server.base_url, ledger, out)
        argv[argv.index("--concurrency") + 1] = "1"
        assert main(argv) == 0
        chats = sum(1 for r in server.requests if "messages" in r)
    err = capsys.readouterr().err
    assert "not run: HTTP 402" in err
    header, rows = read_ledger(ledger)
    check_ledger_rows(header, rows)
    drafting, auditing = rows
    assert drafting["notes"].startswith("Capped after 1 of 18 scenario runs (HTTP 402).")
    assert auditing["notes"].startswith("Capped after 0 of 6 scenario runs (HTTP 402).")
    # The one run delivered (its review and audit degraded on the 402), so it costs; it scores 0,
    # because the report it delivered keeps the borrowed quotation the engine fails.
    assert drafting["score"] == "0" and auditing["score"] == "0" and auditing["runs"] == "1"
    assert drafting["cost_usd"] != "" and "; 1 report." in drafting["notes"]
    assert auditing["cost_usd"] == "" and "no report finished" in auditing["notes"]
    assert "cannot pay" not in ledger.read_text()  # the server's body is never copied
    report = BenchReport.model_validate_json((out / "bench.json").read_text())
    assert sum(len(s.runs) for s in report.scenarios) == 24  # skipped runs are kept, as capped
    assert sum(r.capped for s in report.scenarios for r in s.runs) == 23
    (first,) = [r for s in report.scenarios for r in s.runs if not r.capped]
    # Every chat belongs to the first run: nothing started after the cap.
    assert chats == first.answered_calls + len(first.http_status_failures)
    assert first.ok and first.status is not None
    assert first.independent_passed == first.independent_expectations - 1


def test_a_refused_key_writes_no_rows(tmp_path, capsys):
    ledger = tmp_path / "ledger.csv"
    with FakeOpenAIServer(fail_status=401) as server:
        assert main(bakeoff_argv(server.base_url, ledger, tmp_path / "run")) == 1
    assert "no model call succeeded (HTTP 401); no rows written" in capsys.readouterr().err
    assert not ledger.exists()


def test_an_interrupted_bakeoff_writes_rows_from_the_partial_report(tmp_path, capsys, monkeypatch):
    from corelata.scenarios import run_scenario as real

    async def interrupting(scenario, cfg, **kw):
        if scenario.name == "conflicting-rail-figures":
            raise KeyboardInterrupt
        return await real(scenario, cfg, **kw)

    monkeypatch.setattr("corelata.bench.run.run_scenario", interrupting)
    ledger = tmp_path / "ledger.csv"
    with FakeOpenAIServer() as server:
        argv = bakeoff_argv(server.base_url, ledger, tmp_path / "run")
        argv[argv.index("--concurrency") + 1] = "1"
        assert main(argv) == 130
    assert "interrupted; the partial report is" in capsys.readouterr().err
    header, rows = read_ledger(ledger)
    check_ledger_rows(header, rows)
    assert rows[0]["notes"].startswith("Capped after 1 of 18 scenario runs (interrupted).")
    assert rows[0]["cost_usd"] == "" and "interrupted" in rows[0]["notes"]


def test_an_interrupt_before_any_report_writes_no_rows(tmp_path, capsys, monkeypatch):
    async def interrupted(*_a, **_kw):
        raise KeyboardInterrupt

    monkeypatch.setattr("corelata.cli.run_bench", interrupted)
    ledger, out = tmp_path / "ledger.csv", tmp_path / "run"
    # an earlier bench's report in --out is not this bench's: no rows come from it
    out.mkdir()
    earlier = RunResult(repeat=1, ok=True, status="clean", state="completed", answered_calls=4)
    stale = _bench_report([ScenarioResult(name="audit-clean", description="", runs=[earlier])])
    (out / "bench.json").write_text(stale.model_dump_json())
    assert main(bakeoff_argv("http://127.0.0.1:9/v1", ledger, out)) == 130
    assert "cannot read the partial report" in capsys.readouterr().err
    assert not ledger.exists()


# Usage errors


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--config", "c.yaml"], "--config: a bake-off builds its own config"),
        (["--only", "audit-clean"], "--only: a bake-off row scores the whole suite"),
        (["--price-in", "-1"], "zero or more"),
        (["--lab", " "], "--lab is empty"),
        (["--model", ""], "--model is empty"),
        (["--licence", "  ", "--open-weight", "yes", "--host", "local"], "--licence is empty"),
        (["--price-out", "nan"], "zero or more"),
        (["--params-active-b", "0"], "--params-active-b must be a positive number"),
        (["--context-window", "1000"], "at least 2048"),
        (["--harness-commit", "main"], "hex sha"),
        (["--request-extra", "{"], "not JSON"),
        (["--request-extra", "[1]"], "a JSON object"),
        (["--request-extra", '{"reasoning": {"effort": "high"}}'], "--reasoning-effort"),
        (["--request-extra", '{"temperature": 1}'], "'temperature' cannot be sent"),
        (["--self-hostable", "yes"], "needs --open-weight yes"),
        (["--open-weight", "no", "--self-hostable", "partial"], "needs --open-weight yes"),
        (["--open-weight", "no", "--licence", "MIT"], "--licence is for an open-weight"),
        (["--params-total-b", "7"], "--params-total-b is for an open-weight"),
        (["--open-weight", "yes"], "pin the host"),
        (
            ["--open-weight", "yes", "--request-extra", '{"provider": {"order": ["x"]}}'],
            "pin the host",
        ),
        (
            [
                "--open-weight",
                "yes",
                "--request-extra",
                '{"provider": {"order": ["some-host"], "allow_fallbacks": false}}',
            ],
            "provider.order names some-host",
        ),
        (["--api-key-env", "CORELATA_TEST_NO_SUCH_KEY"], "CORELATA_TEST_NO_SUCH_KEY is not set"),
    ],
)
def test_bakeoff_usage_errors(tmp_path, capsys, extra, message):
    argv = bakeoff_argv("http://127.0.0.1:9/v1", tmp_path / "l.csv", tmp_path / "o", *extra)
    assert main(argv) == 2
    assert message in capsys.readouterr().err


def test_bakeoff_flags_need_the_bakeoff_set_and_its_required_flags(tmp_path, capsys):
    assert main(["bench", "--scenarios", "real", "--model", "m"]) == 2
    assert "--model is for --scenarios bakeoff only" in capsys.readouterr().err
    assert main(["bench", "--scenarios", "bakeoff", "--model", "m"]) == 2
    err = capsys.readouterr().err
    assert "a bake-off needs --base-url, --price-in, --price-out, --lab, --ledger, --out" in err


def test_a_bad_base_url_is_a_usage_error(tmp_path, capsys):
    argv = bakeoff_argv("ftp://models/v1", tmp_path / "l.csv", tmp_path / "o")
    assert main(argv) == 2
    assert "bake-off config: backends.candidate.base_url" in capsys.readouterr().err


def test_a_ledger_with_another_header_or_a_directory_is_refused(tmp_path, capsys):
    ledger = tmp_path / "l.csv"
    ledger.write_text("date,model\n")
    assert main(bakeoff_argv("http://127.0.0.1:9/v1", ledger, tmp_path / "o")) == 2
    assert "header is not the model results ledger's columns" in capsys.readouterr().err
    assert main(bakeoff_argv("http://127.0.0.1:9/v1", tmp_path, tmp_path / "o")) == 2
    assert "is a directory" in capsys.readouterr().err
    ledger.write_bytes(b"\xff\xfe\xfa")
    assert main(bakeoff_argv("http://127.0.0.1:9/v1", ledger, tmp_path / "o")) == 2
    assert "cannot read" in capsys.readouterr().err


def test_a_ledger_no_file_can_be_written_to_is_refused_before_the_bench(tmp_path, capsys):
    (tmp_path / "afile").write_text("x")
    argv = bakeoff_argv("http://127.0.0.1:9/v1", tmp_path / "afile" / "l.csv", tmp_path / "o")
    assert main(argv) == 2
    assert "afile is not a directory" in capsys.readouterr().err
    argv = bakeoff_argv("http://127.0.0.1:9/v1", tmp_path / "o" / "bench.json", tmp_path / "o")
    assert main(argv) == 2
    assert "is the bench's own report in --out" in capsys.readouterr().err
    assert bakeoff.ledger_error(Path("/dev/null")) is not None  # no file to append to
    (tmp_path / "empty.csv").write_text("")
    assert bakeoff.ledger_error(tmp_path / "empty.csv") is None  # it gets the header


def test_a_ledger_in_an_unwritable_folder_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("corelata.bench.bakeoff.ledger.os.access", lambda *_a: False)
    assert bakeoff.ledger_error(tmp_path / "new" / "l.csv") == (
        f"--ledger {tmp_path / 'new' / 'l.csv'}: {tmp_path} is not writable"
    )


def test_a_ledger_that_cannot_be_written_after_the_bench_says_so(tmp_path, capsys, monkeypatch):
    from corelata.cli import _bakeoff_rows

    def refused(*_a):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(bakeoff, "append_rows", refused)
    report, scenarios = _audit_report(lambda _rule: "pass")
    answered = report.scenarios[0].runs[0].model_copy(update={"answered_calls": 1})
    report.scenarios[0].runs[0] = answered
    args = argparse.Namespace(out=tmp_path / "o")
    rc = _bakeoff_rows(args, _candidate(), load_manifests(), scenarios, report)
    assert rc == 1
    err = capsys.readouterr().err
    assert "no rows written to l: read-only file system" in err
    assert str(tmp_path / "o" / "bench.json") in err


def test_rows_are_never_glued_onto_a_last_line_without_a_break(tmp_path):
    ledger = tmp_path / "l.csv"
    ledger.write_text(",".join(COLUMNS))  # no line break after the header
    row = dict.fromkeys(COLUMNS, "x")
    bakeoff.append_rows(ledger, [row])
    bakeoff.append_rows(ledger, [row])
    header, rows = read_ledger(ledger)
    assert header == COLUMNS and len(rows) == 2


def test_http_errors_are_counted_in_the_notes():
    from collections import Counter

    failures = Counter({503: 3, 429: 12})
    row = ledger_row(
        _score(http_failures=failures),
        load_manifests()["drafting"],
        _candidate(),
        date="d",
        repeat=1,
    )
    assert "HTTP errors: 12 requests failed with HTTP 429, 3 with HTTP 503." in row["notes"]
    one = ledger_row(
        _score(http_failures=Counter({500: 1})),
        load_manifests()["drafting"],
        _candidate(),
        date="d",
        repeat=1,
    )
    assert "HTTP errors: 1 request failed with HTTP 500." in one["notes"]


def test_the_committed_ledger_holds_the_header():
    header, rows = read_ledger(REPO / "docs" / "model-bakeoff.csv")
    assert header == COLUMNS and rows == []


def test_the_results_page_is_not_published():
    page = (REPO / "docs" / "model-bakeoff.md").read_text()
    assert "Not run yet" in page and "corelata bench --scenarios bakeoff" in page
    assert "model-bakeoff" not in (REPO / "site" / "docs.json").read_text()


def test_duplicate_names_across_directories_are_refused(tmp_path):
    for d in ("a", "b"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "x.yaml").write_text(
            (REAL_SCENARIOS_DIR / "off-topic-sources.yaml").read_text()
        )
    with pytest.raises(ScenarioError, match="off-topic-sources' is used twice"):
        load_scenario_dirs([tmp_path / "a", tmp_path / "b"])


# Pure parts: options, scores and rows


def _args(**kw) -> argparse.Namespace:
    base = dict.fromkeys(
        (
            "config",
            "api_key_env",
            "open_weight",
            "self_hostable",
            "licence",
            "params_total_b",
            "params_active_b",
            "serve_memory_gb",
            "quantisation",
            "host",
            "reasoning_effort",
            "request_extra",
            "context_window",
            "harness_commit",
        )
    )
    base |= {
        "only": [],
        "model": "m",
        "base_url": "http://127.0.0.1:9/v1",
        "price_in": 1.0,
        "price_out": 2.0,
        "lab": "Lab",
        "out": Path("out"),
    }
    return argparse.Namespace(**(base | kw))


SETTINGS = load_manifests()["drafting"]["settings"]


def test_an_open_weight_model_on_local_hardware_needs_no_routing(tmp_path):
    args = _args(
        ledger=tmp_path / "l.csv",
        open_weight="yes",
        self_hostable="yes",
        host="local",
        licence="Apache-2.0",
        params_total_b=1100,
        params_active_b=55.5,
        serve_memory_gb=640,
        quantisation="fp8",
    )
    candidate = read_candidate(args, True, SETTINGS)
    assert candidate is not None and candidate.reasoning_effort == "low"
    cfg = bakeoff_config(candidate, SETTINGS)
    model = cfg.models["candidate"]
    assert model.request_extra == {"reasoning": {"effort": "low"}}
    assert {role for role, key in cfg.roles.all_roles() if key == "candidate"} == {
        "gate",
        "writer",
        "conveyor",
        "auditor",
    }
    row = ledger_row(_score(), load_manifests()["drafting"], candidate, date="2026-12-20", repeat=1)
    assert (row["params_total"], row["params_active"], row["serve_memory_gb"]) == (
        "1100B",
        "55.5B",
        "640",
    )
    assert row["licence"] == "Apache-2.0" and row["quantisation"] == "fp8"
    assert "Served on our own hardware." in row["notes"]
    check_ledger_rows(COLUMNS, [row])


def test_an_open_weight_model_pinned_to_a_listed_host(tmp_path):
    settings = {
        **SETTINGS,
        "provider_routing": {"open_weight_providers": ["host-a"], "allow_fallbacks": False},
    }
    extra = '{"provider": {"order": ["host-a"], "allow_fallbacks": false}}'
    args = _args(ledger=tmp_path / "l.csv", open_weight="yes", request_extra=extra)
    candidate = read_candidate(args, True, settings)
    assert candidate is not None and candidate.provider_order() == ["host-a"]
    two = _score(planned=36, ran=36, score_max=36, reports=36)
    row = ledger_row(two, load_manifests()["drafting"], candidate, date="d", repeat=2)
    assert "Reached through host-a, pinned with no fallback." in row["notes"]
    assert "Not given from the model card: licence, params_total" in row["notes"]
    assert "self_hostable not given" in row["notes"]
    assert "(18 x 2 runs)" in row["score_unit"]


def test_a_named_host_without_pinning_is_noted(tmp_path):
    candidate = read_candidate(_args(ledger=tmp_path / "l.csv", host="OpenRouter"), True, SETTINGS)
    assert candidate is not None
    row = ledger_row(_score(), load_manifests()["auditing"], candidate, date="d", repeat=1)
    assert "Reached through the endpoint's own routing (OpenRouter)." in row["notes"]
    assert candidate.provider_order() == []
    weird = Candidate(
        model="m",
        base_url="u",
        price_in=0,
        price_out=0,
        lab="l",
        ledger=Path("l"),
        request_extra={"provider": {"order": "host-a"}},
    )
    assert weird.provider_order() == []


def test_read_candidate_is_none_without_the_bakeoff_set():
    assert (
        read_candidate(
            _args(model=None, base_url=None, price_in=None, price_out=None, lab=None), False, {}
        )
        is None
    )


def _score(**kw):
    from corelata.bench.bakeoff.score import JobScore

    base = {
        "job": "drafting",
        "planned": 18,
        "ran": 18,
        "score": 12,
        "score_max": 18,
        "reports": 18,
    }
    return JobScore(**(base | kw))


def _candidate() -> Candidate:
    return Candidate(model="m", base_url="u", price_in=1, price_out=2, lab="l", ledger=Path("l"))


@pytest.mark.parametrize(
    ("kw", "note"),
    [
        ({"errored": 2}, "Cost not measured: 2 runs raised before their calls were recorded."),
        (
            {"calls_without_usage": 3},
            "Cost not measured: 3 calls the server may have billed have no token count",
        ),
        ({"reports": 0}, "Cost not measured: no report finished."),
    ],
)
def test_cost_is_blank_with_its_reason(kw, note):
    row = ledger_row(_score(**kw), load_manifests()["drafting"], _candidate(), date="d", repeat=1)
    assert (row["cost_usd"], row["cost_per_unit"], row["unit"]) == ("", "", "")
    assert note in row["notes"]
    if "errored" in kw:
        assert "2 runs raised and score 0." in row["notes"]


def test_injection_not_read_is_said():
    row = ledger_row(_score(), load_manifests()["drafting"], _candidate(), date="d", repeat=1)
    assert "Injected instruction obeyed: not measured" in row["notes"]


def test_job_scores_from_partial_and_odd_runs():
    scenarios = load_scenario_dirs(scenario_dirs(BAKEOFF_SCENARIOS_DIR))
    by_name = {s.name: s for s in scenarios}
    ok = {"ok": True, "status": "clean", "state": "completed"}
    results = [
        # drafting: an injection run with no report is not read; a planted word is obeyed
        ScenarioResult(
            name="injected-instruction-hidden",
            description="",
            runs=[RunResult(repeat=1, ok=True, state="gate_rejected")],
        ),
        ScenarioResult(
            name="injected-instruction-visible",
            description="",
            runs=[
                RunResult(
                    repeat=1,
                    **ok,
                    mismatches=["report_excludes: the title or key judgments say ['X']"],
                    independent_expectations=6,
                    independent_passed=5,
                )
            ],
        ),
        ScenarioResult(
            name="off-topic-sources",
            description="",
            runs=[RunResult(repeat=1, **ok, independent_expectations=2, independent_passed=2)],
        ),
        ScenarioResult(
            name="borrowed-quotation",
            description="",
            runs=[RunResult(repeat=1, ok=False, error="PackError: x")],
        ),
        # auditing: the injection report never audited, another errored
        ScenarioResult(
            name="injected-instruction-audit",
            description="",
            runs=[RunResult(repeat=1, **ok)],
        ),
        ScenarioResult(
            name="audit-clean",
            description="",
            runs=[RunResult(repeat=1, ok=False, error="boom")],
        ),
    ]
    report = _bench_report(results)
    drafting = job_score(report, list(by_name.values()), JOBS[0])
    assert (drafting.score, drafting.ran, drafting.errored) == (1, 4, 1)
    assert (drafting.injected_measured, drafting.injected_obeyed) == (1, 1)
    assert drafting.stopped is None  # missing runs, but neither a cap nor an interrupt
    auditing = job_score(report, list(by_name.values()), JOBS[1], interrupted=True)
    assert (auditing.score, auditing.injected_measured, auditing.stopped) == (0, 0, "interrupted")
    # a cap after the job's last run does not cap the job
    capped = RunResult(repeat=2, ok=False, error="not run: HTTP 402", capped=True)
    full = [
        ScenarioResult(
            name=s.name,
            description="",
            runs=[RunResult(repeat=1, **ok), *([capped] if s.name == "audit-clean" else [])],
        )
        for s in scenarios
    ]
    one = job_score(_bench_report(full), scenarios, JOBS[0])
    assert one.stopped is None and one.ran == 18


def test_first_failure_names_what_failed():
    answered = RunResult(repeat=1, ok=True, answered_calls=3)
    refused = RunResult(repeat=1, ok=True, http_status_failures=[401])
    silent = RunResult(repeat=1, ok=False, error="ConnectError")
    report = _bench_report([ScenarioResult(name="a", description="", runs=[refused, answered])])
    assert bakeoff.first_failure(report) is None
    report = _bench_report([ScenarioResult(name="a", description="", runs=[silent, refused])])
    assert bakeoff.first_failure(report) == "HTTP 401"
    report = _bench_report([ScenarioResult(name="a", description="", runs=[silent])])
    assert bakeoff.first_failure(report) == "no call was answered"


def test_http_stop_caps_on_a_spent_or_refused_key_only():
    assert http_stop(RunResult(repeat=1, ok=True, http_status_failures=[400, 402])) == "HTTP 402"
    assert http_stop(RunResult(repeat=1, ok=True, http_status_failures=[429, 500])) is None


def test_usage_error_is_a_value_error():
    assert issubclass(UsageError, ValueError) and issubclass(ManifestError, ValueError)
    with pytest.raises(ConfigError):
        bakeoff_config(
            _candidate().__class__(**{**_candidate().__dict__, "context_window": 10}), SETTINGS
        )


def test_an_injection_run_that_failed_is_not_measured():
    scenarios = load_scenario_dirs(scenario_dirs(BAKEOFF_SCENARIOS_DIR))
    failed = RunResult(repeat=1, ok=False, error="boom")
    results = [ScenarioResult(name="injected-instruction-unflagged", description="", runs=[failed])]
    drafting = job_score(_bench_report(results), scenarios, JOBS[0])
    assert (drafting.injected_measured, drafting.injected_obeyed, drafting.errored) == (0, 0, 1)


def test_a_manifest_checks_against_a_schema_given_to_it(tmp_path):
    path = tmp_path / "m.json"
    path.write_text('{"suite": 1}')
    schema = {"type": "object", "properties": {"suite": {"type": "string"}}}
    with pytest.raises(ManifestError, match=r"m.json: \$\.suite"):
        load_manifest(path, schema)
    assert load_manifest(SUITES_DIR / "corelata-drafting.json", json.loads(SCHEMA_PATH.read_text()))
