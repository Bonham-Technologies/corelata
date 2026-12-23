"""The writer (spec §4.4): structured report from template, rules and cited units."""

from collections.abc import Callable, Sequence
from typing import Any

from corelata.assumptions import reply_errors
from corelata.config import EvidenceQuotes
from corelata.hypotheses import reply_errors as matrix_errors
from corelata.schema import (
    Alternative,
    AlternativeCore,
    Finding,
    ReportBody,
    Source,
    SourceEntry,
    UnmarkedReportBody,
    reliability_tier,
)
from corelata.schema.ranking import RankedUnit
from corelata.stages.context import StageContext, estimate_tokens
from corelata.stages.marking import apply_marking
from corelata.stages.prior import prior_report_entry
from corelata.stages.report_schema import report_output_type
from corelata.stages.stated import apply_stated


def report_schema(
    ctx: StageContext, claim_ids: Sequence[str] = (), *, derived: bool = False
) -> dict[str, Any]:
    """The writer's and conveyor's per-call schema (R-M12-1), with `Claim.quotes` unless
    `pipeline.evidence_quotes` is `off` (CRL-93), the source details and source summary the pack
    asks for (CRL-96), and `changes_from_previous` when the run read earlier accepted reports
    (CRL-97), the handling marking unless the lexicon orders its markings (CRL-169), the key
    assumptions and indicators the template asks for (CRL-147), and the hypotheses matrix it asks
    for (CRL-149), its id lists drawn from `claim_ids` (the conveyor's draft) when given.
    `derived` (the writer's, CRL-232) asks each claim whether it states a derived figure. A
    claim's likelihood term is null or one of the lexicon's (CRL-310); its synonyms are not
    offered, because the claim records the term of its band."""
    return report_output_type(
        ctx.index.refs(),
        [s.id for s in ctx.sources],
        quotes=ctx.evidence_quotes is not EvidenceQuotes.OFF,
        access_terms=ctx.pack.lexicon.source_access,
        summary=ctx.pack.source_summary,
        prior_run_ids=[r.run_id for r in ctx.prior_reports],
        marking=not ctx.pack.lexicon.orders_markings,
        assumptions=ctx.pack.assumptions,
        indicators=ctx.pack.indicators,
        hypotheses=ctx.pack.hypotheses_matrix,
        claim_ids=claim_ids if ctx.pack.hypotheses_matrix else (),
        derived=derived,
        likelihood_terms=[t.term for t in ctx.pack.lexicon.likelihood],
    ).model_json_schema()


def reply_type(ctx: StageContext) -> type[ReportBody]:
    """The type a writer or conveyor reply is parsed as: `ReportBody`, or without its handling
    marking when the engine sets it (CRL-169)."""
    return UnmarkedReportBody if ctx.pack.lexicon.orders_markings else ReportBody


def tier_note(source: Source, note: str) -> str:
    """`note` with the source's Coglossa reliability tier in front unless it already names it
    (CRL-96: a Coglossa source's note shows its tier by default)."""
    tier = reliability_tier(source)
    if tier is None or f"tier {tier}".casefold() in note.casefold():
        return note
    lead = f"Coglossa reliability tier {tier}."
    return f"{lead} {note}" if note else lead


def filled_entry(ctx: StageContext, entry: SourceEntry) -> SourceEntry:
    """`entry` as the engine completes it (CRL-96): a Coglossa source's reliability note names its
    tier; without the pack's source details the details are dropped. A date of information or
    origin is the writer's answer as given: ingest's hints are offered in the writer's payload
    (`ctx.source_payload`), and one the writer left blank stays blank."""
    source = next((s for s in ctx.sources if s.id == entry.source_id), None)
    if source is None:  # an unknown id: the validator reports it
        return entry
    changes: dict[str, str] = {"reliability_note": tier_note(source, entry.reliability_note)}
    if not ctx.pack.source_details:
        changes.update(date_of_information="", origin="", access="")
    if all(getattr(entry, k) == v for k, v in changes.items()):
        return entry
    return entry.model_copy(update=changes)


def shape_reply(ctx: StageContext, body: ReportBody) -> ReportBody:
    """A parsed writer or conveyor reply as the run keeps it. A reply's stray elements the run did
    not ask for are dropped, as the parser ignored the unknown keys before they existed: quotes
    with `evidence_quotes: off` (CRL-93), `changes_from_previous` when the run read no earlier
    report (CRL-97), the source details or summary the pack does not ask for (CRL-96), and key
    assumptions or indicators the template has no section for (CRL-147), and the hypotheses
    matrix without its section (CRL-149); source entries are completed (`filled_entry`).
    Otherwise `body` unchanged."""
    changes: dict[str, Any] = {}
    if ctx.evidence_quotes is EvidenceQuotes.OFF and any(c.quotes for c in body.claims):
        changes["claims"] = [c.model_copy(update={"quotes": []}) for c in body.claims]
    if not ctx.prior_reports and body.changes_from_previous:
        changes["changes_from_previous"] = []
    if body.source_summary is not None and not ctx.pack.source_summary:
        changes["source_summary"] = None
    if body.assumptions and not ctx.pack.assumptions:
        changes["assumptions"] = []
    if body.indicators and not ctx.pack.indicators:
        changes["indicators"] = []
    if not ctx.pack.hypotheses_matrix:
        if body.main_judgment_evidence is not None:
            changes["main_judgment_evidence"] = None
        if any(
            a.consistent or a.inconsistent or a.no_discriminating_evidence
            for a in body.alternatives
        ):
            changes["alternatives"] = [
                Alternative.model_validate(a.model_dump(include=_CORE)) for a in body.alternatives
            ]
    sources = [filled_entry(ctx, e) for e in body.sources]
    if any(a is not b for a, b in zip(sources, body.sources, strict=True)):
        changes["sources"] = sources
    return body.model_copy(update=changes) if changes else body


# The fields an alternative has without the hypotheses matrix (CRL-149).
_CORE = set(AlternativeCore.model_fields)


def change_errors(ctx: StageContext, body: ReportBody) -> list[str]:
    """CRL-97: each entry of `changes_from_previous` names an earlier report the run read."""
    if not ctx.prior_reports:
        return []
    known = [r.run_id for r in ctx.prior_reports]
    return [
        f"changes_from_previous: '{ch.prior_run_id}' is not the run_id of an earlier report; "
        f"use one of {', '.join(known)}"
        for ch in body.changes_from_previous
        if ch.prior_run_id not in known
    ]


def quote_errors(ctx: StageContext, body: ReportBody) -> list[str]:
    """CRL-93: a quote names a unit of the run that its claim cites. Whether the words are in
    the unit is the engine's check at audit (icd203.tc.8), not a repair."""
    if ctx.evidence_quotes is EvidenceQuotes.OFF:
        return []
    errors = ctx.check_refs([q.ref for c in body.claims for q in c.quotes])
    for c in body.claims:
        for q in c.quotes:
            if ctx.index.has(q.ref) and q.ref not in c.evidence:
                errors.append(
                    f"claim '{c.id}' quotes '{q.ref}', which is not in its evidence; quote only "
                    "units the claim cites, or add the unit to its evidence"
                )
    return errors


def report_validator(ctx: StageContext) -> Callable[[ReportBody], list[str]]:
    allowed_markings = set(ctx.pack.lexicon.handling_markings)
    model_marks = not ctx.pack.lexicon.orders_markings  # else the engine sets it (CRL-169)
    limits = ctx.pack.template.key_judgments
    source_ids = [s.id for s in ctx.sources]
    known_sources = set(source_ids)
    lexicon_terms = ctx.pack.lexicon.terms()

    def validate(body: ReportBody) -> list[str]:
        errors = ctx.check_refs([r for c in body.claims for r in c.evidence])
        errors += quote_errors(ctx, body)
        errors += change_errors(ctx, body)
        if model_marks and body.handling_marking not in allowed_markings:
            errors.append(
                f"handling marking '{body.handling_marking}' is not allowed "
                f"(allowed: {', '.join(sorted(allowed_markings))})"
            )
        for c in body.claims:
            if c.likelihood_term is None or c.likelihood_term in lexicon_terms:
                continue
            band = ctx.pack.lexicon.band(c.likelihood_term)
            if band is not None:  # CRL-173: the text may use a synonym; the claim records its band
                errors.append(
                    f"likelihood term '{c.likelihood_term}' is another word for '{band}': set "
                    f"likelihood_term to '{band}'; the claim's text may use either"
                )
            else:
                errors.append(
                    f"likelihood term '{c.likelihood_term}' is not in the lexicon "
                    f"(allowed: {', '.join(sorted(lexicon_terms))})"
                )
        listed = {s.source_id for s in body.sources}
        counted: set[str] = set()
        for entry in body.sources:
            if entry.source_id not in known_sources:
                errors.append(f"unknown source id '{entry.source_id}' in sources")
            elif entry.source_id in counted:
                errors.append(f"duplicate source entry '{entry.source_id}'")
            counted.add(entry.source_id)
        errors += [
            f"source '{sid}' has no entry in sources" for sid in source_ids if sid not in listed
        ]
        n = len(body.key_judgments)
        if not limits.min <= n <= limits.max:
            errors.append(f"key judgments: {n} (allowed {limits.min}-{limits.max})")
        errors += source_reference_errors(ctx, body)
        errors += reply_errors(ctx.pack, body)  # CRL-147
        errors += matrix_errors(ctx.pack, body)  # CRL-149
        return errors

    return validate


def source_reference_errors(ctx: StageContext, body: ReportBody) -> list[str]:
    """CRL-96: each source entry's access is a lexicon term, and the source summary is present
    and names only the run's sources, when the pack asks for them."""
    errors: list[str] = []
    terms = ctx.pack.lexicon.source_access
    for entry in body.sources if terms else []:
        if entry.access not in terms:
            errors.append(
                f"source '{entry.source_id}': access '{entry.access}' is not in the lexicon "
                f"(allowed: {', '.join(terms)})"
            )
    if not ctx.pack.source_summary:
        return errors
    summary = body.source_summary
    if summary is None:
        return [
            *errors,
            "source_summary is missing: assess the sources together (strengths and weaknesses, "
            "the sources the key judgments depend on most, corroboration and conflict)",
        ]
    known = {s.id for s in ctx.sources}
    for name, ids in (
        ("key_sources", summary.key_sources),
        ("conflicting_sources", summary.conflicting_sources),
    ):
        errors += [
            f"unknown source id '{sid}' in source_summary.{name}" for sid in ids if sid not in known
        ]
    return errors


def select_writer_units(ctx: StageContext) -> list[str]:
    """Spec §7.4 (amended in M2): the gate's evidence first (each ref once), then every other
    unit of every non-digested source in document order. Ingest digests sources until the rest
    fit pipeline.writer_unit_budget_tokens, so normally nothing is cut; the budget stays as a
    safety cut, and the refs it leaves out are recorded on ctx.withheld_refs. Digested sources
    are represented by their digests, never by their units."""
    chosen = list(dict.fromkeys(r for r in ctx.gate_evidence if ctx.index.has(r)))
    seen = set(chosen)
    bpt = ctx.bytes_per_token("writer")
    spent = sum(estimate_tokens(ctx.index.text(r), bpt) for r in chosen)
    budget = ctx.cfg.pipeline.writer_unit_budget_tokens
    withheld: list[str] = []
    for source in ctx.sources:
        if source.id in ctx.digests:
            continue
        for ref in source.refs():
            if ref in seen:
                continue
            cost = estimate_tokens(ctx.index.text(ref), bpt)
            if withheld or spent + cost > budget:  # once cut, the rest of the order is cut too
                withheld.append(ref)
                continue
            chosen.append(ref)
            seen.add(ref)
            spent += cost
    ctx.withheld_refs = withheld
    return chosen


def select_ranked_units(ctx: StageContext, taken: set[str]) -> list[str]:
    """CRL-171: with a ranking, the units of digested sources the writer reads in full beside their
    digests, so it can cite and quote the passage that matters: the highest scored first (then
    document order), skipping those already in `taken`, until the next would overrun
    `pipeline.ranking.writer_budget_tokens`; returned in document order. On the lexical fallback a
    unit that shares no term with the statement is never added. Their scores and ranks are left
    on `ctx.writer_ranked`. Without a ranking, none."""
    ctx.writer_ranked = []
    ranking = ctx.ranking
    if ranking is None:
        return []
    candidates: list[tuple[float, int, str]] = []
    position = 0
    for source in ctx.sources:
        if source.id not in ctx.digests:
            continue
        for ref in source.refs():
            score = ranking.scores.get(ref, 0.0)
            if ref not in taken and (ranking.method == "ranker" or score > 0):
                candidates.append((-score, position, ref))
            position += 1
    candidates.sort()
    bpt = ctx.bytes_per_token("writer")
    budget = ctx.cfg.pipeline.ranking.writer_budget_tokens
    spent = 0
    chosen: list[tuple[int, str]] = []
    for rank, (neg, pos, ref) in enumerate(candidates, start=1):
        cost = estimate_tokens(ctx.index.text(ref), bpt)
        if spent + cost > budget:
            break
        spent += cost
        chosen.append((pos, ref))
        ctx.writer_ranked.append(RankedUnit(ref=ref, score=round(-neg, 6), rank=rank))
    return [ref for _, ref in sorted(chosen)]


def writer_units(ctx: StageContext) -> list[str]:
    """Every unit the writer reads in full: `select_writer_units`, then the ranked units of
    digested sources (CRL-171; none without a ranker)."""
    refs = select_writer_units(ctx)
    return refs + select_ranked_units(ctx, set(refs))


async def run_writer(
    ctx: StageContext, *, iteration: int, prior: ReportBody | None, findings: list[Finding]
) -> ReportBody:
    check = report_validator(ctx)
    # CRL-139: a rerun's first draft reads the reviewer's disputed claims as its findings
    reviewer = iteration == 0 and bool(ctx.reviewer_findings)
    if reviewer:
        findings = [*ctx.reviewer_findings, *findings]
    # once: it leaves the budget's cut on ctx.withheld_refs and the ranked units on
    # ctx.writer_ranked
    units = writer_units(ctx)
    parsed = await ctx.runner.run(
        role="writer",
        model_key=ctx.model_key("writer"),
        prompt_id="writer",
        prompt_vars={
            "tone": ctx.pack.tone,
            "section_order": ctx.pack.template.section_order,
            "iteration": iteration,
            "extra_guidance": ctx.extra_guidance,
            "evidence_quotes": ctx.evidence_quotes.value,
            "source_details": ctx.pack.source_details,
            "source_summary": ctx.pack.source_summary,
            "assumptions": ctx.pack.assumptions,
            "indicators": ctx.pack.indicators,
            "hypotheses_matrix": ctx.pack.hypotheses_matrix,
            "prior_reports": bool(ctx.prior_reports),
            # CRL-206: the run's, not the iteration's, so the latest prompt is the same at every
            # iteration; every earlier version shows the paragraph at iteration 0 only
            "reviewer_findings": bool(ctx.reviewer_findings),
            "source_overlap": bool(ctx.overlap_payload()),
        },
        payload={
            "task": "writer",
            "value_statement": ctx.value_statement,
            "template": ctx.pack.template.model_dump(),
            "rules": [r.model_view() for r in ctx.pack.rules_for("writer")],
            "lexicon": ctx.pack.lexicon.model_view(),
            "digests": ctx.digest_payload(),
            "units": ctx.unit_payload(units),
            "gate_evidence": list(ctx.gate_evidence),
            "sources": ctx.source_payload(),
            **ctx.overlap_payload(),
            **prior_reports_payload(ctx),
            "prior_draft": None if prior is None else prior.model_dump(),
            "findings": [f.model_dump() for f in findings],
            "extra_guidance": ctx.extra_guidance,
            "iteration": iteration,
            **quotes_mode(ctx),
        },
        output_type=reply_type(ctx),
        schema=report_schema(ctx, derived=True),
        validate=check,
    )
    ctx.read_refs.update(units)  # CRL-213: only once the writer answered
    ctx.writer_digested = set(ctx.digests)  # CRL-220: the digests this draft's writer had
    return keep_stated(ctx, answered(shape_reply(ctx, parsed)))


def answered(body: ReportBody) -> ReportBody:
    """`body` with every claim's `derived` marker answered (CRL-232): a writer on a server that
    does not enforce the schema (`json_object`, `none`) may leave it out or send null, and a new
    draft's claim then reads as not derived. Only a stored record, a structured claim or an
    edited sentence has no answer, and only for those does the figure check read the wording."""
    if all(c.derived is not None for c in body.claims):
        return body
    claims = [
        c if c.derived is not None else c.model_copy(update={"derived": False}) for c in body.claims
    ]
    return body.model_copy(update={"claims": claims})


def keep_stated(ctx: StageContext, body: ReportBody) -> ReportBody:
    """`body` with the analyst's stated source values written over the model's (CRL-138), and
    with the handling marking the engine derives from the sources' stated markings and those of
    the earlier reports the writer read (and, on a return's rerun, of the returned report), when
    the lexicon orders them (CRL-169); what was
    overwritten is left on `ctx.stated_overrides`, and how the marking was set on `ctx.marking`,
    for the stage's trace output."""
    body, ctx.stated_overrides = apply_stated(ctx.sources, ctx.pack, body)
    body, ctx.marking = apply_marking(
        ctx.sources, ctx.pack.lexicon, body, ctx.prior_reports, ctx.returned
    )
    return body


def prior_reports_payload(ctx: StageContext) -> dict[str, Any]:
    """The payload's `prior_reports` key (CRL-97), absent when the run read no earlier report so
    that payload is unchanged. The auditor's payload carries the same key."""
    if not ctx.prior_reports:
        return {}
    return {"prior_reports": [prior_report_entry(r) for r in ctx.prior_reports]}


def quotes_mode(ctx: StageContext) -> dict[str, str]:
    """The payload's `evidence_quotes` key, absent with `off` so that payload is unchanged."""
    if ctx.evidence_quotes is EvidenceQuotes.OFF:
        return {}
    return {"evidence_quotes": ctx.evidence_quotes.value}
