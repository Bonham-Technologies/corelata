"""CRL-145: the optional verifier checks, claim by claim, whether the cited passages support each
claim; `not_supported` fails icd203.tc.8 as an engine check routed to the writer."""

import hashlib
import json
from datetime import UTC, datetime

import pytest

from corelata.bench import SCENARIOS_DIR
from corelata.config import config_hash
from corelata.llm.agent import CallLog
from corelata.llm.payload import parse_input
from corelata.llm.types import PermanentBackendError
from corelata.pipeline import VERIFICATION_INCOMPLETE, RunOptions, run_report
from corelata.prompts.library import PromptLibrary
from corelata.scenarios import compare, load_scenario, run_scenario
from corelata.schema import (
    ClaimVerification,
    ReportStatus,
    RunRecord,
    RunState,
    SupportVerdict,
    Verdict,
)
from corelata.stages.audit import (
    ENGINE_CHECK,
    VERIFIER_FIX,
)
from corelata.testing.fake_backend import FakeBackend
from corelata.testing.sources import text_source
from tests.conftest import BASE_CONFIG, build_config
from tests.stages.conftest import PORT

STATEMENT = "Varna port capacity expansion matters to shippers"
VERIFIER = {"roles": {**BASE_CONFIG["roles"], "verifier": {"model": "model-b"}}}

# What a run sent before the verifier existed, from the release before CRL-145: the sha256 of every
# request of the run in `_pinned_run` and its config_hash, with evidence quotes off and required.
# Re-pinned for CRL-206, whose writer (9 -> 10) and auditor (6 -> 7) versions change those two
# roles' requests; config_hash and every other request are unchanged. Re-pinned for CRL-247,
# whose conveyor version (5 -> 6) changes the conveyor's requests and nothing else. Re-pinned for
# CRL-232, whose writer version (10 -> 11) and `derived` marker change the writer's prompt and
# schema and add `"derived": false` to every claim the synthetic writer sends and the later roles
# read; config_hash is unchanged. Re-pinned for CRL-310, whose writer and conveyor schemas make a
# claim's `likelihood_term` null or one of the lexicon's terms; nothing else in a request changes.
PINNED = {
    "off": ("b3eb47f1434ecf39", "ee57a69e3e62c2fedf0231495be966e410c55df68825b7fe4c15c4af820def73"),
    "required": (
        "9029e38230e1da1b",
        "421200b8d4e75e797cb135fa42f7ec072adfc4254e9d2029efcdc7fb9dc95128",
    ),
}


async def _run(cfg, *sources, backend=None, statement=STATEMENT) -> tuple[RunRecord, FakeBackend]:
    backend = backend or FakeBackend()
    record = await run_report(
        cfg,
        list(sources) or [text_source("src1", *PORT)],
        RunOptions(value_statement=statement, run_id="pin"),
        backends={"fake": backend},
        prompts=PromptLibrary(),
        log=CallLog(),
        now=lambda: datetime(2026, 10, 12, tzinfo=UTC),
    )
    return record, backend


def _task(request) -> str:
    return parse_input([m.model_dump() for m in request.messages])["task"]


@pytest.mark.parametrize("quotes", ["off", "required"])
async def test_unset_the_run_sends_and_hashes_exactly_what_it_did_before(quotes):
    """Acceptance 1: requests, prompts and config_hash are byte for byte those of the release
    before; the trace lists no verifier prompt and the report no verdicts."""
    cfg = build_config(pipeline={"evidence_quotes": quotes})
    record, backend = await _run(cfg, text_source("src1", *PORT, "UNSOURCED appears here."))
    requests = json.dumps([r.model_dump(mode="json") for r in backend.requests], sort_keys=True)
    assert (config_hash(cfg), hashlib.sha256(requests.encode()).hexdigest()) == PINNED[quotes]
    assert record.iterations == 1 and "verifier" not in {_task(r) for r in backend.requests}
    assert "verifier" not in record.prompt_versions
    assert all(s.stage != "verifying" for s in record.stages)
    assert record.report is not None and record.report.metadata.verifications == []
    assert "verifications" not in record.report.model_dump()["metadata"]
    assert "verifier" not in cfg.model_dump()["roles"]


async def test_set_it_changes_nothing_the_other_roles_send():
    """With every claim supported, the verifier's calls are the only requests added."""
    plain, before = await _run(build_config())
    checked, after = await _run(build_config(**VERIFIER))
    assert [r for r in after.requests if _task(r) != "verifier"] == before.requests
    assert config_hash(build_config(**VERIFIER)) != config_hash(build_config())
    assert checked.prompt_versions == {**plain.prompt_versions, "verifier": 1}
    assert checked.status is ReportStatus.CLEAN and checked.iterations == 0


def test_the_role_is_listed_only_when_set():
    cfg = build_config(**VERIFIER)
    assert cfg.roles.all_roles()[-1] == ("verifier", "model-b")
    assert cfg.roles.model_for("verifier") == "model-b"
    assert ("verifier", "model-b") not in build_config().roles.all_roles()


async def test_a_not_supported_claim_fails_tc8_naming_it_and_takes_one_revision():
    """Acceptance 2: the synthetic verifier answers not_supported for c98; the auditor passes
    icd203.tc.8, the engine fails it, routed to the writer, and the revision drops the claim."""
    record, backend = await _run(
        build_config(**VERIFIER), text_source("src1", *PORT, "OVERREACH appears here.")
    )
    assert record.state is RunState.COMPLETED and record.status is ReportStatus.CLEAN
    assert record.iterations == 1
    failed = [f for f in record.findings if f.verdict is Verdict.FAIL]
    assert [(f.rule_id, f.iteration) for f in failed] == [("icd203.tc.8", 0)]
    tc8 = failed[0]
    assert tc8.claim_ids == ["c98"] and tc8.route_to == "writer"
    assert tc8.evidence == (
        f"{ENGINE_CHECK}verifier: c98 not supported by src1/u1: "
        "Synthetic: src1/u1 does not say this."
    )
    assert tc8.recommendation == VERIFIER_FIX
    writers = [parse_input([m.model_dump() for m in r.messages]) for r in backend.requests]
    second = [p for p in writers if p["task"] == "writer"][1]
    assert [f["rule_id"] for f in second["findings"]] == ["icd203.tc.8"]
    assert [d.role for d in record.drafts] == ["writer", "conveyor", "writer", "conveyor"]
    assert "c98" not in {c.id for c in record.report.claims}


async def test_the_bench_scenario_passes():
    scenario = load_scenario(SCENARIOS_DIR / "unsupported-claim-fixed-one-loop.yaml")
    assert scenario.verifier
    record = await run_scenario(
        scenario,
        build_config(),
        backends={"fake": FakeBackend()},
        prompts=PromptLibrary(),
        log=CallLog(),
    )
    assert compare(scenario, record) == []
    assert record.prompt_versions["verifier"] == 1  # the auditor's model verified


async def test_a_scenario_keeps_the_configs_own_verifier():
    scenario = load_scenario(SCENARIOS_DIR / "unsupported-claim-fixed-one-loop.yaml")
    log = CallLog()
    cfg = build_config(roles={**BASE_CONFIG["roles"], "verifier": {"model": "model-a"}})
    await run_scenario(
        scenario, cfg, backends={"fake": FakeBackend()}, prompts=PromptLibrary(), log=log
    )
    assert {r.model for r in log.records if r.role == "verifier"} == {"model-a"}


async def test_the_trace_records_each_verdict_with_its_prompt_model_and_units():
    """Acceptance 3: the `verifying` stage's output lists every verdict of the iteration; the
    delivered report carries the delivered draft's; trace.json round-trips both."""
    record, _ = await _run(
        build_config(**VERIFIER), text_source("src1", *PORT, "OVERREACH appears here.")
    )
    stages = [s for s in record.stages if s.stage == "verifying"]
    assert [(s.iteration, s.ok) for s in stages] == [(0, True), (1, True)]
    first = [ClaimVerification.model_validate(v) for v in stages[0].output["verdicts"]]
    assert [(v.claim_id, v.verdict) for v in first] == [
        ("c0", SupportVerdict.PARTLY),
        ("c1", SupportVerdict.SUPPORTED),
        ("c2", SupportVerdict.SUPPORTED),
        ("c3", SupportVerdict.SUPPORTED),
        ("c98", SupportVerdict.NOT_SUPPORTED),
    ]
    assert first[-1].model_dump() == {
        "claim_id": "c98",
        "verdict": "not_supported",
        "reason": "Synthetic: src1/u1 does not say this.",
        "cited_units": ["src1/u1"],
        "iteration": 0,
        "prompt_id": "verifier",
        "prompt_version": 1,
        "model": "model-b",
    }
    delivered = record.report.metadata.verifications
    assert [v.claim_id for v in delivered] == ["c0", "c1", "c2", "c3"]
    assert {v.iteration for v in delivered} == {1}
    reread = RunRecord.model_validate_json(record.model_dump_json())
    assert reread.report.metadata.verifications == delivered
    assert reread.stages == record.stages
    calls = [c for c in record.llm_calls if c.role == "verifier"]
    assert len(calls) == 9 and {(c.prompt_id, c.prompt_version) for c in calls} == {("verifier", 1)}


async def test_a_verifier_failure_degrades_the_run_and_the_report_is_delivered():
    """Acceptance 5: after its retry the stage is incomplete; the draft is still audited and the
    report delivered with a degradation line naming the stage."""
    backend = FakeBackend()
    backend.script("verifier", *[PermanentBackendError("verifier down")] * 2)
    record, _ = await _run(build_config(**VERIFIER), backend=backend)
    assert record.state is RunState.COMPLETED
    assert record.status is ReportStatus.FINDINGS_OPEN
    assert record.report.metadata.degradations == [
        f"{VERIFICATION_INCOMPLETE} after 2 attempts: verifier down"
    ]
    assert [(s.stage, s.ok) for s in record.stages if s.stage == "verifying"] == [
        ("verifying", False),
        ("verifying", False),
    ]
    assert record.report.metadata.verifications == []
    assert any(s.stage == "auditing" and s.ok for s in record.stages)
    assert not [f for f in record.findings if f.verdict is Verdict.FAIL]


async def test_the_retry_asks_only_about_the_claims_still_open():
    backend = FakeBackend()
    supported = json.dumps({"verdict": "supported", "reason": "ok"})
    backend.script("verifier", supported, PermanentBackendError("blip"))
    record, _ = await _run(build_config(**VERIFIER), backend=backend)
    asked = [
        parse_input([m.model_dump() for m in r.messages])["claim"]["id"]
        for r in backend.requests
        if _task(r) == "verifier"
    ]
    assert asked == ["c0", "c1", "c1", "c2", "c3"]
    verdicts = record.report.metadata.verifications
    assert [(v.claim_id, v.verdict) for v in verdicts][:1] == [("c0", SupportVerdict.SUPPORTED)]
    assert record.status is ReportStatus.CLEAN and record.report.metadata.degradations == []


async def test_a_degraded_audit_still_fails_the_unsupported_claim():
    """R-M11-6: without the auditor the engine's own checks still run, the verifier's included."""
    backend = FakeBackend()
    backend.script("auditor", *[PermanentBackendError("auditor down")] * 2)
    record, _ = await _run(
        build_config(**VERIFIER),
        text_source("src1", *PORT, "OVERREACH appears here."),
        backend=backend,
    )
    assert record.iterations == 0 and record.status is ReportStatus.FINDINGS_OPEN
    assert [(f.rule_id, f.claim_ids) for f in record.findings] == [("icd203.tc.8", ["c98"])]
    assert record.report.metadata.open_findings == ["icd203.tc.8@0"]
