"""CRL-217: the exact checks a standards owner adds to a pack's rules, applied at audit."""

import json
import time

import pytest

from corelata.checks import PATTERN_CUT, checked_rules, engine_check_problems, pattern_cut_lines
from corelata.schema import Finding, ReportBody, Source, SourceStatement, Verdict
from corelata.stages.audit import (
    ENGINE_CHECK,
    WORDING_RULE,
    apply_engine_checks,
    auditor_payload,
    engine_only_findings,
    run_auditor,
)
from corelata.stages.convey import run_conveyor
from corelata.stages.edits import CARRIED_CHECK_ONLY, merge_findings
from corelata.stages.write import run_writer
from corelata.standards.loader import load_pack, pack_hash
from corelata.standards.patterns import MAX_SENTENCE
from corelata.standards.schema import ResolvedPack, Rule
from corelata.testing.sources import coglossa_source, text_source
from tests.stages.test_audit import lenient_reply
from tests.standards.test_loader import RULE

BASE = load_pack("icd203-base")


def _draft(**changes) -> ReportBody:
    body = {
        "title": "Varna port outlook",
        "handling_marking": "UNCLASSIFIED",
        "key_judgments": [
            {
                "text": "Varna will likely expand. Shippers gain.",
                "confidence": "moderate",
                "claim_ids": ["c0"],
            },
            {"text": "Rail links will probably lag.", "confidence": "low", "claim_ids": ["c1"]},
        ],
        "scope_note": "This covers 2025 only.",
        "sources": [],
        "analysis": [
            {
                "heading": "Capacity",
                "paragraphs": [
                    {
                        "text": "Capacity rose. Traffic rose 40 percent at Varna.",
                        "claim_ids": ["c0"],
                    }
                ],
            },
            {
                "heading": "  OUTLOOK ",
                "paragraphs": [
                    {"text": "Growth may continue, per CASE-1234.", "claim_ids": ["c1"]},
                    {"text": "Watch the state bank.", "claim_ids": []},
                ],
            },
        ],
        "alternatives": [
            {"hypothesis": "Growth stalls.", "assessment": "Perhaps not.", "claim_ids": ["c1"]}
        ],
        "gaps_and_indicators": ["No data on rail."],
        "claims": [
            {"id": "c0", "text": "Capacity rose.", "kind": "fact", "evidence": ["src1/u1"]},
            {"id": "c1", "text": "Growth may continue.", "kind": "fact", "evidence": ["src1/u2"]},
        ],
    }
    return ReportBody.model_validate(body | changes)


def _pack(*checks: dict, **rule) -> ResolvedPack:
    """The base pack with one checked rule per check, `test.c.1`, `test.c.2` ..."""
    added = [
        Rule.model_validate({**RULE, "id": f"test.c.{n}", **rule, "engine_check": check})
        for n, check in enumerate(checks, start=1)
    ]
    rules = sorted([*BASE.rules, *added], key=lambda r: r.id)
    return BASE.model_copy(update={"rules": rules})


def _problems(check: dict, draft: ReportBody | None = None) -> tuple[list[str], list[str], str]:
    pack = _pack(check)
    found, fix = engine_check_problems(pack, draft or _draft())["test.c.1"]
    return found.problems, found.claim_ids, fix


def test_forbidden_terms_name_the_sentence_and_the_text_as_written():
    check = {"kind": "forbidden_terms", "terms": ["probably", "may"], "scope": "report"}
    problems, ids, fix = _problems(check)
    assert problems == [
        "key judgment 2 uses 'probably' in \"Rail links will probably lag.\"",
        "section 'OUTLOOK' uses 'may' in \"Growth may continue, per CASE-1234.\"",
    ]
    assert ids == ["c1"]
    assert fix == "Reword each sentence named without the term it uses."


def test_terms_match_whole_words_ignoring_case_and_spacing():
    check = {"kind": "forbidden_terms", "terms": ["state  BANK", "rose"], "scope": "report"}
    problems, _, _ = _problems(check)
    assert problems == [
        "section 'Capacity' uses 'rose' in \"Capacity rose.\"",
        "section 'Capacity' uses 'rose' in \"Traffic rose 40 percent at Varna.\"",
        "section 'OUTLOOK' uses 'state bank' in \"Watch the state bank.\"",
    ]
    whole = {"kind": "forbidden_terms", "terms": ["lik"], "scope": "key_judgments"}
    assert _problems(whole)[0] == []  # not inside "likely"


def test_a_scope_narrows_where_a_check_looks():
    kjs = {"kind": "forbidden_terms", "terms": ["Varna"], "scope": "key_judgments"}
    assert _problems(kjs)[0] == ["key judgment 1 uses 'Varna' in \"Varna will likely expand.\""]
    section = {"kind": "forbidden_terms", "terms": ["Varna"], "scope": {"section": "capacity"}}
    assert _problems(section)[:2] == (
        ["section 'Capacity' uses 'Varna' in \"Traffic rose 40 percent at Varna.\""],
        ["c0"],
    )
    report = {"kind": "forbidden_terms", "terms": ["Varna"], "scope": "report"}
    assert [p.split(" uses")[0] for p in _problems(report)[0]] == [
        "the title",
        "key judgment 1",
        "section 'Capacity'",
    ]
    absent = {"kind": "forbidden_terms", "terms": ["Varna"], "scope": {"section": "Rail"}}
    assert _problems(absent)[0] == []


def test_the_report_scope_reads_every_part_of_the_report():
    draft = _draft(
        source_summary={
            "strengths_and_weaknesses": "Weak ZEBRA reporting.",
            "key_sources": [],
            "corroboration": "No ZEBRA corroboration.",
            "conflicting_sources": [],
        },
        claims=[
            {"id": "c0", "text": "Capacity rose.", "kind": "assumption", "evidence": ["s/u1"]},
            {"id": "c1", "text": "Growth may continue.", "kind": "fact", "evidence": ["s/u2"]},
        ],
        assumptions=[{"claim_id": "c0", "if_wrong": "ZEBRA collapses."}],
        indicators=[{"text": "A ZEBRA order.", "moves": "judgment", "ref": 1}],
        scope_note="ZEBRA scope.",
        gaps_and_indicators=["", "ZEBRA gap."],
        alternatives=[{"hypothesis": "ZEBRA wins.", "assessment": "", "claim_ids": []}],
    )
    check = {"kind": "forbidden_terms", "terms": ["zebra"], "scope": "report"}
    problems, ids, _ = _problems(check, draft)
    assert [p.split(" uses")[0] for p in problems] == [
        "the scope note",
        "alternative 1",
        "gaps and indicators item 2",
        "the source summary",
        "the source summary",
        "the assumption entry for c0",
        "indicator 1",
    ]
    assert ids == ["c0"]


def test_a_pattern_names_the_sentence_and_the_matched_text():
    check = {"kind": "pattern", "pattern": r"\b[a-z]{4}-\d{2,6}\b", "scope": "report"}
    problems, ids, fix = _problems(check)
    assert problems == [
        "section 'OUTLOOK' matches the pattern with 'CASE-1234' in "
        '"Growth may continue, per CASE-1234."'
    ]
    assert (
        ids == ["c1"]
        and fix == "Reword each sentence named so it no longer matches the rule's pattern."
    )
    strict = {**check, "case_sensitive": True}
    assert _problems(strict)[0] == []
    empty = {"kind": "pattern", "pattern": r"(?:zzz)?", "scope": "report"}
    assert _problems(empty)[0] == []  # an empty match names no text


def test_a_pattern_reads_at_most_max_sentence_characters_of_a_sentence():
    """CRL-256: a sentence past the cap is read only up to it, and a check that found nothing
    in what it read is named as cut short, never passed silently."""
    check = {"kind": "pattern", "pattern": r"REF-\d{4}", "scope": "report"}
    pack = _pack(check)
    late = _draft(scope_note="a " * (MAX_SENTENCE // 2) + "per REF-1234.")
    assert engine_check_problems(pack, late)["test.c.1"][0].problems == []
    assert pattern_cut_lines(pack, late) == [
        f"{PATTERN_CUT}: rule test.c.1 read only the first {MAX_SENTENCE} characters of a "
        "sentence in the scope note"
    ]
    early = _draft(scope_note="Per REF-1234, " + "a " * (MAX_SENTENCE // 2) + ".")
    [problem] = engine_check_problems(pack, early)["test.c.1"][0].problems
    assert problem.startswith("the scope note matches the pattern with 'REF-1234'")
    assert pattern_cut_lines(pack, early) == []  # the sentence failed: nothing passed unread
    assert pattern_cut_lines(pack, _draft()) == []
    other = _pack({"kind": "forbidden_terms", "terms": ["ZEBRA"], "scope": "report"})
    assert pattern_cut_lines(other, late) == []  # only a pattern check is cut


def test_a_match_that_leans_on_the_cut_does_not_count():
    """`$` and `\\b` at the last character read would see the cut, not the sentence's end: a
    match there does not fail the sentence, which is cut short instead."""
    pack = _pack({"kind": "pattern", "pattern": r"a$", "scope": "report"})
    draft = _draft(scope_note="a" * MAX_SENTENCE + "bc.")
    assert engine_check_problems(pack, draft)["test.c.1"][0].problems == []
    assert pattern_cut_lines(pack, draft)[0].startswith(f"{PATTERN_CUT}: rule test.c.1 ")
    exact = _draft(scope_note="b" * (MAX_SENTENCE - 1) + "a")  # not past the cap: all read
    assert len(engine_check_problems(pack, exact)["test.c.1"][0].problems) == 1


def _fastest(do, times: int = 3) -> float:
    best = float("inf")
    for _ in range(times):
        started = time.perf_counter()
        do()
        best = min(best, time.perf_counter() - started)
    return best


def test_a_sentence_past_the_cap_costs_what_the_cap_does():
    """CRL-256: a sentence twenty times the cap, with no break, takes about as long to check as
    one at the cap, measured against each other on the same runner."""
    pack = _pack({"kind": "pattern", "pattern": r"(?:\w?){8}(?:\w{19})Z", "scope": "report"})
    at_cap, past = (_draft(scope_note="a" * n) for n in (MAX_SENTENCE, 20 * MAX_SENTENCE))
    baseline = _fastest(lambda: engine_check_problems(pack, at_cap))
    assert _fastest(lambda: engine_check_problems(pack, past)) < 3 * baseline + 0.01


def test_max_sentence_words_names_each_long_sentence():
    check = {"kind": "max_sentence_words", "max": 4, "scope": "key_judgments", "fix": "Be brief."}
    problems, ids, fix = _problems(check)
    assert problems == [
        'key judgment 2 has a sentence of 5 words, more than 4: "Rail links will probably lag."'
    ]
    assert ids == ["c1"] and fix == "Be brief."
    default = {"kind": "max_sentence_words", "max": 4, "scope": "report"}
    assert _problems(default)[2] == "Split or shorten each sentence named to at most 4 words."


def test_required_terms_are_looked_for_in_each_unit_of_the_scope():
    kjs = {"kind": "required_terms", "terms": ["will"], "scope": "key_judgments"}
    assert _problems(kjs)[:2] == ([], [])
    kjs = {"kind": "required_terms", "terms": ["Varna", "will"], "scope": "key_judgments"}
    problems, ids, fix = _problems(kjs)
    assert problems == ["key judgment 2 does not use 'Varna'"]
    assert ids == ["c1"] and fix == "Use each term named where the rule asks for it."
    report = {"kind": "required_terms", "terms": ["ZEBRA", "Varna"], "scope": "report"}
    assert _problems(report)[:2] == (["the report does not use 'ZEBRA'"], [])
    section = {"kind": "required_terms", "terms": ["bank"], "scope": {"section": "outlook"}}
    assert _problems(section)[0] == []
    section = {"kind": "required_terms", "terms": ["rail"], "scope": {"section": "outlook"}}
    assert _problems(section)[:2] == (["section 'OUTLOOK' does not use 'rail'"], ["c1"])
    missing = {"kind": "required_terms", "terms": ["rail"], "scope": {"section": "Rail"}}
    assert _problems(missing)[0] == ["the analysis has no section headed 'Rail'"]


def test_a_required_term_is_not_found_across_two_parts():
    """Each part is searched on its own: the report does not use "harbour cranes" when
    "harbour" ends the title and "Cranes" starts the first key judgment, nor a section "rail
    links" when "rail" ends one paragraph and "links" starts the next."""
    draft = _draft(title="Varna harbour")
    kj = draft.key_judgments[0].model_copy(update={"text": "Cranes will likely expand."})
    draft = draft.model_copy(update={"key_judgments": [kj, *draft.key_judgments[1:]]})
    report = {"kind": "required_terms", "terms": ["harbour cranes"], "scope": "report"}
    assert _problems(report, draft)[0] == ["the report does not use 'harbour cranes'"]
    paragraphs = [{"text": "Watch the rail", "claim_ids": []}, {"text": "links", "claim_ids": []}]
    draft = _draft(analysis=[{"heading": "Rail", "paragraphs": paragraphs}])
    section = {"kind": "required_terms", "terms": ["rail links"], "scope": {"section": "Rail"}}
    assert _problems(section, draft)[0] == ["section 'Rail' does not use 'rail links'"]


def test_section_required_names_a_missing_or_empty_section():
    check = {"kind": "section_required", "scope": {"section": "Outlook"}}
    assert _problems(check)[0] == []
    missing = {"kind": "section_required", "scope": {"section": "Rail"}}
    problems, ids, fix = _problems(missing)
    assert problems == ["the analysis has no section headed 'Rail'"] and ids == []
    assert fix == "Add an analysis section headed 'Rail' and write it."
    draft = _draft(analysis=[{"heading": "Rail", "paragraphs": [{"text": " ", "claim_ids": []}]}])
    assert _problems(missing, draft)[0] == ["the analysis section headed 'Rail' has no text"]


def test_a_pack_without_checks_has_none():
    assert checked_rules(BASE) == [] and engine_check_problems(BASE, _draft()) == {}


FORBID = {"kind": "forbidden_terms", "terms": ["probably"], "scope": "key_judgments"}


def _seed(pack: ResolvedPack, rule_id: str, verdict: Verdict, evidence: str = "") -> Finding:
    rule = pack.rule(rule_id)
    return Finding(
        rule_id=rule_id,
        verdict=verdict,
        evidence=evidence,
        severity=rule.severity.value,
        route_to=rule.route_to.value,
        iteration=0,
    )


def test_a_failing_check_fails_a_lenient_pass_with_the_rules_severity_and_route():
    pack = _pack(FORBID, severity="minor", route_to="conveyor")
    [f] = apply_engine_checks(_draft(), [_seed(pack, "test.c.1", Verdict.PASS, "ok")], pack)
    assert f.verdict is Verdict.FAIL and f.severity == "minor" and f.route_to == "conveyor"
    assert f.evidence == (
        f"{ENGINE_CHECK}key judgment 2 uses 'probably' in \"Rail links will probably lag.\""
    )
    assert f.claim_ids == ["c1"]
    assert f.recommendation == "Reword each sentence named without the term it uses."


def test_an_auditor_failure_keeps_its_text_with_the_checks_problems_added_once():
    pack = _pack(FORBID)
    own = _seed(pack, "test.c.1", Verdict.FAIL, "Hedged.").model_copy(
        update={"claim_ids": ["c0"], "recommendation": "Fix it."}
    )
    [f] = apply_engine_checks(_draft(), [own], pack)
    assert f.evidence == (
        f"Hedged.; {ENGINE_CHECK}key judgment 2 uses 'probably' in \"Rail links will probably "
        'lag."'
    )
    assert f.claim_ids == ["c0", "c1"] and f.recommendation == "Fix it."
    [again] = apply_engine_checks(_draft(), [f], pack)  # a second pass names nothing twice
    assert again.evidence == f.evidence


def _judgment_2(text: str) -> ReportBody:
    return _draft(
        key_judgments=[
            {"text": "Varna will likely expand.", "confidence": "moderate", "claim_ids": ["c0"]},
            {"text": text, "confidence": "low", "claim_ids": ["c1"]},
        ]
    )


def test_a_problem_inside_a_longer_one_is_still_named():
    """CRL-256: a second pass (CRL-168) names each problem the finding does not already name
    as one of its own, even when its text is part of a longer problem the finding names: a
    passage whose text holds another's is a different passage."""
    pack = _pack(FORBID)
    quoted = 'Rail links will probably lag." He agreed.'
    own = _seed(pack, "test.c.1", Verdict.FAIL, "Hedged.")
    [first] = apply_engine_checks(_judgment_2(quoted), [own], pack)
    longer = f"key judgment 2 uses 'probably' in \"{quoted}\""
    assert first.evidence == f"Hedged.; {ENGINE_CHECK}{longer}"
    both = _judgment_2(f"Rail links will probably lag. {quoted}")
    [again] = apply_engine_checks(both, [first], pack)
    shorter = "key judgment 2 uses 'probably' in \"Rail links will probably lag.\""
    assert shorter in longer  # the text the old containment test was fooled by
    assert again.evidence == f"{first.evidence}; {ENGINE_CHECK}{shorter}"
    [third] = apply_engine_checks(both, [again], pack)  # and then names nothing twice
    assert third.evidence == again.evidence


def test_a_passing_check_leaves_the_auditors_finding():
    pack = _pack({**FORBID, "terms": ["ZEBRA"]})
    seed = _seed(pack, "test.c.1", Verdict.PASS, "ok")
    assert apply_engine_checks(_draft(), [seed], pack) == [seed]


def test_a_check_on_an_engine_rule_adds_to_the_engines_own_problems():
    """A pack may check icd203.tc.2 too: the wording problems and the check's are one
    finding, with both fixes."""
    tc2 = BASE.rule(WORDING_RULE).model_copy(
        update={"engine_check": Rule.model_validate({**RULE, "engine_check": FORBID}).engine_check}
    )
    pack = BASE.model_copy(
        update={"rules": [tc2 if r.id == WORDING_RULE else r for r in BASE.rules]}
    )
    draft = _draft(
        key_judgments=[
            {
                "text": "We have high confidence it is likely.",
                "confidence": "high",
                "claim_ids": ["c0"],
            },
            {"text": "Rail links will probably lag.", "confidence": "low", "claim_ids": ["c1"]},
        ]
    )
    [f] = [x for x in engine_only_findings(draft, pack, 0) if x.rule_id == WORDING_RULE]
    assert "key judgment 1 puts a confidence level and a likelihood" in f.evidence
    assert "key judgment 2 uses 'probably'" in f.evidence
    assert f.recommendation.endswith("Reword each sentence named without the term it uses.")
    assert f.recommendation.startswith("Use only the lexicon's likelihood terms")


def test_an_incomplete_audit_still_fails_the_check():
    pack = _pack(FORBID)
    [f] = [x for x in engine_only_findings(_draft(), pack, 2) if x.rule_id != WORDING_RULE]
    assert f.rule_id == "test.c.1" and f.verdict is Verdict.FAIL and f.iteration == 2
    assert f.severity == "major" and f.route_to == "writer"
    passing = engine_only_findings(_draft(), _pack({**FORBID, "terms": ["ZEBRA"]}), 0)
    assert [x.rule_id for x in passing] == [WORDING_RULE]


def test_a_run_with_earlier_reports_keeps_the_check():
    pack = _pack(
        FORBID, with_prior_reports={"checkability": "verifiable", "evidence_required": "x"}
    )
    assert pack.for_run(prior_reports=True).rule("test.c.1").engine_check is not None
    assert pack.for_check().rule("test.c.1").engine_check is not None


async def test_run_auditor_applies_the_check_over_a_lenient_auditor(make_ctx, fake_backend):
    ctx = make_ctx()
    ctx.pack = _pack({"kind": "required_terms", "terms": ["ZEBRA"], "scope": "report"})
    draft = await run_writer(ctx, iteration=0, prior=None, findings=[])
    fake_backend.script("auditor", lenient_reply(ctx.pack))
    by_rule = {f.rule_id: f for f in (await run_auditor(ctx, iteration=0, draft=draft)).findings}
    check = by_rule["test.c.1"]
    assert check.verdict is Verdict.FAIL
    assert check.evidence == f"{ENGINE_CHECK}the report does not use 'ZEBRA'"


async def test_no_model_is_sent_a_rules_engine_check(make_ctx):
    """The writer and conveyor read the rule as written, without its check; the auditor's
    payload lists its own fields."""
    ctx = make_ctx()
    ctx.pack = _pack(FORBID, applies_to=["writer", "conveyor", "auditor"])
    draft = await run_writer(ctx, iteration=0, prior=None, findings=[])
    await run_conveyor(ctx, iteration=0, draft=draft, findings=[])
    sent = [r.request["messages"][1]["content"] for r in ctx.runner.log.records]
    assert len(sent) == 2
    for content in sent:
        rules = json.loads(content.split("\n", 1)[1])["rules"]
        assert "test.c.1" in [r["id"] for r in rules]
        assert all("engine_check" not in r for r in rules)
    payload = auditor_payload(ctx.pack, draft, [], ctx.value_statement)
    assert all("engine_check" not in r for r in payload["rules"])
    assert "probably" not in json.dumps(sent)


async def test_a_pack_without_checks_sends_byte_identical_requests_and_hashes_as_before(
    make_ctx,
):
    """Acceptance 5: a rule without `engine_check` dumps as before (no key), so the pack
    snapshots and hashes as it did and every request is the same; a check changes the hash
    but not the requests."""
    plain = Rule.model_validate(RULE)
    assert "engine_check" not in plain.model_dump(mode="json")
    assert Rule.model_validate({**RULE, "engine_check": None}).model_dump() == plain.model_dump()
    checked = _pack(FORBID, applies_to=["writer", "conveyor", "auditor"])
    unchecked = checked.model_copy(
        update={"rules": [r.model_copy(update={"engine_check": None}) for r in checked.rules]}
    )
    assert pack_hash(unchecked) != pack_hash(checked)
    assert pack_hash(BASE) == pack_hash(load_pack("icd203-base"))

    async def requests(pack) -> list[str]:
        ctx = make_ctx()
        ctx.pack = pack
        draft = await run_writer(ctx, iteration=0, prior=None, findings=[])
        await run_conveyor(ctx, iteration=0, draft=draft, findings=[])
        await run_auditor(ctx, iteration=0, draft=draft)
        return [json.dumps(r.request, sort_keys=True) for r in ctx.runner.log.records]

    assert await requests(unchecked) == await requests(checked)


@pytest.mark.parametrize(
    "snapshot_check", [{"kind": "pattern", "pattern": ".*", "scope": "report"}]
)
def test_a_snapshot_with_an_unsafe_pattern_does_not_rebuild(snapshot_check):
    dumped = _pack(FORBID).model_dump(mode="json")
    for rule in dumped["rules"]:
        if rule["id"] == "test.c.1":
            rule["engine_check"] = snapshot_check
    with pytest.raises(ValueError, match="repeats without a bound"):
        ResolvedPack.model_validate(dumped)
    dumped = _pack(FORBID).model_dump(mode="json")  # without the rules' examples (CRL-316)
    assert ResolvedPack.model_validate(dumped).model_dump(mode="json") == dumped


def test_a_problem_found_twice_is_named_once():
    paragraph = {"text": "Rail may lag.", "claim_ids": ["c1"]}
    draft = _draft(analysis=[{"heading": "Rail", "paragraphs": [paragraph, paragraph]}])
    check = {"kind": "forbidden_terms", "terms": ["may"], "scope": {"section": "rail"}}
    assert _problems(check, draft)[:2] == (
        ["section 'Rail' uses 'may' in \"Rail may lag.\""],
        ["c1"],
    )


def _edited_check(draft: ReportBody, pack: ResolvedPack, audited: list[Finding] | None):
    """The edited report's findings as the pipeline makes them (CRL-168): the delivered audit
    merged with any audit of the analyst's sentences, then the engine's checks."""
    delivered = engine_only_findings(_draft(), pack, 0)
    merged = merge_findings(pack, audited, delivered, carried={"c0", "c1"})
    findings = apply_engine_checks(draft, merged, pack)
    have = {f.rule_id for f in findings}
    findings += [f for f in engine_only_findings(draft, pack, 0) if f.rule_id not in have]
    return {f.rule_id: f for f in findings}["test.c.1"]


@pytest.mark.parametrize("audited", [False, True])
def test_an_edited_report_drops_a_check_failure_the_analyst_fixed(audited):
    """A delivered failure only the check made, naming no claim, is the engine's to repeat:
    an edit that adds the missing section clears it, and one that does not fails it again."""
    pack = _pack({"kind": "section_required", "scope": {"section": "Rail"}})
    fresh = [_seed(pack, "test.c.1", Verdict.PASS, "ok")] if audited else None
    rail = {"heading": "Rail", "paragraphs": [{"text": "Rail lags.", "claim_ids": []}]}
    fixed = _edited_check(_draft(analysis=[*_draft().model_dump()["analysis"], rail]), pack, fresh)
    if audited:
        assert fixed.verdict is Verdict.PASS and fixed.evidence == "ok"
    else:
        assert fixed.verdict is Verdict.NOT_APPLICABLE
        assert fixed.evidence == CARRIED_CHECK_ONLY
    again = _edited_check(_draft(), pack, fresh)
    assert again.verdict is Verdict.FAIL
    assert again.evidence == f"{ENGINE_CHECK}the analysis has no section headed 'Rail'"


@pytest.mark.parametrize("checked", [False, True])
def test_an_edited_report_keeps_an_engine_failure_on_a_rule_with_a_passing_check(checked):
    """A check on a rule the engine fails itself (icd203.tc.8) does not make the engine's own
    carried failure stale: the verifier's failure on carried claim c1 stands either way."""
    check = {"kind": "forbidden_terms", "terms": ["ZEBRA"], "scope": "report"}
    rules = [
        r.model_copy(
            update={
                "engine_check": Rule.model_validate({**RULE, "engine_check": check}).engine_check
            }
        )
        if checked and r.id == "icd203.tc.8"
        else r
        for r in BASE.rules
    ]
    pack = BASE.model_copy(update={"rules": rules})
    unsupported = {"c1": ["verifier: c1 not supported by src1/u2: no"]}
    delivered = engine_only_findings(_draft(), pack, 0, unsupported=unsupported)
    merged = merge_findings(pack, None, delivered, carried={"c0", "c1"})
    [f] = [f for f in apply_engine_checks(_draft(), merged, pack) if f.rule_id == "icd203.tc.8"]
    assert f.verdict is Verdict.FAIL and f.claim_ids == ["c1"]
    assert f.evidence == f"{ENGINE_CHECK}verifier: c1 not supported by src1/u2: no"


def _on_tc8(check: dict) -> ResolvedPack:
    """The base pack with `check` on icd203.tc.8, a rule the engine fails itself."""
    checked = Rule.model_validate({**RULE, "engine_check": check}).engine_check
    rules = [
        r.model_copy(update={"engine_check": checked}) if r.id == "icd203.tc.8" else r
        for r in BASE.rules
    ]
    return BASE.model_copy(update={"rules": rules})


@pytest.mark.parametrize("fixed", [True, False])
def test_an_edited_report_drops_a_check_failure_on_an_engine_rule_the_analyst_fixed(fixed):
    """On a rule the engine fails itself, a carried failure whose every problem is the pack
    check's is the engine's to repeat, as on any other checked rule."""
    pack = _on_tc8({"kind": "section_required", "scope": {"section": "Rail"}})
    delivered = engine_only_findings(_draft(), pack, 0)
    [carried] = [f for f in delivered if f.rule_id == "icd203.tc.8"]
    assert carried.evidence == f"{ENGINE_CHECK}the analysis has no section headed 'Rail'"
    rail = {"heading": "Rail", "paragraphs": [{"text": "Rail lags.", "claim_ids": []}]}
    edited = _draft(analysis=[*_draft().model_dump()["analysis"], rail]) if fixed else _draft()
    merged = merge_findings(pack, None, delivered, {"c0", "c1"}, delivered_body=_draft())
    [f] = [f for f in apply_engine_checks(edited, merged, pack) if f.rule_id == "icd203.tc.8"]
    if fixed:
        assert f.verdict is Verdict.NOT_APPLICABLE and f.evidence == CARRIED_CHECK_ONLY
    else:
        assert f.verdict is Verdict.FAIL and f.evidence == carried.evidence


def test_an_edited_report_keeps_an_engine_rules_failure_with_its_own_problems_in_it():
    """A carried failure on an engine rule that also names the engine's own problems stands."""
    pack = _on_tc8({"kind": "section_required", "scope": {"section": "Rail"}})
    unsupported = {"c1": ["verifier: c1 not supported by src1/u2: no"]}
    delivered = engine_only_findings(_draft(), pack, 0, unsupported=unsupported)
    [carried] = [f for f in delivered if f.rule_id == "icd203.tc.8"]
    assert "verifier: c1" in carried.evidence and "no section headed 'Rail'" in carried.evidence
    merged = merge_findings(pack, None, delivered, {"c0", "c1"}, delivered_body=_draft())
    [f] = [f for f in merged if f.rule_id == "icd203.tc.8"]
    assert f.verdict is Verdict.FAIL and f.evidence == carried.evidence


def test_a_failing_check_on_an_engine_rule_never_hides_the_engines_own_problems():
    """A check on icd203.tc.8 adds to the verifier's failure; it never replaces it."""
    pack = _on_tc8({"kind": "section_required", "scope": {"section": "Rail"}})
    unsupported = {"c1": ["verifier: c1 not supported by src1/u2: no"]}
    seed = _seed(pack, "icd203.tc.8", Verdict.PASS)
    [f] = apply_engine_checks(_draft(), [seed], pack, unsupported=unsupported)
    assert f.verdict is Verdict.FAIL and f.claim_ids == ["c1"]
    assert f.evidence == (
        f"{ENGINE_CHECK}verifier: c1 not supported by src1/u2: no; "
        f"{ENGINE_CHECK}the analysis has no section headed 'Rail'"
    )


PROCESSING = {"kind": "processing_statement"}


def _transcript(source_id: str = "src1", **stated) -> Source:
    return text_source(source_id, "Text.", name="call.vtt").model_copy(
        update={"format": "vtt", "stated": SourceStatement(**stated)}
    )


def test_a_transcript_nobody_described_fails_the_processing_check():
    """CRL-278: ingest names the tool for OCR and Coglossa, so only a transcript can lack one."""
    pack = _pack({**PROCESSING, "fix": "Ask the desk."}, PROCESSING, severity="minor")
    scan = text_source("src3", "Text.").model_copy(update={"provenance": {"ocr_pages": [1]}})
    described = _transcript("src2", processing="Whisper")
    sources = [_transcript(), described, scan, coglossa_source("src4"), text_source("src5", "x")]
    checked = engine_check_problems(pack, _draft(), sources)
    found, fix = checked["test.c.2"]
    assert found.problems == [
        "source src1 (call.vtt) has no processing statement naming the tool that transcribed it"
    ]
    assert found.claim_ids == [] and fix.startswith("State the source's processing")
    assert checked["test.c.1"][1] == "Ask the desk."
    assert engine_check_problems(pack, _draft(), sources[1:])["test.c.2"][0].problems == []
    # None: the check does not apply (a check of an outside report)
    assert engine_check_problems(pack, _draft())["test.c.2"][0].problems == []


def test_an_edited_report_repeats_a_processing_failure_only_while_it_holds():
    """Carried as its own evidence, it is dropped and made again from the delivered run's
    sources, on a rule the engine fails itself too."""
    rules = [
        Rule.model_validate({**r.model_dump(), "severity": "minor", "engine_check": PROCESSING})
        if r.id == "icd203.tc.8"
        else r
        for r in BASE.rules
    ]
    pack = BASE.model_copy(update={"rules": rules})
    delivered = [
        f
        for f in engine_only_findings(_draft(), pack, 0, sources=[_transcript()])
        if f.rule_id == "icd203.tc.8"
    ]
    assert delivered[0].evidence.startswith(f"{ENGINE_CHECK}source src1 (call.vtt)")
    [merged] = merge_findings(
        pack, None, delivered, {"c0", "c1"}, _draft(), sources=[_transcript()]
    )
    assert merged.verdict is Verdict.NOT_APPLICABLE and merged.evidence == CARRIED_CHECK_ONLY
    [again] = apply_engine_checks(_draft(), [merged], pack, sources=[_transcript()])
    assert again.verdict is Verdict.FAIL and again.evidence == delivered[0].evidence
