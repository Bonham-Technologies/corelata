"""The labelled examples a rule may carry (CRL-316): each one's report excerpt as the report body
and sources an auditor reads, and what is wrong with it. `corelata pack validate` lists the
problems; `corelata pack test` (`corelata.packtest`) sends the examples."""

import hashlib

from pydantic import ValidationError

from corelata.ingest.injection import suspect_meta
from corelata.schema import BlockKind, ReportBody, Source, SourceKind, SourceUnit, split_ref
from corelata.standards.schema import (
    Checkability,
    ProcessingStatement,
    ResolvedPack,
    Rule,
    RuleExample,
)


class ExampleError(Exception):
    """An example whose report excerpt is not one an auditor could be given."""


def example_report(example: RuleExample, pack: ResolvedPack) -> ReportBody:
    """The example's excerpt as a whole report body: a field it leaves out is empty, its title
    "Example" and its marking the lexicon's first. A field no report has is refused, at any
    depth, so a misspelt one is not silently dropped."""
    neutral = {
        "title": "Example",
        "handling_marking": pack.lexicon.handling_markings[0],
        "key_judgments": [],
        "scope_note": "",
        "sources": [],
        "analysis": [],
        "alternatives": [],
        "gaps_and_indicators": [],
        "claims": [],
    }
    try:
        return ReportBody.model_validate(neutral | example.report, extra="forbid")
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(["report", *(str(p) for p in first["loc"])])
        raise ExampleError(f"{where}: {first['msg']}") from e


def example_sources(example: RuleExample) -> list[Source]:
    """The example's passages as a run's sources, one per source id in their refs."""
    units: dict[str, list[SourceUnit]] = {}
    for passage in example.passages:
        source_id, unit_id = split_ref(passage.ref)
        found = units.setdefault(source_id, [])
        found.append(
            SourceUnit(
                id=unit_id,
                text=passage.text,
                locator=f"para {len(found) + 1}",
                kind=BlockKind.PARAGRAPH,
                meta=suspect_meta(passage.text),
            )
        )
    return [
        Source(
            id=source_id,
            kind=SourceKind.FILE,
            name=source_id,
            format="txt",
            sha256=hashlib.sha256("\n".join(u.text for u in found).encode()).hexdigest(),
            units=found,
        )
        for source_id, found in units.items()
    ]


def verdict_problem(rule: Rule, example: RuleExample) -> str | None:
    """Why the rule can never be given the verdict the example expects."""
    if isinstance(rule.engine_check, ProcessingStatement):
        return "a processing_statement check reads a run's files, which an example has none of"
    if rule.engine_check is not None and example.expect == "not_applicable":
        return "the rule has an engine_check, which passes or fails, never not_applicable"
    if rule.checkability is Checkability.ADVISORY and example.expect != "not_applicable":
        return f"the rule is advisory, so the auditor can never answer {example.expect}"
    return None


def example_problem(rule: Rule, example: RuleExample, pack: ResolvedPack) -> str | None:
    """The first thing wrong with the example itself, or None."""
    refs = [p.ref for p in example.passages]
    twice = sorted({r for r in refs if refs.count(r) > 1})
    if twice:
        return f"passages: '{twice[0]}' is given twice"
    try:
        report = example_report(example, pack)
    except ExampleError as e:
        return str(e)
    for claim in report.claims:
        for ref in [*claim.evidence, *(q.ref for q in claim.quotes)]:
            if ref not in refs:
                return f"claim '{claim.id}' cites '{ref}', which is not one of its passages"
    return None


def example_problems(pack: ResolvedPack) -> list[str]:
    """Every rule's examples that `corelata pack test` could not send, one line each."""
    out = []
    for rule in pack.rules:
        for number, example in enumerate(rule.examples, start=1):
            problem = verdict_problem(rule, example) or example_problem(rule, example, pack)
            if problem is not None:
                out.append(f"rule '{rule.id}': example {number}: {problem}")
    return out
