"""CRL-277: how the source overlap check reaches the trace, the models, icd206.src.1 and the
loop, in report runs, degraded audits, checks and checks of edited reports."""

import asyncio
import shutil
import time

import pytest
import yaml

from corelata import pipeline
from corelata.llm.agent import CallLog
from corelata.llm.payload import parse_input
from corelata.overlap import (
    OVERLAP_FIX,
    OVERLAP_RULE,
    OverlapFinding,
    find_overlap,
    overlap_problems,
)
from corelata.pipeline import RunOptions, load_run_pack, run_report
from corelata.prompts.library import PromptLibrary
from corelata.schema import (
    Confidence,
    Finding,
    KeyJudgment,
    ReportStatus,
    RunState,
    Verdict,
)
from corelata.schema.overlap import OVERLAP_STAGE, overlap_of
from corelata.stages.audit import (
    ENGINE_CHECK,
    apply_engine_checks,
    engine_only_findings,
    merge_engine_findings,
    open_findings,
)
from corelata.stages.edits import CARRIED_OVERLAP_ONLY, merge_findings
from corelata.standards.loader import BUILTIN_PACKS_DIR
from corelata.standards.schema import ForbiddenTerms, OverlapCheckMode, ResolvedPack, Severity
from corelata.testing.sources import text_source
from corelata.trace import format_summary, summarize
from tests.stages.conftest import PORT
from tests.stages.test_structure import report
from tests.test_check import check  # noqa: F401 - fixture
from tests.test_edited_report import edit, edited_check  # noqa: F401 - fixture
from tests.test_overlap import _draft

BAD = "this is not JSON"  # four of them: two stage attempts, each a first try and a repair
WIRE = [
    "The port of Varna expanded its container capacity in 2025 with two new berths.",
    "Capacity expansion at Varna port was financed by a state bank over ten years.",
    "Container traffic through Varna port rose 40 percent after the expansion opened.",
]
MARKER = "HIGHCONFIDENCE note."  # two words: no passage of the comparison


def copied() -> list:
    """Two sources, the second a reprint of the first: one overlap group."""
    return [
        text_source("src1", *WIRE, MARKER, name="agency.txt"),
        text_source("src2", *WIRE, name="reprint.txt"),
    ]


def distinct() -> list:
    """Two sources on Varna that share no passage."""
    return [
        text_source("src1", *WIRE, MARKER, name="agency.txt"),
        text_source(
            "src2",
            "Shippers at Varna port report shorter waits for berths since the spring of 2025.",
            "A shipping line said Varna port capacity now matches its weekly container calls.",
            name="shippers.txt",
        ),
    ]


def _requests(backend, task: str) -> list[tuple[str, dict]]:
    """Each request of `task`: its system prompt and its input."""
    out = []
    for r in backend.requests:
        payload = parse_input([m.model_dump() for m in r.messages])
        if payload["task"] == task:
            out.append((r.messages[0].content, payload))
    return out


def _profile_dir(tmp_path, mode: str | None, *, without_rule: bool = False):
    packs = tmp_path / "packs"
    shutil.copytree(BUILTIN_PACKS_DIR / "icd203-base", packs / "icd203-base")
    profile: dict = {"name": "team", "extends": "icd203-base"}
    if mode is not None:
        profile["overlap_check"] = mode
    if without_rule:
        profile["rules"] = {"disable": [OVERLAP_RULE]}
    (packs / "icd203-base" / "profiles").mkdir()
    (packs / "icd203-base" / "profiles" / "team.yaml").write_text(yaml.safe_dump(profile))
    return packs


@pytest.fixture
def profiled(make_config, tmp_path):
    def _make(mode: str | None, *, without_rule: bool = False):
        packs = _profile_dir(tmp_path / (mode or "unset"), mode, without_rule=without_rule)
        return make_config(standards={"packs_dir": str(packs), "default_profile": "team"})

    return _make


def _src1(findings: list[Finding], iteration: int = 0) -> Finding:
    return next(f for f in findings if f.rule_id == OVERLAP_RULE and f.iteration == iteration)


async def test_a_run_records_the_overlap_and_tells_the_gate_the_writer_and_the_auditor(
    run, fake_backend
):
    """Criteria 1 and 2: an `overlap` stage after ingest, and `source_overlap` in each payload
    (before the draft in the auditor's) with the prompts that explain it."""
    rec = await run(*copied())
    stages = [s.stage for s in rec.stages]
    assert stages[:3] == ["ingesting", OVERLAP_STAGE, "gating"]
    overlap = overlap_of(rec.stages)
    assert [g.sources for g in overlap.groups] == [["src1", "src2"]]
    assert overlap.passages == 6 and overlap.examples[0].a == "src1/u1"
    assert rec.stages[1].output == overlap.model_dump(mode="json")
    assert {k: rec.prompt_versions[k] for k in ("gate", "writer", "auditor")} == {
        "gate": 3,
        "writer": 12,
        "auditor": 8,
    }
    expected = [
        {
            "sources": ["src1", "src2"],
            "pairs": [{"a": "src1", "b": "src2", "a_passages": 3, "b_passages": 3}],
        }
    ]
    for task in ("gate", "writer", "auditor"):
        for system, payload in _requests(fake_backend, task):
            assert payload["source_overlap"] == expected, task
            assert "INPUT_JSON.source_overlap" in system, task
    [(_, auditor)] = _requests(fake_backend, "auditor")
    keys = list(auditor)
    assert keys.index("source_overlap") < keys.index("draft")
    [(_, writer)] = _requests(fake_backend, "writer")
    assert list(writer).index("source_overlap") == list(writer).index("sources") + 1
    # the trace summary copies each source's counts (CRL-219: the API's trace reads them too)
    summary = summarize(rec)
    assert [(c.source_id, c.passages) for c in summary.sources[0].overlaps] == [("src2", 3)]
    assert [(c.source_id, c.passages) for c in summary.sources[1].overlaps] == [("src1", 3)]
    text = format_summary(summary)
    assert "    shares 3 passages with src2 (reprint.txt)" in text
    assert "    shares 3 passages with src1 (agency.txt)" in text


async def test_without_overlap_every_payload_and_prompt_reads_as_before(run, fake_backend):
    """Distinct sources: the stage records no group and no model reads `source_overlap`; one
    source: no stage at all."""
    rec = await run(*distinct())
    overlap = overlap_of(rec.stages)
    assert overlap.groups == [] and overlap.pairs == [] and overlap.passages == 5
    for task in ("gate", "writer", "auditor"):
        for system, payload in _requests(fake_backend, task):
            assert "source_overlap" not in payload and "source_overlap" not in system
    assert summarize(rec).sources[0].overlaps == []
    assert "overlaps" not in summarize(rec).sources[0].model_dump()
    fake_backend.requests.clear()
    one = await run(text_source("src1", *PORT))
    assert OVERLAP_STAGE not in [s.stage for s in one.stages]
    assert overlap_of(one.stages) is None
    assert all("source_overlap" not in p for _, p in _requests(fake_backend, "writer"))


async def test_by_default_a_judgment_on_one_group_fails_the_rule_at_minor(run):
    """Criterion 3 under `warn`: the Audit tab shows the failure, the draft is not sent back and
    the report stays clean."""
    rec = await run(*copied())
    assert rec.pack_snapshot.get("overlap_check") is None  # warn: left out of the snapshot
    assert rec.report.key_judgments[0].confidence.value == "high"
    assert rec.status is ReportStatus.CLEAN and rec.iterations == 0
    finding = _src1(rec.findings)
    assert finding.verdict is Verdict.FAIL and finding.severity == Severity.MINOR.value
    assert finding.evidence == (
        f"{ENGINE_CHECK}key judgment 1 is at high confidence but its claims cite only src1, src2, "
        "sources that repeat each other's passages (src1 shares 3 passages with src2, and src2 3 "
        "with src1)"
    )
    assert finding.recommendation == OVERLAP_FIX
    assert finding.claim_ids == ["c0", "c1", "c2", "c3", "c4", "c5"]
    assert finding.id not in rec.report.metadata.open_findings
    assert rec.report.metadata.degradations == []


async def test_with_fail_the_writer_lowers_the_confidence_and_the_finding_clears(run, profiled):
    rec = await run(*copied(), cfg=profiled("fail"))
    assert rec.pack_snapshot["overlap_check"] == "fail"
    first = _src1(rec.findings, 0)
    assert first.verdict is Verdict.FAIL and first.severity == Severity.MAJOR.value
    assert first.route_to == "writer" and open_findings([first]) == [first]
    assert rec.iterations == 1 and rec.status is ReportStatus.CLEAN
    assert _src1(rec.findings, 1).verdict is Verdict.PASS
    assert rec.report.key_judgments[0].confidence.value == "moderate"


def unmarked() -> list:
    """The copied sources without the marker: the synthetic writer's judgment is moderate."""
    return [
        text_source("src1", *WIRE, name="agency.txt"),
        text_source("src2", *WIRE, name="reprint.txt"),
    ]


@pytest.mark.parametrize(
    ("mode", "sources"),
    [("off", copied), ("fail", distinct), ("fail", unmarked)],
)
async def test_off_or_other_judgments_make_no_finding(run, profiled, mode, sources):
    """`off` checks nothing; under `fail`, a high judgment on distinct sources and a moderate
    one on a group are both fine."""
    rec = await run(*sources(), cfg=profiled(mode))
    assert _src1(rec.findings).verdict is Verdict.PASS
    assert rec.status is ReportStatus.CLEAN and rec.iterations == 0


async def test_a_pack_without_the_rule_says_so_only_under_fail(run, profiled):
    """Plan-check note 6: `fail` on a pack without icd206.src.1 names the judgment among the
    degradations; `warn` there is silent."""
    failing = await run(*copied(), cfg=profiled("fail", without_rule=True))
    assert not [f for f in failing.findings if f.rule_id == OVERLAP_RULE]
    assert failing.status is ReportStatus.FINDINGS_OPEN
    assert failing.report.metadata.degradations == [
        "source overlap check unenforced: the pack has no rule icd206.src.1 to fail; key "
        "judgment 1 rests only on sources that repeat each other's passages"
    ]
    warned = await run(*copied(), cfg=profiled("warn", without_rule=True))
    assert warned.status is ReportStatus.CLEAN and warned.report.metadata.degradations == []


@pytest.mark.parametrize("mode", [None, "fail"])
async def test_a_degraded_audit_still_makes_the_finding(run, profiled, fake_backend, mode):
    """Plan-check note 3: the engine's own finding on a degraded audit keeps its severity, minor
    under `warn`, and stays out of `metadata.open_findings`."""
    fake_backend.script("auditor", *[BAD] * 4)
    rec = await run(*copied(), cfg=profiled(mode))
    assert rec.state is RunState.COMPLETED and rec.status is ReportStatus.FINDINGS_OPEN
    finding = _src1(rec.findings)
    assert finding.evidence.startswith(f"{ENGINE_CHECK}key judgment 1 is at high confidence")
    if mode is None:
        assert finding.severity == Severity.MINOR.value
        assert rec.report.metadata.open_findings == []
    else:
        assert finding.severity == Severity.MAJOR.value
        assert rec.report.metadata.open_findings == [finding.id]


def test_the_minor_finding_survives_the_merge_of_a_degraded_audit(pack):
    """`merge_engine_findings`: the last completed audit's pass of the rule gives way to the
    engine's minor failure, which is not open."""
    overlap = find_overlap(copied())
    draft = _draft(("high", ["c1", "c2"]), claims={"c1": ["src1/u1"], "c2": ["src2/u1"]})
    found = overlap_problems(overlap, draft)
    engine = engine_only_findings(draft, pack, 1, overlap=OverlapFinding(found, minor=True))
    [mine] = [f for f in engine if f.rule_id == OVERLAP_RULE]
    previous = [
        Finding(
            rule_id=OVERLAP_RULE,
            verdict=Verdict.PASS,
            evidence="The source summary is complete.",
            severity="major",
            route_to="writer",
            iteration=0,
        )
    ]
    merged = merge_engine_findings(previous, engine)
    assert mine in merged and previous[0] not in merged
    assert mine.severity == "minor" and mine not in open_findings(merged)
    # an auditor's own failure of the rule keeps its severity, with the problem appended
    failed = previous[0].model_copy(update={"verdict": Verdict.FAIL, "evidence": "No summary."})
    [kept] = apply_engine_checks(draft, [failed], pack, overlap=OverlapFinding(found, minor=True))
    assert kept.severity == "major" and kept.evidence.startswith(f"No summary.; {ENGINE_CHECK}")


def test_a_pack_check_on_the_rule_keeps_its_severity(pack):
    """A pack's own engine check (CRL-217) failing icd206.src.1 too fails it at the rule's
    severity, with the overlap problem beside the check's."""
    rule = pack.rule(OVERLAP_RULE).model_copy(
        update={
            "engine_check": ForbiddenTerms(
                kind="forbidden_terms", terms=["k0"], scope="key_judgments"
            )
        }
    )
    checked = pack.model_copy(
        update={"rules": [rule if r.id == OVERLAP_RULE else r for r in pack.rules]}
    )
    draft = _draft(("high", ["c1", "c2"]), claims={"c1": ["src1/u1"], "c2": ["src2/u1"]})
    found = overlap_problems(find_overlap(copied()), draft)
    [mine] = [
        f
        for f in engine_only_findings(draft, checked, 0, overlap=OverlapFinding(found, True))
        if f.rule_id == OVERLAP_RULE
    ]
    assert mine.severity == "major" and "k0" in mine.evidence and "key judgment 1" in mine.evidence


async def test_a_check_run_has_no_overlap_stage_or_finding(check):  # noqa: F811
    """Plan-check note 4: a check audits a report someone else wrote; it gets no overlap stage
    and no overlap finding, whatever its sources repeat."""
    checked = report(
        ("heading", "Varna"),
        ("paragraph", "The port of Varna expanded its container capacity in 2025."),
    )
    rec = await check(checked, *copied())
    assert OVERLAP_STAGE not in [s.stage for s in rec.stages]
    assert _src1(rec.findings).verdict is not Verdict.FAIL


@pytest.mark.parametrize("mode", ["warn", "fail"])
async def test_a_check_of_an_edited_report_reuses_the_delivered_overlap(
    edited_check,  # noqa: F811
    make_config,
    mode,
):
    """Plan-check notes 3 and 4: the edited report's key judgment is checked against the
    delivered run's overlap (no stage of its own), at the profile's severity, minor under
    `warn` however the delivered finding is carried."""
    pack = load_run_pack(make_config(), None).model_copy(
        update={"overlap_check": OverlapCheckMode(mode)}
    )
    delivered, rec = await edited_check(  # max_iterations 0: the delivered run keeps it
        edit("covering all sources.", "covering every source."),
        pack=pack,
        sources=copied(),
        max_iterations=0,
    )
    assert OVERLAP_STAGE not in [s.stage for s in rec.stages]
    severity = Severity.MINOR.value if mode == "warn" else Severity.MAJOR.value
    assert _src1(delivered.findings).severity == severity
    finding = _src1(rec.findings)
    assert finding.verdict is Verdict.FAIL and finding.severity == severity
    assert "key judgment 1 is at high confidence" in finding.evidence
    assert finding.evidence.count("key judgment 1") == 1
    assert (finding.id in rec.report.metadata.open_findings) is (mode == "fail")


SHIPPERS = [  # an independent source: no passage in common with WIRE
    "What matters to shippers is shorter waiting for berths since the spring season began.",
    "Shippers said what matters most is weekly container calls arriving without any delay.",
]


def three() -> list:
    """An independent source, and a wire story with a lightly edited reprint: one overlap
    group, {src2, src3}, and src1 outside it."""
    reprint = [
        w.replace("ten years", "10 years").replace("two new", "2 new").replace("40", "forty")
        for w in WIRE
    ]
    return [
        text_source("src1", *SHIPPERS, MARKER, name="shippers.txt"),
        text_source("src2", *WIRE, name="agency.txt"),
        text_source("src3", *reprint, name="reprint.txt"),
    ]


def _on_the_independent_source(body):
    """The delivered key judgment as a writer citing the independent source would have put it:
    two of its claims cite src1, so it does not rest on the overlap group alone."""
    on_src1 = {"c3": ["src1/u1"], "c4": ["src1/u2"]}
    return body.model_copy(
        update={
            "claims": [
                c.model_copy(update={"evidence": on_src1[c.id], "quotes": []})
                if c.id in on_src1
                else c
                for c in body.claims
            ]
        }
    )


def _behind_a_moderate_judgment(body):
    """The delivered report with a key judgment at moderate confidence before the high one, so
    the high one is key judgment 2 of the report and the only one of the analyst's edit."""
    first = KeyJudgment(
        text="Shippers will probably see shorter waits at Varna.",
        confidence=Confidence.MODERATE,
        claim_ids=["c3"],
    )
    return body.model_copy(update={"key_judgments": [first, *body.key_judgments]})


ONE_OF_THE_PAIR = edit("over ten years.", "over ten years, it said.")


@pytest.mark.parametrize("mode", ["warn", "fail"])
async def test_an_edited_claim_on_the_group_alone_does_not_fail_a_judgment_that_has_more(
    edited_check,  # noqa: F811
    make_config,
    mode,
):
    """QC on CRL-277: the analyst rewrites one claim, and the structurer maps it to both
    sources of the overlap group. The audit reads only that claim, but the key judgment also
    rests on src1, which repeats neither: the overlap check reads the whole edited report, so
    icd206.src.1 does not fail, at any severity."""
    pack = load_run_pack(make_config(), None).model_copy(
        update={"overlap_check": OverlapCheckMode(mode)}
    )
    _, rec = await edited_check(
        ONE_OF_THE_PAIR,
        pack=pack,
        sources=three(),
        max_iterations=0,
        reshape=_on_the_independent_source,
    )
    [judgment] = rec.report.key_judgments
    assert judgment.confidence is Confidence.HIGH
    claims = {c.id: c for c in rec.report.claims}
    edited = [claims[cid] for cid in judgment.claim_ids if cid.startswith("e")]
    assert [{r.split("/")[0] for r in c.evidence} for c in edited] == [{"src2", "src3"}]
    assert {r.split("/")[0] for cid in judgment.claim_ids for r in claims[cid].evidence} == {
        "src1",
        "src2",
        "src3",
    }
    finding = _src1(rec.findings)
    assert finding.verdict is not Verdict.FAIL
    assert ENGINE_CHECK not in finding.evidence
    assert finding.id not in rec.report.metadata.open_findings


@pytest.mark.parametrize("mode", ["warn", "fail"])
async def test_an_edited_judgment_on_the_group_alone_fails_once_under_its_own_number(
    edited_check,  # noqa: F811
    make_config,
    mode,
):
    """QC on CRL-277: the same edit, where every claim of the judgment cites the group. The
    finding is made once, on the whole edited report, numbering the judgment as the report does
    (key judgment 2, not the 1 of the audited sentences), at the profile's severity."""
    pack = load_run_pack(make_config(), None).model_copy(
        update={"overlap_check": OverlapCheckMode(mode)}
    )
    _, rec = await edited_check(
        ONE_OF_THE_PAIR,
        pack=pack,
        sources=three(),
        max_iterations=0,
        reshape=_behind_a_moderate_judgment,
    )
    assert [k.confidence for k in rec.report.key_judgments] == [
        Confidence.MODERATE,
        Confidence.HIGH,
    ]
    assert any(cid.startswith("e") for cid in rec.report.key_judgments[1].claim_ids)
    finding = _src1(rec.findings)
    severity = Severity.MINOR.value if mode == "warn" else Severity.MAJOR.value
    assert finding.verdict is Verdict.FAIL and finding.severity == severity
    assert finding.evidence.startswith(ENGINE_CHECK)
    assert finding.evidence.count("is at high confidence but") == 1
    assert "key judgment 2 is at high confidence" in finding.evidence
    assert "key judgment 1" not in finding.evidence
    assert (finding.id in rec.report.metadata.open_findings) is (mode == "fail")


def test_the_delivered_overlap_failure_is_checked_again_not_carried(pack):
    """`merge_findings` rebuilds a carried finding's severity from the rule, so the engine's own
    overlap failure is not carried: the engine checks the edited report again."""
    minor = Finding(
        rule_id=OVERLAP_RULE,
        verdict=Verdict.FAIL,
        evidence=f"{ENGINE_CHECK}key judgment 1 is at high confidence but ...",
        claim_ids=["c1"],
        severity="minor",
        route_to="writer",
        iteration=0,
    )
    [merged] = [f for f in merge_findings(pack, None, [minor], {"c1"}) if f.rule_id == OVERLAP_RULE]
    assert merged.verdict is Verdict.NOT_APPLICABLE and merged.evidence == CARRIED_OVERLAP_ONLY
    auditor = minor.model_copy(update={"evidence": "No source summary.", "severity": "major"})
    [kept] = [f for f in merge_findings(pack, None, [auditor], {"c1"}) if f.rule_id == OVERLAP_RULE]
    assert kept.verdict is Verdict.FAIL and kept.evidence == "No source summary."


class _Observer:
    def __init__(self, *, after: str | None = None) -> None:
        self.cancel = False
        self.after = after

    async def state_changed(self, record) -> None:
        return None

    async def stage_recorded(self, record, result) -> None:
        if result.stage == self.after:
            self.cancel = True

    async def cancel_requested(self) -> bool:
        return self.cancel


async def test_a_cancel_before_the_overlap_stage_stops_the_run(run):
    rec = await run(*copied(), observer=_Observer(after="ingesting"))
    assert rec.state is RunState.CANCELLED
    assert [s.stage for s in rec.stages] == ["ingesting"]


async def test_with_a_streamed_backend_a_cancel_cuts_the_overlap_stage(
    run, make_config, monkeypatch
):
    monkeypatch.setattr(pipeline, "CANCEL_POLL_S", 0.01)
    observer = _Observer()
    real = pipeline.find_overlap

    def slow(sources):
        observer.cancel = True
        time.sleep(0.3)
        return real(sources)

    monkeypatch.setattr(pipeline, "find_overlap", slow)
    cfg = make_config()
    backends = {k: v.model_copy(update={"stream": True}) for k, v in cfg.backends.items()}
    cfg = cfg.model_copy(update={"backends": backends})
    rec = await asyncio.wait_for(run(*copied(), cfg=cfg, observer=observer), 5)
    assert rec.state is RunState.CANCELLED
    assert [(s.stage, s.ok, s.error) for s in rec.stages] == [
        ("ingesting", True, None),
        (OVERLAP_STAGE, False, pipeline.CANCELLED_IN_STAGE),
    ]
    assert overlap_of(rec.stages) is None


async def test_a_run_past_the_limit_names_the_cut(run, monkeypatch):
    real = pipeline.find_overlap
    monkeypatch.setattr(pipeline, "find_overlap", lambda sources: real(sources, max_passages=4))
    rec = await run(*copied())
    assert overlap_of(rec.stages).per_source_limit == 2
    assert rec.report.metadata.degradations == [
        "source overlap check cut short: compared only the first 2 passages of each source "
        "(20,000 at most in all)"
    ]
    assert rec.status is ReportStatus.FINDINGS_OPEN


async def test_the_runs_record_names_its_pack_setting(make_config, fake_backend, profiled):
    cfg = profiled("off")
    rec = await run_report(
        cfg,
        copied(),
        RunOptions(value_statement="Varna port capacity expansion matters to shippers"),
        backends={"fake": fake_backend},
        prompts=PromptLibrary(),
        log=CallLog(),
    )
    assert rec.pack_snapshot["overlap_check"] == "off"
    assert ResolvedPack.model_validate(rec.pack_snapshot).overlap_check is OverlapCheckMode.OFF
