"""CRL-217: a pack's engine checks hold in a report run whose audit is incomplete and apply the
same way in a check run."""

import shutil

import pytest
import yaml

from corelata.llm.types import PermanentBackendError
from corelata.schema import RunState, Verdict
from corelata.standards.loader import BUILTIN_PACKS_DIR
from tests.standards.test_loader import RULE
from tests.test_check import check  # noqa: F401 (the check-run fixture)

BAD = "this is not JSON"  # four of them: two stage attempts, each a first try and a repair
REQUIRED = {"kind": "required_terms", "terms": ["ZEBRA"], "scope": "report"}
EVIDENCE = "engine check: the report does not use 'ZEBRA'"


@pytest.fixture
def team_cfg(make_config, tmp_path):
    """The base pack with a profile that adds a checked rule, `team.c.1`."""
    pack = tmp_path / "icd203-base"
    shutil.copytree(BUILTIN_PACKS_DIR / "icd203-base", pack)
    (pack / "profiles").mkdir()
    added = {**RULE, "id": "team.c.1", "severity": "major", "engine_check": REQUIRED}
    profile = {"name": "team", "extends": "icd203-base", "rules": {"add": [added]}}
    (pack / "profiles" / "team.yaml").write_text(yaml.safe_dump(profile))
    return make_config(standards={"packs_dir": str(tmp_path)})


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
