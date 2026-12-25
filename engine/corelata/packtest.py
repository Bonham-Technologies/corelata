"""`corelata pack test` (CRL-316): does the configured auditor give each labelled example of a
pack the verdict its rule should get? An example goes to `roles.auditor` in the request a run's
audit sends (`stages.audit.ask_auditor`), with the whole pack; only its own rule's verdict is read,
before the engine's checks are merged in, because it is the auditor's reading of the rule that is
under test. A rule with an `engine_check` is tested with that check and no model call."""

import asyncio
import itertools
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from corelata.checks import engine_check_problems
from corelata.config import CorelataConfig, EvidenceQuotes
from corelata.ingest.units import UnitIndex
from corelata.llm.agent import AgentRunner, CallLog, StructuredOutputError
from corelata.llm.types import Backend
from corelata.prompts.library import PromptLibrary
from corelata.schema import Quote, ReportBody, Verdict
from corelata.stages.audit import ask_auditor
from corelata.stages.context import StageContext
from corelata.standards.examples import (
    ExampleError,
    example_problem,
    example_report,
    example_sources,
    verdict_problem,
)
from corelata.standards.loader import pack_hash
from corelata.standards.schema import ResolvedPack, Rule, RuleExample

DEFAULT_FLOOR = 0.8
INVALID = "invalid"  # the auditor's reply was unusable, also after its repair turn


class ExampleResult(BaseModel):
    number: int  # its place in the rule's list, from 1
    expect: str
    answers: list[str]  # one per repeat, in order; `invalid` for an unusable reply

    @property
    def matched(self) -> int:
        return self.answers.count(self.expect)

    @property
    def disagreed(self) -> bool:
        return len(set(self.answers)) > 1


class RuleResult(BaseModel):
    rule_id: str
    checked_by: Literal["auditor", "engine"]
    examples: int
    answers: int
    matched: int
    agreement: float  # matched / answers
    disagreed: int  # examples whose repeats did not all give one answer
    met: bool  # agreement is at or over the floor
    results: list[ExampleResult]


class LeftOut(BaseModel):
    rule_id: str
    number: int
    reason: str


class PackTestReport(BaseModel):
    pack: str
    version: str
    profile: str | None
    pack_hash: str
    model: str  # the auditor's model, as the backend knows it
    repeat: int
    floor: float
    calls: int  # audits asked of the model; a repair turn adds a request to one
    rules: list[RuleResult]  # in pack order, the rules with an example that was tested
    untested: list[str]  # the other rules
    left_out: list[LeftOut]  # examples this pack or profile's rule can never answer
    met: bool


@dataclass
class _Plan:
    rule: Rule
    number: int
    example: RuleExample


def _plan(pack: ResolvedPack) -> tuple[list[_Plan], list[LeftOut]]:
    plan, left_out = [], []
    for rule in pack.rules:
        for number, example in enumerate(rule.examples, start=1):
            reason = verdict_problem(rule, example)
            if reason is not None:
                left_out.append(LeftOut(rule_id=rule.id, number=number, reason=reason))
                continue
            problem = example_problem(rule, example, pack)
            if problem is not None:
                raise ExampleError(f"rule '{rule.id}': example {number}: {problem}")
            plan.append(_Plan(rule=rule, number=number, example=example))
    if not plan:
        raise ExampleError(f"pack '{pack.name}' has no examples to test")
    return plan, left_out


def _quoted(report: ReportBody, example: RuleExample, mode: EvidenceQuotes) -> ReportBody:
    """The example as a run with this `evidence_quotes` would hold it, so one example serves
    every setting: no quotes when they are off, and otherwise the whole of each cited passage for
    a claim that gives none."""
    if mode is EvidenceQuotes.OFF:
        claims = [c.model_copy(update={"quotes": []}) for c in report.claims]
    else:
        text = {p.ref: p.text for p in example.passages}
        claims = [
            c
            if c.quotes
            else c.model_copy(update={"quotes": [Quote(ref=r, text=text[r]) for r in c.evidence]})
            for c in report.claims
        ]
    return report.model_copy(update={"claims": claims})


def _score(plan: list[_Plan], answers: list[list[str]], floor: float) -> list[RuleResult]:
    out = []
    pairs = zip(plan, answers, strict=True)
    for rule_id, group in itertools.groupby(pairs, key=lambda pair: pair[0].rule.id):
        members = list(group)
        results = [
            ExampleResult(number=p.number, expect=p.example.expect, answers=given)
            for p, given in members
        ]
        asked = sum(len(r.answers) for r in results)
        matched = sum(r.matched for r in results)
        engine = members[0][0].rule.engine_check is not None
        out.append(
            RuleResult(
                rule_id=rule_id,
                checked_by="engine" if engine else "auditor",
                examples=len(results),
                answers=asked,
                matched=matched,
                agreement=matched / asked,
                disagreed=sum(r.disagreed for r in results),
                met=matched / asked >= floor,
                results=results,
            )
        )
    return out


async def run_pack_test(
    cfg: CorelataConfig,
    pack: ResolvedPack,
    *,
    backends: dict[str, Backend],
    prompts: PromptLibrary,
    repeat: int = 1,
    concurrency: int = 1,
    floor: float = DEFAULT_FLOOR,
    progress: Callable[[str], None] = lambda line: None,
) -> PackTestReport:
    """Raises `ExampleError` when an example cannot be sent or the pack has none, before any
    call, and `BackendError` when the model server fails."""
    loaded_hash = pack_hash(pack)  # as a run's trace gives it, taken before `for_run`
    pack = pack.for_run(prior_reports=False)  # each rule as a run without earlier reports reads it
    plan, left_out = _plan(pack)
    runner = AgentRunner(cfg, backends, prompts, CallLog(store_io=False))
    model_key = cfg.roles.model_for("auditor")
    model = cfg.models[model_key].name or model_key
    asked = [p for p in plan if p.rule.engine_check is None]
    calls = len(asked) * repeat
    progress(f"{len(plan)} examples, {calls} audits to ask of {model}")
    slots = asyncio.Semaphore(concurrency)
    done = itertools.count(1)

    async def ask(p: _Plan) -> str:
        sources = example_sources(p.example)
        ctx = StageContext(
            cfg=cfg,
            runner=runner,
            pack=pack,
            sources=sources,
            index=UnitIndex.from_sources(sources),
            value_statement=p.example.value_statement,
        )
        draft = _quoted(example_report(p.example, pack), p.example, ctx.evidence_quotes)
        async with slots:
            try:
                out = await ask_auditor(ctx, draft)
            except StructuredOutputError:
                answer = INVALID
            else:
                answer = next(f.verdict.value for f in out.findings if f.rule_id == p.rule.id)
        progress(f"{next(done)}/{calls}: {p.rule.id} example {p.number}: {answer}")
        return answer

    def check(p: _Plan) -> str:
        found, _ = engine_check_problems(pack, example_report(p.example, pack))[p.rule.id]
        return Verdict.FAIL.value if found.problems else Verdict.PASS.value

    # one flat list, every repeat its own task, so the clean-up below reaches all of them
    tasks = [asyncio.ensure_future(ask(p)) for p in asked for _ in range(repeat)]
    try:
        replies = iter(await asyncio.gather(*tasks))
    finally:  # one failed call ends the test: the others are not left running
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    given = [
        [check(p)] if p.rule.engine_check is not None else list(itertools.islice(replies, repeat))
        for p in plan
    ]
    rules = _score(plan, given, floor)
    tested = {r.rule_id for r in rules}
    return PackTestReport(
        pack=pack.name,
        version=pack.version,
        profile=pack.profile,
        pack_hash=loaded_hash,
        model=model,
        repeat=repeat,
        floor=floor,
        calls=calls,
        rules=rules,
        untested=[rule_id for rule_id in pack.rule_ids() if rule_id not in tested],
        left_out=left_out,
        met=all(r.met for r in rules),
    )


def format_pack_test(report: PackTestReport) -> str:
    profile = f" profile {report.profile}" if report.profile else ""
    width = max(len(r.rule_id) for r in report.rules)
    lines = [
        f"pack {report.pack} {report.version}{profile}  auditor {report.model}  "
        f"repeat {report.repeat}  floor {report.floor:.0%}",
        f"{'rule':<{width}}  {'by':<7}  examples  agreement     repeats disagreed  floor",
    ]
    for r in report.rules:
        agreement = f"{r.matched}/{r.answers} ({r.agreement:.0%})"
        disagreed = f"{r.disagreed} of {r.examples}" if r.checked_by == "auditor" else "-"
        lines.append(
            f"{r.rule_id:<{width}}  {r.checked_by:<7}  {r.examples:>8}  {agreement:<12}  "
            f"{disagreed:<17}  {'met' if r.met else 'BELOW'}"
        )
    misses = [
        f"  {r.rule_id} example {e.number}: expected {e.expect}, got {', '.join(e.answers)}"
        for r in report.rules
        for e in r.results
        if e.matched < len(e.answers)
    ]
    if misses:
        lines += ["answers that did not match:", *misses]
    if report.left_out:
        lines.append("examples left out:")
        lines += [f"  {x.rule_id} example {x.number}: {x.reason}" for x in report.left_out]
    if report.untested:
        lines.append(f"rules with no example tested: {', '.join(report.untested)}")
    below = sum(not r.met for r in report.rules)
    lines.append(
        f"{len(report.rules) - below} of {len(report.rules)} tested rules met the floor. This "
        "scores the auditor's own verdict; in a run the engine's checks can also fail a rule."
    )
    return "\n".join(lines) + "\n"
