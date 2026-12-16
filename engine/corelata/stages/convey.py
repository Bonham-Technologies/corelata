"""The conveyance reviewer (spec §4.4): edits for the reader, may not touch evidence."""

from collections.abc import Callable

from corelata.config import EvidenceQuotes
from corelata.schema import Finding, ReportBody
from corelata.stages.context import StageContext
from corelata.stages.write import (
    keep_stated,
    reply_type,
    report_schema,
    report_validator,
    shape_reply,
)


def conveyor_validator(ctx: StageContext, draft: ReportBody) -> Callable[[ReportBody], list[str]]:
    base = report_validator(ctx)
    before = {c.id: c for c in draft.claims}
    quoting = ctx.evidence_quotes is not EvidenceQuotes.OFF

    def validate(body: ReportBody) -> list[str]:
        errors = base(body)
        after = {c.id: c for c in body.claims}
        if set(after) != set(before):
            errors.append(
                "claim set changed: the reviewer may reword claims, not add or remove them"
            )
        for cid, c in after.items():
            prev = before.get(cid)
            if prev is None:
                continue
            if set(prev.evidence) != set(c.evidence):
                errors.append(f"claim '{cid}' changed evidence")
            if prev.likelihood_term != c.likelihood_term:
                errors.append(f"claim '{cid}' changed likelihood term")
            if prev.kind is not c.kind:
                errors.append(f"claim '{cid}' changed kind")
            if quoting and prev.quotes != c.quotes:
                errors.append(f"claim '{cid}' changed quotes: keep every quote exactly as given")
        if ctx.prior_reports and _change_keys(body) != _change_keys(draft):
            errors.append(
                "changes_from_previous changed: the reviewer may reword an entry's explanation, "
                "not add, remove or reorder entries or change their prior_run_id, "
                "prior_judgment or change"
            )
        errors += _source_changes(ctx, draft, body)
        errors += _numbered_changes(ctx, draft, body)
        if ctx.pack.hypotheses_matrix and _matrix_keys(body) != _matrix_keys(draft):
            errors.append(
                "the hypotheses matrix changed: the reviewer may reword an alternative's "
                "hypothesis and assessment, not reorder the alternatives or change "
                "main_judgment_evidence or an alternative's consistent, inconsistent or "
                "no_discriminating_evidence"
            )
        return errors

    return validate


def _source_changes(ctx: StageContext, draft: ReportBody, body: ReportBody) -> list[str]:
    """CRL-96: the reviewer may reword the source summary, not change a source entry's date of
    information, origin or access, or which sources the summary names."""
    errors: list[str] = []
    before = {e.source_id: e for e in draft.sources}
    for entry in body.sources if ctx.pack.source_details else []:
        prev = before.get(entry.source_id)
        if prev is not None and entry.details() != prev.details():
            errors.append(
                f"source '{entry.source_id}' changed date_of_information, origin or access: "
                "keep them exactly as given"
            )
    old, new = draft.source_summary, body.source_summary
    if ctx.pack.source_summary and old is not None and new is not None:
        for name in ("key_sources", "conflicting_sources"):
            if set(getattr(old, name)) != set(getattr(new, name)):
                errors.append(f"source_summary.{name} changed: keep the sources it names")
    return errors


def _numbered_changes(ctx: StageContext, draft: ReportBody, body: ReportBody) -> list[str]:
    """CRL-147: the reviewer may reword an assumption's `if_wrong` and an indicator's text, not
    change what they name; and since they name key judgments and alternatives by number, it may
    not add, remove or reorder those (each is known by its confidence and claim ids)."""
    errors: list[str] = []
    if ctx.pack.assumptions and _assumption_keys(body) != _assumption_keys(draft):
        errors.append(
            "assumptions changed: the reviewer may reword an entry's if_wrong, not add, remove "
            "or reorder entries or change their claim_id or affects_key_judgments"
        )
    if ctx.pack.indicators and _indicator_keys(body) != _indicator_keys(draft):
        errors.append(
            "indicators changed: the reviewer may reword an indicator's text, not add, remove or "
            "reorder indicators or change their moves or ref"
        )
    numbered = (ctx.pack.assumptions and draft.assumptions) or (
        ctx.pack.indicators and draft.indicators
    )
    if numbered and _numbered_keys(body) != _numbered_keys(draft):
        errors.append(
            "key judgments or alternatives changed order: keep them in their order, with their "
            "confidence and claim ids, since assumptions and indicators refer to them by number"
        )
    return errors


def _assumption_keys(body: ReportBody) -> list[tuple[str, list[int]]]:
    return [(a.claim_id, a.affects_key_judgments) for a in body.assumptions]


def _indicator_keys(body: ReportBody) -> list[tuple[str, int]]:
    return [(i.moves.value, i.ref) for i in body.indicators]


def _numbered_keys(body: ReportBody) -> tuple[list[tuple[str, list[str]]], list[list[str]]]:
    return (
        [(kj.confidence.value, kj.claim_ids) for kj in body.key_judgments],
        [alt.claim_ids for alt in body.alternatives],
    )


def _matrix_keys(body: ReportBody) -> tuple[object, list[tuple[list[str], list[str], bool]]]:
    """What the conveyor may not change in the hypotheses matrix (CRL-149)."""
    main = body.main_judgment_evidence
    return (
        None if main is None else (main.consistent, main.inconsistent),
        [(a.consistent, a.inconsistent, a.no_discriminating_evidence) for a in body.alternatives],
    )


def _change_keys(body: ReportBody) -> list[tuple[str, str, str]]:
    """What the conveyor may not change in `changes_from_previous` (CRL-97)."""
    return [
        (ch.prior_run_id, ch.prior_judgment, ch.change.value) for ch in body.changes_from_previous
    ]


async def run_conveyor(
    ctx: StageContext, *, iteration: int, draft: ReportBody, findings: list[Finding]
) -> ReportBody:
    check = conveyor_validator(ctx, draft)
    parsed = await ctx.runner.run(
        role="conveyor",
        model_key=ctx.model_key("conveyor"),
        prompt_id="conveyor",
        prompt_vars={
            "tone": ctx.pack.tone,
            "heading_style": ctx.pack.format.heading_style,
            "findings": [f.model_dump() for f in findings],
            "evidence_quotes": ctx.evidence_quotes.value,
            "source_details": ctx.pack.source_details,
            "source_summary": ctx.pack.source_summary,
            "assumptions": ctx.pack.assumptions,
            "indicators": ctx.pack.indicators,
            "hypotheses_matrix": ctx.pack.hypotheses_matrix,
        },
        # CRL-247: what is the same on every pass of a run comes first and the draft, its
        # findings and the iteration last, so a server that caches prompt prefixes reuses the
        # template and the rules from one pass to the next; `conveyor/v6` reads the same on
        # every pass and describes the inputs in this order
        payload={
            "task": "conveyor",
            "template": ctx.pack.template.model_dump(),
            "rules": [r.model_view() for r in ctx.pack.rules_for("conveyor")],
            "tone": ctx.pack.tone,
            "draft": draft.model_dump(),
            "findings": [f.model_dump() for f in findings],
            "iteration": iteration,
        },
        output_type=reply_type(ctx),
        # CRL-149: the draft's claims exist, so the matrix's id lists are drawn from them
        schema=report_schema(ctx, [c.id for c in draft.claims]),
        validate=check,
    )
    return keep_stated(ctx, keep_derived(draft, shape_reply(ctx, parsed)))


def keep_derived(draft: ReportBody, body: ReportBody) -> ReportBody:
    """`body` with each claim's `derived` marker the draft's claim of that id gave (CRL-232): the
    conveyor is not asked for it, so whatever its reply says (nothing on a `json_schema` server,
    an echo or a change on one that does not enforce the schema) is the writer's answer, as the
    analyst's stated source values are the analyst's (`keep_stated`)."""
    marker = {c.id: c.derived for c in draft.claims}
    if all(c.derived is marker.get(c.id) for c in body.claims):
        return body
    claims = [c.model_copy(update={"derived": marker.get(c.id)}) for c in body.claims]
    return body.model_copy(update={"claims": claims})
