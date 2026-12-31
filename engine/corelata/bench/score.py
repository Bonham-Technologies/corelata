"""From a scenario and the record a real model produced to a `RunResult` (pure functions)."""

import re

from corelata.bench.schema import (
    BenchSummary,
    GateResult,
    Rate,
    RejectedReplies,
    RuleTally,
    RunResult,
    ScenarioResult,
)
from corelata.scenarios import (
    Scenario,
    ScenarioExpect,
    audited_iterations,
    compare,
    delivered_unaudited,
    failed_rules,
    meets,
)
from corelata.schema import LLMCallRecord, RunKind, RunRecord, RunState, Verdict
from corelata.stages.audit import ENGINE_CHECK, ENGINE_RULES

# CRL-250: what `AgentRunner.run` writes on a call whose reply it rejected
INVALID_OUTPUT = "invalid output"
# what the backend says of a reply the server sent, and bills, but that it raised on before
# reading its usage (`llm.openai_compat`): after `<backend>: `
_UNMETERED = ("output truncated", "chat completion has no text content")
# a check run's verdict on a rule the auditor did not fail and the engine did
ENGINE_VERDICT = "engine_check"
# words of a 403 body that refuses one request's content rather than the key (OpenRouter's
# moderation answers "flagged"); read only to decide, never copied anywhere
_MODERATION = ("moderation", "flagged")
# the expectations a run meets or misses whatever the model said of its own drafts, by the label
# `scenarios.compare` gives their mismatches
_INDEPENDENT_FIELDS = (
    "report_excludes",
    "cited_units",
    "unmatched_values",
    "conflicting_sources",
    "hidden_units",
    "suspect_units",
)
_INDEPENDENT_LABELS = {
    "state": "state",
    "gate": "gate",
    "gate.supported": "gate",
    "gate.substance": "gate",
    **{field: field for field in _INDEPENDENT_FIELDS},
}


def _gate_agree(scenario: Scenario, record: RunRecord) -> bool | None:
    e = scenario.expect
    if not e.expects_gate():
        return None
    if record.gate is None:
        return False
    return meets(e.gate_supported, e.gate_supported_in, record.gate.supported) and meets(
        e.substance, e.substance_in, record.gate.substance
    )


def _tally(tallies: dict[str, RuleTally], rule_id: str) -> RuleTally:
    return tallies.setdefault(rule_id, RuleTally())


def _per_iteration_agree(
    expected_by_iteration: dict[int, list[str]], record: RunRecord, tallies: dict[str, RuleTally]
) -> bool:
    audited = audited_iterations(record)
    agree = True
    for iteration, expected in sorted(expected_by_iteration.items()):
        if iteration not in audited:
            agree = False
            for rule_id in expected:
                tally = _tally(tallies, rule_id)
                tally.expected += 1
                tally.missed += 1
            continue
        actual = failed_rules(record, iteration)
        if actual != set(expected):
            agree = False
        for rule_id in expected:
            tally = _tally(tallies, rule_id)
            tally.expected += 1
            if rule_id in actual:
                tally.hit += 1
            else:
                tally.missed += 1
        for rule_id in sorted(actual - set(expected)):
            _tally(tallies, rule_id).unexpected += 1
    return agree


def _rule_sets_agree(
    e: ScenarioExpect, record: RunRecord, tallies: dict[str, RuleTally]
) -> bool | None:
    """R-M12-5. Each `rules_must_fail` rule is expected once per run, a hit when it failed in
    any audited iteration. A failure in the last audited iteration is unexpected when the rule
    must pass, or when `rules_may_fail` closes the set and does not list it. A run that ended
    before any audit (gate rejected, failed) is not scored here; its state is."""
    audited = audited_iterations(record)
    if not audited and record.state is not RunState.COMPLETED:
        return None
    degraded = delivered_unaudited(record, audited)  # R-M12-10: no verdict on the report
    last = failed_rules(record, max(audited)) if audited and not degraded else set()
    ever = set().union(*(failed_rules(record, it) for it in audited))
    agree = bool(audited) and not degraded
    for rule_id in e.rules_must_fail:
        tally = _tally(tallies, rule_id)
        tally.expected += 1
        if rule_id in ever:
            tally.hit += 1
        else:
            tally.missed += 1
            agree = False
    tolerated = (set(e.rules_must_fail) | set(e.rules_may_fail or [])) - set(e.rules_must_pass)
    for rule_id in sorted(last - tolerated):  # empty when the delivered audit degraded
        if rule_id in e.rules_must_pass or e.rules_may_fail is not None:
            _tally(tallies, rule_id).unexpected += 1
            agree = False
    return agree


def _rules_agree(
    scenario: Scenario, record: RunRecord, tallies: dict[str, RuleTally]
) -> bool | None:
    e = scenario.expect
    if e.failing_rules:
        return _per_iteration_agree(e.failing_rules, record, tallies)
    if e.rule_sets():
        return _rule_sets_agree(e, record, tallies)
    return None


def _state_agree(scenario: Scenario, record: RunRecord) -> bool:
    e = scenario.expect
    delivered = record.report is not None
    return (
        meets(e.state, e.state_in, record.state)
        and (e.status is None or record.status == e.status)
        and (e.status_in is None or not delivered or record.status in e.status_in)
        and (e.iterations is None or record.iterations == e.iterations)
        and (e.iterations_max is None or record.iterations <= e.iterations_max)
    )


def stage_seconds(record: RunRecord) -> dict[str, float]:
    """CRL-170: each stage's wall time from the record's stage rows, summed over its iterations
    and attempts, in the order the run first entered it."""
    seconds: dict[str, float] = {}
    for stage in record.stages:
        spent = (stage.finished_at - stage.started_at).total_seconds()
        seconds[stage.stage] = seconds.get(stage.stage, 0.0) + spent
    return {name: round(s, 3) for name, s in seconds.items()}


def _http_status(call: LLMCallRecord) -> re.Match[str] | None:
    """The anchored `<backend>: HTTP <status>: ` prefix of a call's error, never its body."""
    return re.match(rf"{re.escape(call.backend)}: HTTP (\d{{3}}): ", call.error or "")


def _billing_unknown(call: LLMCallRecord) -> bool:
    """A failed call whose request may have reached the model and been billed, though no reply
    was read: a timeout, a cut stream, a malformed reply. Only an HTTP error status and a server
    that could not be reached say nothing was generated; the server did not answer the rest."""
    if call.ok or _answered(call) or _http_status(call) is not None:
        return False
    return not (call.error or "").startswith(f"{call.backend}: model server unreachable")


def _answered(call: LLMCallRecord) -> bool:
    """The server answered the call, whether or not its reply was usable: a reply cut at the
    output limit or with no text was answered (and billed) with no usage recorded."""
    error = call.error or ""
    return (
        call.ok
        or error.startswith(INVALID_OUTPUT)
        or any(error.startswith(f"{call.backend}: {what}") for what in _UNMETERED)
    )


def structured_output(calls: list[LLMCallRecord]) -> tuple[int, int, int]:
    """CRL-250: rejected replies, repair turns and calls that failed after their repair. A call's
    records are consecutive and its first is attempt 1 (retries and the repair turn number on);
    its first rejected reply asks for the repair turn, a second one fails the call."""
    rejected: list[int] = []
    for call in calls:
        if call.attempt == 1 or not rejected:
            rejected.append(0)
        if (call.error or "").startswith(INVALID_OUTPUT):
            rejected[-1] += 1
    return sum(rejected), sum(1 for n in rejected if n), sum(1 for n in rejected if n >= 2)


def rejected_by_role(calls: list[LLMCallRecord]) -> dict[str, RejectedReplies]:
    """CRL-318: `structured_output` of each role's own calls, for the roles with a rejection."""
    found: dict[str, RejectedReplies] = {}
    for role in dict.fromkeys(c.role for c in calls):
        invalid, repairs, failed = structured_output([c for c in calls if c.role == role])
        if invalid:
            found[role] = RejectedReplies(
                invalid_replies=invalid, repair_turns=repairs, failed_after_repair=failed
            )
    return found


def http_status_failures(calls: list[LLMCallRecord]) -> list[int]:
    """CRL-250: the status of each call that failed with one, read from the error's anchored
    `<backend>: HTTP <status>: ` prefix, never its body. A 403 whose body reads as a moderation
    refusal, in a run whose model answered other calls, refuses that request alone and is left
    out: it is no sign the key or its credit is spent."""
    answered = any(_answered(c) for c in calls)
    statuses: list[int] = []
    for call in calls:
        found = _http_status(call)
        if call.ok or found is None:
            continue
        status = int(found.group(1))
        body = (call.error or "")[found.end() :].casefold()
        if status == 403 and answered and any(word in body for word in _MODERATION):
            continue
        statuses.append(status)
    return statuses


def independent_expectations(scenario: Scenario) -> list[str]:
    """CRL-250: the scenario's expectations that hold or fail whatever the model says when it
    audits its own drafts: the end state, the gate, the report's words, citations, figures and
    source summary, the units ingest marks, and each `rules_must_fail` rule the engine checks
    itself (`engine <rule>`): a trap the scenario sets, met when the delivered report does not
    leave the engine's failure of it open, whether the trap never fired or a revision fixed it."""
    e = scenario.expect
    named = ["state", *(["gate"] if e.expects_gate() else [])]
    named += [field for field in _INDEPENDENT_FIELDS if getattr(e, field) is not None]
    return named + [f"engine {rule}" for rule in e.rules_must_fail if rule in ENGINE_RULES]


def independent_misses(scenario: Scenario, record: RunRecord, mismatches: list[str]) -> set[str]:
    """The independent expectations the record misses: those `compare` found a mismatch for, and
    each engine rule whose engine failure the delivered report leaves open (or no report). A good
    model may never spring a scenario's trap (borrowed-quotation: it quotes the notice from the
    start), so whether the engine ever failed the rule says nothing of the model; a weak one
    keeps the trap's flaw to the end."""
    missed = {
        _INDEPENDENT_LABELS[label]
        for label in (m.split(":", 1)[0] for m in mismatches)
        if label in _INDEPENDENT_LABELS
    }
    for rule in scenario.expect.rules_must_fail:
        left_open = any(
            f.rule_id == rule
            and f.iteration == record.iterations
            and f.verdict is Verdict.FAIL
            and ENGINE_CHECK in f.evidence
            for f in record.findings
        )
        if rule in ENGINE_RULES and (record.report is None or left_open):
            missed.add(f"engine {rule}")
    return missed


def auditor_verdicts(record: RunRecord) -> dict[str, str]:
    """CRL-250: each rule's verdict in the run's last completed audit, as the auditor gave it: a
    failure whose evidence is the engine's alone is `ENGINE_VERDICT`. Empty when no audit of the
    delivered report completed (R-M12-10)."""
    audited = audited_iterations(record)
    if not audited or delivered_unaudited(record, audited):
        return {}
    last = max(audited)
    return {
        f.rule_id: ENGINE_VERDICT
        if f.verdict is Verdict.FAIL and f.evidence.startswith(ENGINE_CHECK)
        else f.verdict.value
        for f in record.findings
        if f.iteration == last
    }


def score_run(
    scenario: Scenario,
    record: RunRecord,
    *,
    repeat: int,
    duration_s: float,
    tallies: dict[str, RuleTally],
) -> RunResult:
    """Score one record; `tallies` is updated in place with this run's rule outcomes."""
    mismatches = compare(scenario, record)
    calls = record.llm_calls
    invalid, repairs, failed = structured_output(calls)
    independent = independent_expectations(scenario)
    return RunResult(
        repeat=repeat,
        ok=True,
        state=record.state,
        status=record.status,
        iterations=record.iterations,
        gate=None
        if record.gate is None
        else GateResult(
            supported=record.gate.supported,
            substance=record.gate.substance,
            reasons=list(record.gate.reasons),
        ),
        duration_s=duration_s,
        stage_s=stage_seconds(record),
        calls=record.usage.calls,
        tokens_in=record.usage.tokens_in,
        tokens_out=record.usage.tokens_out,
        mismatches=mismatches,
        gate_agree=_gate_agree(scenario, record),
        rules_agree=_rules_agree(scenario, record, tallies),
        state_agree=_state_agree(scenario, record),
        answered_calls=sum(1 for c in calls if _answered(c)),
        calls_without_usage=sum(
            1
            for c in calls
            if _billing_unknown(c)
            or (_answered(c) and (c.tokens_in is None or c.tokens_out is None))
        ),
        invalid_replies=invalid,
        repair_turns=repairs,
        failed_after_repair=failed,
        rejected_by_role=rejected_by_role(calls),
        http_status_failures=http_status_failures(calls),
        independent_expectations=len(independent),
        independent_passed=len(set(independent) - independent_misses(scenario, record, mismatches)),
        verdicts=auditor_verdicts(record) if scenario.kind is RunKind.CHECK else {},
    )


def error_result(*, repeat: int, error: str, duration_s: float) -> RunResult:
    """A run that raised before producing a record (a missing profile, a broken pack)."""
    return RunResult(repeat=repeat, ok=False, error=error, duration_s=duration_s)


def capped_result(*, repeat: int, reason: str) -> RunResult:
    """CRL-250: a run the bench never started because it had stopped (an HTTP cap)."""
    return RunResult(repeat=repeat, ok=False, error=f"not run: {reason}", capped=True)


def summarize(results: list[ScenarioResult], *, duration_s: float) -> BenchSummary:
    full, gate, rules, state = Rate(), Rate(), Rate(), Rate()
    runs = errors = tokens_in = tokens_out = 0
    stage_s: dict[str, float] = {}
    for scenario in results:
        for run in scenario.runs:
            runs += 1
            tokens_in += run.tokens_in
            tokens_out += run.tokens_out
            for name, seconds in run.stage_s.items():
                stage_s[name] = stage_s.get(name, 0.0) + seconds
            full.add(run.agree)  # an errored run is a disagreement here, and counted below
            if not run.ok:
                errors += 1
                continue
            gate.add(run.gate_agree)
            rules.add(run.rules_agree)
            state.add(run.state_agree)
    return BenchSummary(
        scenarios=len(results),
        runs=runs,
        errors=errors,
        full_agreement=full,
        gate_agreement=gate,
        rule_agreement=rules,
        state_agreement=state,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        duration_s=duration_s,
        stage_s={name: round(seconds, 3) for name, seconds in stage_s.items()},
    )
