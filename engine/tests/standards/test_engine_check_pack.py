"""CRL-217: a rule's `engine_check` in a pack, a profile, `pack validate` and `pack diff`."""

import json

import pytest
from pydantic import ValidationError

from corelata.cli import main
from corelata.standards.loader import PackError, load_pack, pack_hash, validate_pack
from corelata.standards.schema import (
    ForbiddenTerms,
    MaxSentenceWords,
    PatternCheck,
    RuleOverride,
    SectionScope,
)
from tests.standards.test_loader import RULE, write_pack

FORBID = {"kind": "forbidden_terms", "terms": ["probably"], "scope": "key_judgments"}
CHECKED = {**RULE, "id": "test.r.2", "engine_check": FORBID}
PRIOR = {"checkability": "advisory", "evidence_required": "Compare with the earlier reports."}


def _errors(tmp_path, rules=None, profiles=None) -> list[str]:
    write_pack(tmp_path, "base", rules=rules or [RULE, CHECKED], profiles=profiles)
    return [i.message for i in validate_pack("base", packs_dir=tmp_path) if i.level == "error"]


def _profile(**rules) -> dict:
    return {"team": {"name": "team", "extends": "base", "rules": rules}}


def test_a_rule_with_a_check_loads_and_snapshots_it(tmp_path):
    write_pack(tmp_path, "base", rules=[RULE, CHECKED])
    pack = load_pack("base", packs_dir=tmp_path)
    check = pack.rule("test.r.2").engine_check
    assert isinstance(check, ForbiddenTerms) and check.terms == ["probably"]
    assert pack.rule("test.r.1").engine_check is None
    dumped = pack.model_dump(mode="json")
    assert dumped["rules"][1]["engine_check"] == FORBID
    assert "engine_check" not in dumped["rules"][0]
    assert validate_pack("base", packs_dir=tmp_path) == []


def test_each_kind_and_scope_loads(tmp_path):
    checks = [
        FORBID,
        {"kind": "required_terms", "terms": ["Assessed"], "scope": "report", "fix": "Say it."},
        {"kind": "pattern", "pattern": r"\bTBD\b", "case_sensitive": True, "scope": "report"},
        {"kind": "max_sentence_words", "max": 30, "scope": {"section": "Outlook"}},
        {"kind": "section_required", "scope": {"section": "Outlook"}},
    ]
    rules = [{**RULE, "id": f"test.k.{n}", "engine_check": c} for n, c in enumerate(checks)]
    write_pack(tmp_path, "base", rules=rules)
    pack = load_pack("base", packs_dir=tmp_path)
    assert [r.engine_check.kind for r in pack.rules] == [c["kind"] for c in checks]
    assert [r.model_dump(mode="json")["engine_check"] for r in pack.rules] == checks
    assert isinstance(pack.rule("test.k.3").engine_check, MaxSentenceWords)
    assert pack.rule("test.k.4").engine_check.scope == SectionScope(section="Outlook")
    assert isinstance(pack.rule("test.k.2").engine_check, PatternCheck)


@pytest.mark.parametrize(
    ("check", "message"),
    [
        ({"kind": "spelling", "scope": "report"}, "does not match any of the expected tags"),
        ({**FORBID, "kind": None}, "kind"),
        ({"kind": "pattern", "pattern": "(a+)+$", "scope": "report"}, "pattern refused"),
        ({"kind": "pattern", "pattern": ".*", "scope": "report"}, "repeats without a bound"),
        ({"kind": "pattern", "pattern": "a{1,}", "scope": "report"}, "pattern refused"),
        ({"kind": "pattern", "pattern": "(?=x)", "scope": "report"}, "pattern refused"),
        ({"kind": "pattern", "pattern": r"(a)\1", "scope": "report"}, "pattern refused"),
        ({"kind": "pattern", "pattern": "a" * 201, "scope": "report"}, "201 characters"),
        ({"kind": "pattern", "pattern": "(?:a?){30}", "scope": "report"}, "10000 ways"),
        ({**FORBID, "terms": []}, "at least 1 item"),
        ({**FORBID, "terms": ["  "]}, "should match pattern"),
        ({**FORBID, "scope": "everything"}, "scope"),
        ({**FORBID, "scope": {"section": ""}}, "scope"),
        ({**FORBID, "extra": 1}, "Extra inputs are not permitted"),
        ({"kind": "max_sentence_words", "max": 0, "scope": "report"}, "greater than or equal"),
        ({"kind": "section_required", "scope": "report"}, "SectionScope"),
    ],
)
def test_validate_refuses_a_bad_check(tmp_path, check, message):
    [error] = _errors(tmp_path, rules=[RULE, {**CHECKED, "engine_check": check}])
    assert error.startswith("test.r.2.yaml: engine_check") and message in error


def test_validate_refuses_a_check_on_an_advisory_rule(tmp_path):
    [error] = _errors(tmp_path, rules=[{**CHECKED, "checkability": "advisory"}])
    assert "rule 'test.r.2' is advisory and cannot carry an engine_check" in error
    prior = {**CHECKED, "with_prior_reports": PRIOR}  # advisory when a run has earlier reports
    [error] = _errors(tmp_path / "p", rules=[prior])
    assert "is advisory and cannot carry an engine_check" in error


@pytest.mark.parametrize(
    "override",
    [
        {"id": "test.r.2", "checkability": "advisory"},
        {"id": "test.r.2", "with_prior_reports": PRIOR},
        {"id": "test.r.1", "checkability": "advisory", "engine_check": FORBID},
    ],
)
def test_validate_refuses_a_profile_that_makes_a_checked_rule_advisory(tmp_path, override):
    [error] = _errors(tmp_path, profiles=_profile(override=[override]))
    assert error.startswith(f"profile 'team' overrides rule '{override['id']}': ")
    assert "is advisory and cannot carry an engine_check" in error


def test_validate_refuses_a_profile_that_adds_an_unsafe_or_advisory_check(tmp_path):
    bad = {**RULE, "id": "team.r.1", "engine_check": {**FORBID, "kind": "regex"}}
    [error] = _errors(tmp_path, profiles=_profile(add=[bad]))
    assert error.startswith("team.yaml: rules.add.0.engine_check: Input tag 'regex'")
    advisory = {**RULE, "id": "team.r.1", "checkability": "advisory", "engine_check": FORBID}
    [error] = _errors(tmp_path / "a", profiles=_profile(add=[advisory]))
    assert "is advisory and cannot carry an engine_check" in error


@pytest.mark.parametrize("value", [0, 1, True, "off", {"kind": "pattern", "pattern": "a+"}])
def test_an_override_takes_a_whole_check_or_false(value):
    with pytest.raises(ValidationError):
        RuleOverride.model_validate({"id": "test.r.1", "engine_check": value})


def test_a_profile_sets_replaces_clears_or_keeps_a_check(tmp_path):
    """Acceptance 6: a team's profile overrides or turns off a check; `disable` drops the rule
    and its check with it."""
    longer = {"kind": "max_sentence_words", "max": 25, "scope": "report"}
    profiles = {
        name: {"name": name, "extends": "base", "rules": rules}
        for name, rules in {
            "sets": {"override": [{"id": "test.r.1", "engine_check": longer}]},
            "replaces": {"override": [{"id": "test.r.2", "engine_check": longer}]},
            "clears": {"override": [{"id": "test.r.2", "engine_check": False}]},
            "keeps": {"override": [{"id": "test.r.2", "severity": "minor"}]},
            "disables": {"disable": ["test.r.2"]},
        }.items()
    }
    write_pack(tmp_path, "base", rules=[RULE, CHECKED], profiles=profiles)
    assert validate_pack("base", packs_dir=tmp_path) == []
    base = load_pack("base", packs_dir=tmp_path)

    def check(profile: str, rule: str = "test.r.2"):
        pack = load_pack("base", packs_dir=tmp_path, profile=profile)
        return pack.rule(rule).model_dump(mode="json").get("engine_check")

    assert check("sets", "test.r.1") == longer and check("sets") == FORBID
    assert check("replaces") == longer
    assert check("clears") is None
    keeps = load_pack("base", packs_dir=tmp_path, profile="keeps")
    assert keeps.rule("test.r.2").engine_check == base.rule("test.r.2").engine_check
    assert load_pack("base", packs_dir=tmp_path, profile="disables").rule_ids() == ["test.r.1"]
    hashes = {pack_hash(load_pack("base", packs_dir=tmp_path, profile=p)) for p in profiles}
    assert len(hashes | {pack_hash(base)}) == 6


def test_a_pack_without_checks_hashes_as_before(tmp_path):
    """Acceptance 5: `engine_check: null` and no key at all load, dump and hash alike."""
    write_pack(tmp_path, "plain", rules=[RULE])
    write_pack(tmp_path / "n", "plain", rules=[{**RULE, "engine_check": None}])
    plain = load_pack("plain", packs_dir=tmp_path)
    assert plain.model_dump() == load_pack("plain", packs_dir=tmp_path / "n").model_dump()
    assert pack_hash(plain) == pack_hash(load_pack("plain", packs_dir=tmp_path / "n"))


def test_pack_diff_shows_a_changed_check(tmp_path, capsys):
    """Acceptance 6: `pack diff` names the check's changed fields."""
    profiles = _profile(
        override=[{"id": "test.r.2", "engine_check": {**FORBID, "terms": ["probably", "may"]}}]
    )
    write_pack(tmp_path, "base", rules=[RULE, CHECKED], profiles=profiles)
    side = str(tmp_path / "base")
    assert main(["pack", "diff", side, side, "--profile-right", "team", "--json"]) == 3
    diff = json.loads(capsys.readouterr().out)
    [changed] = diff["rules_changed"]
    assert changed["id"] == "test.r.2"
    assert changed["changes"] == [
        {"field": "engine_check.terms added", "before": None, "after": ["may"]}
    ]


def test_a_check_loads_on_a_rule_an_extending_pack_defines(tmp_path):
    write_pack(tmp_path, "base", rules=[RULE])
    write_pack(tmp_path, "child", rules=[CHECKED], extends="base", template=None, lexicon=None)
    assert load_pack("child", packs_dir=tmp_path).rule("test.r.2").engine_check is not None


def test_a_pack_error_names_the_rule_file(tmp_path):
    write_pack(tmp_path, "base", rules=[{**CHECKED, "engine_check": {"kind": "x"}}])
    with pytest.raises(PackError, match="test.r.2.yaml: engine_check"):
        load_pack("base", packs_dir=tmp_path)


PROCESSING = {"kind": "processing_statement"}


def test_a_processing_check_loads_only_on_a_minor_rule(tmp_path):
    """CRL-278: what it asks for the writer cannot give, so a failure must not send the draft
    back; an override that would is refused too."""
    minor = {**CHECKED, "severity": "minor", "engine_check": PROCESSING}
    write_pack(tmp_path, "base", rules=[RULE, minor])
    pack = load_pack("base", packs_dir=tmp_path)
    assert pack.model_dump(mode="json")["rules"][1]["engine_check"] == PROCESSING
    for n, severity in enumerate(("major", "blocking")):
        [error] = _errors(tmp_path / str(n), rules=[RULE, {**minor, "severity": severity}])
        assert "rule 'test.r.2' carries a processing_statement check and must be minor" in error
    [error] = _errors(tmp_path / "s", rules=[RULE, {**minor, "engine_check": FORBID | PROCESSING}])
    assert "engine_check" in error  # it takes no scope and no terms


@pytest.mark.parametrize(
    "override",
    [
        {"id": "test.r.2", "severity": "major"},
        {"id": "test.r.1", "engine_check": PROCESSING},  # a major rule
    ],
)
def test_a_profile_cannot_give_a_processing_check_another_severity(tmp_path, override):
    minor = {**CHECKED, "severity": "minor", "engine_check": PROCESSING}
    [error] = _errors(tmp_path, rules=[RULE, minor], profiles=_profile(override=[override]))
    assert error.startswith(f"profile 'team' overrides rule '{override['id']}': ")
    assert "must be minor" in error
