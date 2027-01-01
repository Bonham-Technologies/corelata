"""CRL-212: how the engine's figure check reaches icd203.tc.8, the trace and the loop."""

import shutil

import pytest
import yaml

from corelata.pipeline import load_run_pack
from corelata.schema import Finding, ReportBody, ReportStatus, RunState, Verdict
from corelata.stages.audit import (
    ENGINE_CHECK,
    FIGURES_FIX,
    UNQUOTED_FIX,
    VERIFIER_FIX,
    apply_engine_checks,
    engine_only_findings,
    open_findings,
)
from corelata.standards.loader import BUILTIN_PACKS_DIR, load_pack, pack_hash
from corelata.standards.schema import FigureCheckMode, ResolvedPack
from corelata.testing.sources import text_source
from corelata.testing.synthetic import ASSUMED_FIGURE_CLAIM, DERIVED_FIGURE_CLAIM
from tests.stages.conftest import PORT
from tests.stages.test_assumptions_indicators import house_pack
from tests.stages.test_structure import report
from tests.test_check import check  # noqa: F401 - fixture
from tests.test_edited_report import C3, edit, edited_check  # noqa: F401 - fixture

BAD = "this is not JSON"  # four of them: two stage attempts, each a first try and a repair
FIGURE = "c96"


def _draft(*claims: tuple[str, str, str]) -> ReportBody:
    return ReportBody.model_validate(
        {
            "title": "t",
            "handling_marking": "UNCLASSIFIED",
            "key_judgments": [{"text": "k", "confidence": "high", "claim_ids": [claims[0][0]]}],
            "scope_note": "s",
            "sources": [],
            "analysis": [],
            "alternatives": [],
            "gaps_and_indicators": [],
            "claims": [
                {
                    "id": cid,
                    "text": text,
                    "kind": kind,
                    "evidence": ["src1/u3"],
                    "likelihood_term": "likely" if kind == "judgment" else None,
                }
                for cid, text, kind in claims
            ],
        }
    )


DRIFT = _draft(
    ("c1", "Container traffic through Varna rose 55 percent.", "fact"),
    ("c2", "It is likely that traffic reaches 90 percent more.", "judgment"),
)
# CRL-221: an assumption that states its own figure, at odds with the unit's 40 percent
ASSUMPTION = ("c3", "Assuming traffic through Varna keeps rising 30 percent a year.", "assumption")
ASSUMED = _draft(("c1", "Container traffic through Varna rose 55 percent.", "fact"), ASSUMPTION)


def _seed(rule_id: str, verdict: Verdict, evidence: str = "", claim_ids=()) -> Finding:
    return Finding(
        rule_id=rule_id,
        verdict=verdict,
        evidence=evidence,
        claim_ids=list(claim_ids),
        severity="blocking",
        route_to="writer",
        iteration=0,
    )


def _ctx(make_ctx, pack: ResolvedPack):
    ctx = make_ctx()
    ctx.pack = pack
    return ctx


def _failing(pack: ResolvedPack) -> ResolvedPack:
    return pack.model_copy(update={"figure_check": FigureCheckMode.FAIL})


def test_by_default_a_figure_is_recorded_and_fails_nothing(make_ctx, pack):
    ctx = make_ctx()
    [c1, c2] = ctx.figure_checks(DRIFT)
    assert (c1.claim_id, c1.unmatched_values, c1.judgment) == ("c1", ["55 percent"], False)
    assert (c2.claim_id, c2.unmatched_values, c2.judgment) == ("c2", ["90 percent"], True)
    assert ctx.figure_problems(DRIFT) == {}
    assert engine_only_findings(DRIFT, pack, 0, figures=ctx.figure_problems(DRIFT)) == []


def test_with_fail_a_fact_claims_figure_fails_tc8_and_a_judgments_never_does(make_ctx, pack):
    ctx = _ctx(make_ctx, _failing(pack))
    problems = ctx.figure_problems(DRIFT)
    assert problems == {"c1": ["figure not in cited evidence: 55 percent (c1)"]}
    [tc8] = engine_only_findings(DRIFT, ctx.pack, 0, figures=problems)
    assert tc8.rule_id == "icd203.tc.8" and tc8.verdict is Verdict.FAIL
    assert tc8.evidence == f"{ENGINE_CHECK}figure not in cited evidence: 55 percent (c1)"
    assert tc8.claim_ids == ["c1"] and tc8.recommendation == FIGURES_FIX
    # the key judgments' rule is about sourcing alone
    assert [f.rule_id for f in open_findings([tc8])] == ["icd203.tc.8"]


def test_an_assumptions_own_figure_is_recorded_and_fails_nothing_under_flag(make_ctx, pack):
    """CRL-221 under the default `flag`: recorded softly, as a judgment's figure is."""
    ctx = make_ctx()
    [c1, c3] = ctx.figure_checks(ASSUMED)
    assert (c3.claim_id, c3.unmatched_values, c3.assumption) == ("c3", ["30 percent"], True)
    assert not c3.judgment and not c1.assumption
    assert ctx.figure_problems(ASSUMED) == {}
    assert engine_only_findings(ASSUMED, pack, 0, figures=ctx.figure_problems(ASSUMED)) == []


def test_with_fail_an_assumptions_own_figure_still_fails_nothing(make_ctx, pack):
    """CRL-221 under `fail`: the assumption's figure, though at odds with its evidence, stays a
    note for the reviewer; the fact claim beside it still fails tc.8."""
    ctx = _ctx(make_ctx, _failing(pack))
    assert [c.claim_id for c in ctx.figure_checks(ASSUMED)] == ["c1", "c3"]
    problems = ctx.figure_problems(ASSUMED)
    assert problems == {"c1": ["figure not in cited evidence: 55 percent (c1)"]}
    [tc8] = engine_only_findings(ASSUMED, ctx.pack, 0, figures=problems)
    assert tc8.claim_ids == ["c1"]
    only = _draft(ASSUMPTION)
    assert ctx.figure_problems(only) == {}
    assert engine_only_findings(only, ctx.pack, 0, figures=ctx.figure_problems(only)) == []


# CRL-232: two months' counts, and a claim stating their sum without a cue word
MONTHS = "Varna handled 3,300 containers in June and 2,950 in July."


def _summed(derived: bool | None) -> ReportBody:
    body = _draft(("c1", "The two months came to 6,250 containers.", "fact")).model_dump()
    body["claims"][0] |= {"evidence": ["src1/u1"], "derived": derived}
    return ReportBody.model_validate(body)


def test_with_fail_only_the_writers_marker_makes_a_sum_derived(make_ctx, pack):
    """CRL-232: under `fail` the sum is soft when the writer marked the claim derived; unmarked
    (a claim with no answer, and no cue word) or marked false it fails tc.8 as the engine's."""
    ctx = make_ctx(text_source("src1", MONTHS))
    ctx.pack = _failing(pack)
    [marked] = ctx.figure_checks(_summed(True))
    assert marked.derived_values == ["6,250"] and ctx.figure_problems(_summed(True)) == {}
    for answer in (None, False):
        draft = _summed(answer)
        problems = ctx.figure_problems(draft)
        assert problems == {"c1": ["figure not in cited evidence: 6,250 (c1)"]}
        [tc8] = engine_only_findings(draft, ctx.pack, 0, figures=problems)
        assert tc8.rule_id == "icd203.tc.8" and tc8.verdict is Verdict.FAIL
        assert tc8.evidence == f"{ENGINE_CHECK}figure not in cited evidence: 6,250 (c1)"


def test_figures_join_the_verifiers_problems_and_an_auditors_failure(pack):
    figures = {"c1": ["figure not in cited evidence: 55 percent (c1)"]}
    [tc8] = engine_only_findings(
        DRIFT, pack, 0, unsupported={"c2": ["verifier: c2 not supported"]}, figures=figures
    )
    assert tc8.recommendation == f"{VERIFIER_FIX} {FIGURES_FIX}"
    assert tc8.claim_ids == ["c1", "c2"]
    [kept] = apply_engine_checks(
        DRIFT, [_seed("icd203.tc.8", Verdict.FAIL, "c2 overstates", ["c2"])], pack, figures=figures
    )
    assert kept.evidence == (
        f"c2 overstates; {ENGINE_CHECK}figure not in cited evidence: 55 percent (c1)"
    )
    assert kept.claim_ids == ["c1", "c2"] and kept.recommendation == ""
    # run again over its own output (an edited report's second pass), nothing is added twice
    [again] = apply_engine_checks(DRIFT, [kept], pack, figures=figures)
    assert again.evidence == kept.evidence


# CRL-326: the claim quotes its passage's first sentence; the second gives its figure
CAPACITY = (
    "A second grain terminal is planned for 2027. It will double the port's capacity from "
    "4 million to 8 million tonnes a year."
)


def _quoting(text: str) -> ReportBody:
    body = _draft(("c1", text, "fact")).model_dump()
    body["claims"][0] |= {
        "evidence": ["src1/u1"],
        "quotes": [{"ref": "src1/u1", "text": "A second grain terminal is planned for 2027."}],
    }
    return ReportBody.model_validate(body)


def test_with_fail_a_figure_outside_the_quoted_words_asks_for_a_quote_of_it(make_ctx, pack):
    ctx = make_ctx(text_source("src1", CAPACITY))
    draft = _quoting("Capacity will reach 8 million tonnes a year.")
    assert ctx.figure_checks(draft)[0].unquoted_values == ["8 million"]
    assert ctx.figure_problems(draft) == {}  # the default, `flag`
    ctx.pack = _failing(pack)
    problems = ctx.figure_problems(draft)
    outside = "figure outside the quoted words: 8 million (c1)"
    [tc8] = engine_only_findings(draft, ctx.pack, 0, figures=problems)
    assert tc8.evidence == f"{ENGINE_CHECK}{outside}" and tc8.claim_ids == ["c1"]
    assert tc8.recommendation == UNQUOTED_FIX and "also quote" in UNQUOTED_FIX
    assert open_findings([tc8]) == [tc8] and tc8.route_to == "writer"

    both = _quoting("Capacity will reach 8 million, then 9 million tonnes a year.")
    problems = ctx.figure_problems(both)
    missing = "figure not in cited evidence: 9 million (c1)"
    [tc8] = engine_only_findings(both, ctx.pack, 0, figures=problems)
    assert tc8.evidence == f"{ENGINE_CHECK}{missing}; {outside}"
    assert tc8.recommendation == f"{FIGURES_FIX} {UNQUOTED_FIX}"
    # an edited report's second pass names neither again
    [again] = apply_engine_checks(both, [tc8], ctx.pack, figures=problems)
    assert again.evidence == tc8.evidence


def test_with_tc8_disabled_or_minor_a_figure_neither_crashes_nor_loops(make_ctx, pack):
    failing = _failing(pack)
    without = failing.model_copy(
        update={"rules": [r for r in failing.rules if r.id != "icd203.tc.8"]}
    )
    ctx = _ctx(make_ctx, without)
    assert engine_only_findings(DRIFT, without, 0, figures=ctx.figure_problems(DRIFT)) == []
    minor = failing.model_copy(
        update={
            "rules": [
                r.model_copy(update={"severity": "minor"}) if r.id == "icd203.tc.8" else r
                for r in failing.rules
            ]
        }
    )
    ctx = _ctx(make_ctx, minor)
    seeds = [_seed("icd203.tc.8", Verdict.PASS).model_copy(update={"severity": "minor"})]
    [tc8] = apply_engine_checks(DRIFT, seeds, minor, figures=ctx.figure_problems(DRIFT))
    assert tc8.verdict is Verdict.FAIL and open_findings([tc8]) == []


def _profile_dir(tmp_path, mode: str | None):
    packs = tmp_path / "packs"
    shutil.copytree(BUILTIN_PACKS_DIR / "icd203-base", packs / "icd203-base")
    (packs / "icd203-base" / "profiles").mkdir()
    (packs / "icd203-base" / "profiles" / "strict.yaml").write_text(
        yaml.safe_dump(
            {"name": "strict", "extends": "icd203-base"}
            | ({} if mode is None else {"figure_check": mode})
        )
    )
    return packs


def test_the_setting_leaves_the_pack_hash_alone_until_it_says_fail(tmp_path):
    base = load_pack("icd203-base")
    flagged = load_pack("icd203-base", packs_dir=_profile_dir(tmp_path, "flag"), profile="strict")
    unset = load_pack("icd203-base", packs_dir=_profile_dir(tmp_path / "u", None), profile="strict")
    assert "figure_check" not in base.model_dump() and "figure_check" not in flagged.model_dump()
    assert pack_hash(flagged) == pack_hash(unset)
    failing = load_pack(
        "icd203-base", packs_dir=_profile_dir(tmp_path / "f", "fail"), profile="strict"
    )
    assert failing.figure_check is FigureCheckMode.FAIL
    assert failing.model_dump(mode="json")["figure_check"] == "fail"
    assert pack_hash(failing) != pack_hash(flagged)
    snapshot = ResolvedPack.model_validate(failing.model_dump(mode="json"))
    assert snapshot.figure_check is FigureCheckMode.FAIL and pack_hash(snapshot) == pack_hash(
        failing
    )
    assert pack_hash(base.model_copy(update={"figure_check": FigureCheckMode.FLAG})) == pack_hash(
        base
    )


@pytest.fixture
def strict(make_config, tmp_path):
    packs = _profile_dir(tmp_path, "fail")
    return make_config(standards={"packs_dir": str(packs), "default_profile": "strict"})


async def test_by_default_the_run_flags_the_figure_and_stays_clean(run):
    rec = await run(text_source("src1", *PORT, "FIGUREDRIFT detail on Varna."))
    assert rec.status is ReportStatus.CLEAN and rec.iterations == 0
    assert [(f.claim_id, f.unmatched_values) for f in rec.report.metadata.figures] == [
        (FIGURE, ["14,800"])
    ]


async def test_with_fail_the_writer_revises_once_and_the_figure_is_gone(run, strict):
    rec = await run(text_source("src1", *PORT, "FIGUREDRIFT detail on Varna."), cfg=strict)
    assert rec.profile == "strict" and rec.pack_snapshot["figure_check"] == "fail"
    assert rec.status is ReportStatus.CLEAN and rec.iterations == 1
    tc8 = next(f for f in rec.findings if f.id == "icd203.tc.8@0")
    assert tc8.verdict is Verdict.FAIL and tc8.claim_ids == [FIGURE]
    assert tc8.evidence.endswith("figure not in cited evidence: 14,800 (c96)")
    assert rec.report.metadata.figures == []
    assert "figures" not in rec.report.metadata.model_dump()


async def test_with_fail_a_figure_the_writer_marked_derived_is_delivered_softly(run, strict):
    """CRL-232, end to end: the synthetic writer marks its sum of the unit's two figures derived;
    under `fail` the run is clean at once, the figure is recorded as derived for the reviewer and
    the marker is kept in the delivered report."""
    rec = await run(text_source("src1", *PORT, f"DERIVEDFIGURE detail: {MONTHS}"), cfg=strict)
    assert rec.status is ReportStatus.CLEAN and rec.iterations == 0
    claim = next(c for c in rec.report.claims if c.id == "c95")
    assert claim.text == DERIVED_FIGURE_CLAIM and claim.derived is True
    assert all(c.derived is False for c in rec.report.claims if c.id != "c95")
    [figure] = rec.report.metadata.figures
    assert (figure.claim_id, figure.unmatched_values, figure.derived_values) == (
        "c95",
        ["6,250"],
        ["6,250"],
    )
    assert not [f for f in rec.findings if f.rule_id == "icd203.tc.8" and f.verdict is Verdict.FAIL]
    dumped = {c["id"]: c for c in rec.report.model_dump()["claims"]}
    assert dumped["c95"]["derived"] is True and dumped["c1"]["derived"] is False


async def test_with_fail_a_degraded_audit_still_fails_the_figure(run, strict, fake_backend):
    fake_backend.script("auditor", *[BAD] * 4)
    rec = await run(text_source("src1", *PORT, "FIGUREDRIFT detail on Varna."), cfg=strict)
    assert rec.state is RunState.COMPLETED and rec.status is ReportStatus.FINDINGS_OPEN
    assert rec.report.metadata.open_findings == ["icd203.tc.8@0"]
    [tc8] = [f for f in rec.findings if f.rule_id == "icd203.tc.8"]
    assert tc8.evidence == f"{ENGINE_CHECK}figure not in cited evidence: 14,800 (c96)"


async def test_a_check_runs_the_same_figure_check(check, strict):  # noqa: F811
    """Criterion 5 (CRL-94): a check records the figure, and fails tc.8 when the profile says so."""
    checked = report(
        ("heading", "Varna"),
        ("paragraph", "The port of Varna handled 14,800 containers in 2025."),
    )
    flagged = await check(checked)
    assert flagged.status is ReportStatus.CLEAN
    [figure] = flagged.report.metadata.figures
    assert figure.unmatched_values == ["14,800"] and not figure.judgment
    failed = await check(checked, cfg=strict)
    assert failed.report.metadata.open_findings == ["icd203.tc.8@0"]
    [tc8] = [f for f in failed.findings if f.rule_id == "icd203.tc.8"]
    assert "figure not in cited evidence: 14,800" in tc8.evidence


async def test_a_check_of_an_edited_report_runs_the_same_figure_check(
    edited_check,  # noqa: F811
    make_config,
):
    """Criterion 5 (CRL-168): an analyst's edited figure is checked against its evidence."""
    pack = _failing(load_run_pack(make_config(), None))
    old = C3.removeprefix("Source ")
    delivered, rec = await edited_check(edit(old, old.replace("40", "55")), pack=pack)
    assert delivered.report.metadata.figures == []
    [figure] = rec.report.metadata.figures
    assert figure.unmatched_values == ["55 percent"]
    assert "icd203.tc.8@0" in rec.report.metadata.open_findings
    # checked on the analyst's sentences and again on the whole report, it is named once
    [tc8] = [f for f in rec.findings if f.rule_id == "icd203.tc.8"]
    assert (
        tc8.evidence
        == f"{ENGINE_CHECK}figure not in cited evidence: 55 percent ({figure.claim_id})"
    )


# --- CRL-221: an assumption's own figure, in report runs and check runs ----------------------


def _house(make_config, tmp_path, mode: str | None):
    """The base pack with an `assumptions` section (CRL-147), under a profile with `mode`."""
    packs = house_pack(tmp_path / "packs")
    (packs / "house" / "profiles").mkdir()
    (packs / "house" / "profiles" / "strict.yaml").write_text(
        yaml.safe_dump(
            {"name": "strict", "extends": "house"}
            | ({} if mode is None else {"figure_check": mode})
        )
    )
    return make_config(
        standards={"packs_dir": str(packs), "default_pack": "house", "default_profile": "strict"}
    )


@pytest.mark.parametrize("mode", [None, "fail"])
async def test_a_run_delivers_an_assumptions_own_figure_without_a_revision(
    run, make_config, tmp_path, mode
):
    """The synthetic writer keeps its assumption's figure whatever the findings say (the only
    fix would be to delete it); under `fail` as under `flag` the run is clean at once and the
    figure is recorded for the reviewer."""
    cfg = _house(make_config, tmp_path, mode)
    rec = await run(text_source("src1", *PORT, "ASSUMEDFIGURE detail on Varna."), cfg=cfg)
    assert rec.pack_snapshot.get("figure_check") == mode
    assert rec.status is ReportStatus.CLEAN and rec.iterations == 0
    assert next(c for c in rec.report.claims if c.id == "c97").text == ASSUMED_FIGURE_CLAIM
    [figure] = rec.report.metadata.figures
    assert (figure.claim_id, figure.unmatched_values) == ("c97", ["3,000"])
    assert figure.assumption and not figure.judgment
    assert not [f for f in rec.findings if f.rule_id == "icd203.tc.8" and f.verdict is Verdict.FAIL]


async def test_a_check_records_an_assumptions_own_figure_and_fails_nothing(
    check,  # noqa: F811
    strict,
):
    """CRL-94: a checked report's assumption ("Assuming ...") is checked as the writer's is."""
    checked = report(
        ("heading", "Varna"),
        ("paragraph", "Assuming the port of Varna keeps handling 3,000 containers a day."),
    )
    for cfg in (None, strict):
        rec = await check(checked, cfg=cfg)
        assert rec.status is ReportStatus.CLEAN, cfg
        [figure] = rec.report.metadata.figures
        assert figure.unmatched_values == ["3,000"] and figure.assumption
        assert "icd203.tc.8@0" not in rec.report.metadata.open_findings


async def test_an_edited_assumption_keeps_its_own_figure_without_a_failure(
    edited_check,  # noqa: F811
    make_config,
):
    """CRL-168: an analyst's sentence that assumes a figure is recorded and fails nothing."""
    pack = _failing(load_run_pack(make_config(), None))
    assumed = "Assuming container traffic through Varna holds at 3,000 a day."
    _, rec = await edited_check(edit(C3, assumed), pack=pack)
    [figure] = rec.report.metadata.figures
    claim = next(c for c in rec.report.claims if c.id == figure.claim_id)
    assert claim.text == assumed and claim.kind.value == "assumption"
    assert figure.unmatched_values == ["3,000"] and figure.assumption
    assert "icd203.tc.8@0" not in rec.report.metadata.open_findings
