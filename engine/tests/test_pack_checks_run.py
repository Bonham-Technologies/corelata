"""CRL-217: a pack's engine checks hold in a report run whose audit is incomplete and apply the
same way in a check run."""

import shutil

import pytest
import yaml

from corelata import checks
from corelata.checks import PATTERN_CUT
from corelata.llm.types import PermanentBackendError
from corelata.schema import ReportStatus, RunState, SourceStatement, Verdict
from corelata.standards.loader import BUILTIN_PACKS_DIR
from corelata.testing.sources import text_source
from tests.stages.conftest import PORT
from tests.standards.test_loader import RULE
from tests.test_check import SAMPLE, check  # noqa: F401 (the check-run fixture)

BAD = "this is not JSON"  # four of them: two stage attempts, each a first try and a repair
REQUIRED = {"kind": "required_terms", "terms": ["ZEBRA"], "scope": "report"}
EVIDENCE = "engine check: the report does not use 'ZEBRA'"


def _team(make_config, tmp_path, engine_check: dict, severity: str = "major"):
    """The base pack with a profile that adds a rule with `engine_check`, `team.c.1`."""
    pack = tmp_path / "icd203-base"
    shutil.copytree(BUILTIN_PACKS_DIR / "icd203-base", pack)
    (pack / "profiles").mkdir()
    added = {**RULE, "id": "team.c.1", "severity": severity, "engine_check": engine_check}
    profile = {"name": "team", "extends": "icd203-base", "rules": {"add": [added]}}
    (pack / "profiles" / "team.yaml").write_text(yaml.safe_dump(profile))
    return make_config(standards={"packs_dir": str(tmp_path)})


@pytest.fixture
def team_cfg(make_config, tmp_path):
    return _team(make_config, tmp_path, REQUIRED)


@pytest.fixture
def pattern_cfg(make_config, tmp_path):
    return _team(make_config, tmp_path, {"kind": "pattern", "pattern": "ZEBRA", "scope": "report"})


async def test_an_incomplete_audit_still_fails_a_pack_check(run, fake_backend, team_cfg):
    fake_backend.script("auditor", *[BAD] * 4)
    rec = await run(cfg=team_cfg, profile="team")
    assert rec.state is RunState.COMPLETED
    assert rec.report.metadata.degradations[0].startswith("audit incomplete after 2 attempts")
    assert "team.c.1@0" in rec.report.metadata.open_findings
    [found] = [f for f in rec.findings if f.rule_id == "team.c.1"]
    assert found.verdict is Verdict.FAIL and found.evidence == EVIDENCE
    assert rec.pack_snapshot["rules"][-1]["engine_check"] == REQUIRED


async def test_a_check_run_applies_the_same_check(check, fake_backend, team_cfg):  # noqa: F811
    rec = await check(cfg=team_cfg, profile="team")
    [found] = [f for f in rec.findings if f.rule_id == "team.c.1"]
    assert found.verdict is Verdict.FAIL and found.evidence == EVIDENCE
    assert "team.c.1@0" in rec.report.metadata.open_findings
    fake_backend.script("auditor", *[PermanentBackendError("down")] * 2)
    degraded = await check(cfg=team_cfg, profile="team")
    assert "team.c.1" in [f.rule_id for f in degraded.findings]
    assert "team.c.1@0" in degraded.report.metadata.open_findings


async def test_a_pattern_check_cut_short_is_a_degradation(run, pattern_cfg, monkeypatch):
    """CRL-256: a sentence longer than the check reads, where what it read found nothing, is
    named among the report's degradations, so the report is not clean."""
    clean = await run(cfg=pattern_cfg, profile="team")
    assert clean.report.metadata.degradations == []
    monkeypatch.setattr(checks, "MAX_SENTENCE", 20)
    rec = await run(cfg=pattern_cfg, profile="team")
    assert rec.state is RunState.COMPLETED
    [line] = rec.report.metadata.degradations
    assert line.startswith(
        f"{PATTERN_CUT}: rule team.c.1 read only the first 20 characters of a sentence in the "
        "title, key judgment 1"
    )
    assert rec.report.metadata.status is ReportStatus.FINDINGS_OPEN
    [found] = [f for f in rec.findings if f.rule_id == "team.c.1"]
    assert found.verdict is Verdict.PASS  # the auditor's; the check found nothing it read


async def test_a_check_run_names_a_pattern_check_cut_short(check, pattern_cfg, monkeypatch):  # noqa: F811
    monkeypatch.setattr(checks, "MAX_SENTENCE", 20)
    rec = await check(cfg=pattern_cfg, profile="team")
    assert rec.report.metadata.degradations[0].startswith(f"{PATTERN_CUT}: rule team.c.1 ")


@pytest.fixture
def processing_cfg(make_config, tmp_path):
    return _team(make_config, tmp_path, {"kind": "processing_statement"}, "minor")


def _call(**stated):
    source = text_source("src1", *PORT, name="call.vtt")
    return source.model_copy(update={"format": "vtt", "stated": SourceStatement(**stated)})


UNNAMED = (
    "engine check: source src1 (call.vtt) has no processing statement naming the tool that "
    "transcribed it"
)


@pytest.mark.parametrize("audit", ["complete", "incomplete"])
async def test_an_undescribed_transcript_fails_the_processing_check(
    run, fake_backend, processing_cfg, audit
):
    """CRL-278: at minor, so the draft is not sent back and the report's appendix does not name
    it; stated, it passes."""
    if audit == "incomplete":
        fake_backend.script("auditor", *[BAD] * 4)
    rec = await run(_call(), cfg=processing_cfg, profile="team")
    assert rec.state is RunState.COMPLETED and rec.iterations == 0
    [found] = [f for f in rec.findings if f.rule_id == "team.c.1"]
    assert (found.verdict, found.severity, found.evidence) == (Verdict.FAIL, "minor", UNNAMED)
    assert "team.c.1@0" not in rec.report.metadata.open_findings
    stated = await run(_call(processing="Whisper"), cfg=processing_cfg, profile="team")
    assert Verdict.FAIL not in [f.verdict for f in stated.findings if f.rule_id == "team.c.1"]


@pytest.mark.parametrize("audit", ["complete", "incomplete"])
async def test_a_check_of_an_outside_report_skips_the_processing_check(
    check,  # noqa: F811
    fake_backend,
    processing_cfg,
    audit,
):
    """Its author, not the analyst, chose what to say of the sources, as with their markings."""
    if audit == "incomplete":
        fake_backend.script("auditor", *[PermanentBackendError("down")] * 2)
    rec = await check(SAMPLE, _call(), cfg=processing_cfg, profile="team")
    assert rec.state is RunState.COMPLETED
    assert UNNAMED not in [f.evidence for f in rec.findings]
