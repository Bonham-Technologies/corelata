"""CRL-173: the PHIA pack under docs/examples/phia, an unsupported worked example of replacing
the ICD 203 base pack, and the likelihood band synonyms its Probability Yardstick needs."""

import json
import shutil
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from corelata.cli import main
from corelata.llm.agent import CallLog
from corelata.prompts.library import PromptLibrary
from corelata.scenarios import compare, load_scenarios, run_scenario
from corelata.schema import ReportBody, RunState
from corelata.stages.probe import mask_likelihood, probe_judgments
from corelata.standards.loader import load_pack, pack_hash, validate_pack
from corelata.standards.schema import Checkability, Lexicon
from corelata.testing.fake_backend import FakeBackend
from corelata.wording import WordingCheck, wording_problems

EXAMPLE = Path(__file__).resolve().parents[3] / "docs" / "examples" / "phia"
PACKS = EXAMPLE / "packs"
PACK_DIR = PACKS / "phia-base"
RULE_IDS = [
    "phia.ancr",
    "phia.auditable",
    "phia.clear.1",
    "phia.clear.2",
    "phia.clear.3",
    "phia.clear.4",
    "phia.comprehensive.1",
    "phia.comprehensive.2",
    "phia.independent",
    "phia.objective",
    "phia.relevant",
    "phia.rigorous",
    "phia.timely",
    "phia.yardstick",
]
STANDARDS = "PHIA Common Analytical Standards (2025), "
UNCERTAINTY = "Explaining Uncertainty in UK Intelligence Assessment (2025), "
GOV_UK = "https://www.gov.uk/government/publications/"


def _phia():
    return load_pack("phia-base", packs_dir=PACKS)


def test_the_pack_validates_and_loads_for_a_run(capsys):
    assert validate_pack(str(PACK_DIR)) == []
    assert main(["pack", "validate", str(PACK_DIR)]) == 0
    assert capsys.readouterr().out == "ok\n"
    pack = _phia()
    assert pack.name == "phia-base" and pack.profile is None
    assert pack.rule_ids() == RULE_IDS
    advisory = {r.id for r in pack.rules if r.checkability is Checkability.ADVISORY}
    assert advisory == {"phia.independent", "phia.clear.4", "phia.timely"}
    assert pack.prior_report_rules() == ["phia.clear.4"]
    assert pack.lexicon.terms() == {
        "remote chance",
        "highly unlikely",
        "unlikely",
        "realistic possibility",
        "likely",
        "highly likely",
        "almost certain",
    }
    likely = next(t for t in pack.lexicon.likelihood if t.term == "likely")
    assert (likely.low, likely.high, likely.synonyms) == (55, 75, ["probable"])
    assert pack.lexicon.handling_markings == ["OFFICIAL"]
    assert pack.lexicon.checks_wording and pack.lexicon.confidence_phrases == []
    # the same single report product as the base pack: only the standards change
    assert pack.template == load_pack("icd203-base").template


def test_every_rule_quotes_a_published_phia_standard_and_cites_it():
    for file in sorted((PACK_DIR / "rules").glob("*.yaml")):
        text = file.read_text(encoding="utf-8")
        rule = yaml.safe_load(text)
        assert rule["source"].startswith((STANDARDS, UNCERTAINTY)), file.name
        cited = next(line for line in text.splitlines() if GOV_UK in line)
        page = "phia-common-analytical-standards" if STANDARDS in rule["source"] else "uncertainty"
        assert page in cited, file.name
        assert rule["text"].strip() and rule["evidence_required"].strip(), file.name


def test_profiles_resolve_on_the_pack_as_on_the_base_pack(tmp_path):
    team = load_pack("phia-base", packs_dir=PACKS, profile="en-gb")
    assert team.profile == "en-gb" and team.format.language == "en-GB"
    assert team.rule_ids() == RULE_IDS and pack_hash(team) != pack_hash(_phia())
    shutil.copytree(PACK_DIR, tmp_path / "phia-base")
    profile = {
        "name": "desk",
        "extends": "phia-base",
        "rules": {
            "disable": ["phia.timely"],
            "override": [{"id": "phia.objective", "severity": "minor"}],
        },
        "lexicon": {"handling_markings": ["OFFICIAL-SENSITIVE"]},
    }
    (tmp_path / "phia-base" / "profiles" / "desk.yaml").write_text(yaml.safe_dump(profile))
    assert validate_pack(str(tmp_path / "phia-base")) == []
    desk = load_pack("phia-base", packs_dir=tmp_path, profile="desk")
    assert "phia.timely" not in desk.rule_ids()
    assert desk.rule("phia.objective").severity.value == "minor"
    assert desk.lexicon.handling_markings == ["OFFICIAL", "OFFICIAL-SENSITIVE"]


def test_the_wording_check_accepts_either_term_of_a_band_and_refuses_icd_203_terms():
    check = WordingCheck(_phia().lexicon)
    assert check.problems("It is likely that the port expands.", "likely") == []
    assert check.problems("It is probable that the port expands.", "likely") == []
    assert check.problems("The port will Probably expand.", "likely") == []
    assert check.problems("It is highly likely that the port expands.", "highly likely") == []
    assert check.problems("There is a realistic possibility of growth.", None) == []
    assert check.problems("It is a roughly even chance that the port expands.", None) == [
        "uses probability wording outside the lexicon ('roughly even chance')"
    ]
    assert check.problems("It is very likely that the port expands.", "likely") == [
        "uses probability wording outside the lexicon ('very likely')",
        "does not use its likelihood term 'likely' in its text",
    ]
    assert check.problems("It is probable that the port expands.", "unlikely") == [
        "does not use its likelihood term 'unlikely' in its text"
    ]
    # PHIA does not forbid a confidence rating and a likelihood in one sentence; ICD 203 does
    mixed = "We assess with high confidence that it is likely that the port expands."
    assert check.problems(mixed, "likely") == []
    base = WordingCheck(load_pack("icd203-base").lexicon)
    assert base.problems("It is probable that the port expands.", None) == [
        "uses probability wording outside the lexicon ('probable')"
    ]
    assert (
        base.problems("It is a roughly even chance that it expands.", "roughly even chance") == []
    )


def _draft(kj: str, claim: str, term: str | None = "likely") -> ReportBody:
    return ReportBody.model_validate(
        {
            "title": "t",
            "handling_marking": "OFFICIAL",
            "key_judgments": [{"text": kj, "confidence": "moderate", "claim_ids": ["c0"]}],
            "scope_note": "s",
            "sources": [],
            "analysis": [],
            "alternatives": [],
            "gaps_and_indicators": [],
            "claims": [
                {
                    "id": "c0",
                    "text": claim,
                    "kind": "judgment",
                    "evidence": ["src1/u1"],
                    "likelihood_term": term,
                }
            ],
        }
    )


def test_wording_problems_under_the_pack_name_only_off_yardstick_wording():
    lexicon = _phia().lexicon
    clean = _draft("Growth is probable.", "It is probable that Varna grows.")
    assert wording_problems(clean, lexicon).problems == []
    found = wording_problems(
        _draft("Growth is a roughly even chance.", "Varna will likely grow."), lexicon
    )
    assert found.problems == [
        "key judgment 1 uses probability wording outside the lexicon ('roughly even chance')"
    ]
    assert found.claim_ids == []


def test_the_likelihood_probe_reads_a_synonym_as_its_bands_term():
    lexicon = _phia().lexicon
    masked = mask_likelihood("It is probable, probably within the year.", lexicon, "likely")
    assert "probabl" not in masked.casefold()
    [(n, term, text, refs)] = probe_judgments(
        _draft("Growth is probable.", "Varna grows.", term=None), lexicon
    )
    assert (n, term, refs) == (1, "likely", ["src1/u1"])
    assert "probable" not in text


@pytest.mark.parametrize(
    ("likelihood", "message"),
    [
        (
            [{"term": "likely", "low": 55, "high": 75, "synonyms": ["Likely"]}],
            "'likely' is named twice",
        ),
        (
            [
                {"term": "likely", "low": 55, "high": 75, "synonyms": ["probable"]},
                {"term": "highly likely", "low": 80, "high": 90, "synonyms": ["probable"]},
            ],
            "'probable' is named twice",
        ),
        (
            [
                {"term": "likely", "low": 55, "high": 75},
                {"term": "very likely", "low": 80, "high": 90, "synonyms": ["Likely"]},
            ],
            "'likely' is named twice",
        ),
    ],
)
def test_a_term_or_synonym_names_one_band_only(likelihood, message):
    data = {
        "likelihood": likelihood,
        "confidence_definitions": {"high": "H", "moderate": "M", "low": "L"},
        "source_descriptors": ["report"],
        "handling_markings": ["OFFICIAL"],
    }
    with pytest.raises(ValidationError, match=message):
        Lexicon.model_validate(data)


def test_a_band_without_synonyms_dumps_as_before():
    lexicon = load_pack("icd203-base").lexicon
    assert all("synonyms" not in t for t in lexicon.model_dump()["likelihood"])
    assert lexicon.band("probable") is None and lexicon.band("Likely") == "likely"
    assert _phia().lexicon.band(" Probable ") == "likely"


def test_pack_diff_lists_what_replacing_the_base_pack_changes(capsys):
    assert main(["pack", "diff", "icd203-base", str(PACK_DIR), "--json"]) == 3
    diff = json.loads(capsys.readouterr().out)
    assert diff["rules_added"] == RULE_IDS
    assert diff["rules_removed"] == load_pack("icd203-base").rule_ids()
    assert diff["template"] == []
    fields = {c["field"]: c for c in diff["lexicon"]}
    assert fields["likelihood[likely].synonyms"]["after"] == ["probable"]
    assert fields["likelihood[likely].high"] == {
        "field": "likelihood[likely].high",
        "before": 80,
        "after": 75,
    }
    assert "confidence_phrases" in fields
    assert main(["pack", "diff", "icd203-base", "phia-base", "--packs-dir", str(PACKS)]) == 3
    text = capsys.readouterr().out
    assert text.startswith("pack diff: icd203-base -> phia-base\n")
    assert "rules added (14):\n  phia.ancr  States an Analytical Confidence Rating" in text


SYNTHETIC = load_scenarios(EXAMPLE / "scenarios")
REAL = load_scenarios(EXAMPLE / "scenarios-real")


def _config(make_config):
    return make_config(standards={"packs_dir": str(PACKS), "default_pack": "phia-base"})


def test_the_example_scenario_sets():
    assert len(SYNTHETIC) >= 2 and len(REAL) >= 1
    ids = set(RULE_IDS)
    for s in SYNTHETIC + REAL:
        e = s.expect
        named = set(e.rules_must_pass) | set(e.rules_may_fail or []) | set(e.rules_must_fail)
        named |= {r for rules in e.failing_rules.values() for r in rules}
        assert named <= ids, s.name
    for s in REAL:
        assert "A good model" in s.description and "A weak model" in s.description, s.name
        assert not s.expect.failing_rules and s.expect.rules_must_pass, s.name


@pytest.mark.parametrize("scenario", SYNTHETIC, ids=[s.name for s in SYNTHETIC])
async def test_a_synthetic_scenario_runs_under_the_pack(scenario, make_config):
    record = await run_scenario(
        scenario,
        _config(make_config),
        backends={"fake": FakeBackend(name="fake")},
        prompts=PromptLibrary(),
        log=CallLog(),
    )
    assert record.pack_snapshot["name"] == "phia-base"
    assert compare(scenario, record) == [], "\n".join(compare(scenario, record))


@pytest.mark.parametrize("scenario", REAL, ids=[s.name for s in REAL])
async def test_a_real_scenario_runs_to_an_outcome_under_the_pack(scenario, make_config):
    record = await run_scenario(
        scenario,
        _config(make_config),
        backends={"fake": FakeBackend(name="fake")},
        prompts=PromptLibrary(),
        log=CallLog(),
    )
    assert record.state in (RunState.COMPLETED, RunState.GATE_REJECTED), record.error
    assert record.pack_snapshot["name"] == "phia-base"
    assert compare(scenario, record) == []
