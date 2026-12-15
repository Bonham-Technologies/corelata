"""CRL-212: how the engine's figure check reaches icd203.tc.8, the trace and the loop."""

import shutil

import pytest
import yaml

from corelata.pipeline import load_run_pack
from corelata.schema import Finding, ReportBody, ReportStatus, RunState, Verdict
from corelata.stages.audit import (
    ENGINE_CHECK,
    FIGURES_FIX,
    VERIFIER_FIX,
    apply_engine_checks,
    engine_only_findings,
    open_findings,
)
from corelata.standards.loader import BUILTIN_PACKS_DIR, load_pack, pack_hash
from corelata.standards.schema import FigureCheckMode, ResolvedPack
from corelata.testing.sources import text_source
from tests.stages.conftest import PORT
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
