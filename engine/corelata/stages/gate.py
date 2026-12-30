"""The value gate (spec §7.1, §7.2): verify the analyst's statement, or propose statements."""

from corelata.schema import DiscoveryResult, GateVerdict
from corelata.schema.ranking import RankedUnit
from corelata.stages.context import StageContext, estimate_tokens
from corelata.text import key_terms


def select_units(ctx: StageContext, budget_tokens: int, about: str | None = None) -> list[str]:
    """Refs of units from non-digested sources (or digested only for the writer's budget),
    ranked by overlap with the key terms of the statement (or of `about`, CRL-317), or with
    `roles.ranker` by the run's ranking (CRL-171), then document order, cut when the budget is
    spent. With a ranking, the chosen units' scores and ranks are left on `ctx.gate_ranked`."""
    ranking = ctx.ranking
    text = ctx.value_statement if about is None else about
    terms = key_terms(text) if ranking is None else []
    ranked: list[tuple[float, int, str]] = []
    position = 0
    for source in ctx.sources:
        if source.id in ctx.digests and source.id not in ctx.forced_digests:
            continue
        for ref, unit in zip(source.refs(), source.units, strict=True):
            if ranking is None:
                folded = unit.text.casefold()
                score: float = sum(1 for t in terms if t in folded)
            else:
                score = ranking.scores.get(ref, 0.0)
            ranked.append((-score, position, ref))
            position += 1
    ranked.sort()
    chosen: list[str] = []
    spent = 0
    bpt = ctx.bytes_per_token("gate")
    for _, _, ref in ranked:
        cost = estimate_tokens(ctx.index.text(ref), bpt)
        if chosen and spent + cost > budget_tokens:
            break
        chosen.append(ref)
        spent += cost
    if ranking is not None:
        ctx.gate_ranked = [
            RankedUnit(ref=ref, score=round(-neg, 6), rank=i)
            for i, (neg, _, ref) in enumerate(ranked[: len(chosen)], start=1)
        ]
    return chosen


async def run_gate(ctx: StageContext) -> GateVerdict:
    refs = select_units(ctx, ctx.cfg.pipeline.gate_unit_budget_tokens)
    verdict = await ctx.runner.run(
        role="gate",
        model_key=ctx.model_key("gate"),
        prompt_id="gate",
        prompt_vars={
            "mode": "verify",
            "tone": ctx.pack.tone,
            "source_overlap": bool(ctx.overlap_payload()),
        },
        payload={
            "task": "gate",
            "value_statement": ctx.value_statement,
            "digests": ctx.digest_payload(),
            "units": ctx.unit_payload(refs),
            **ctx.overlap_payload(),  # CRL-277: absent when no sources overlap
        },
        output_type=GateVerdict,
        validate=lambda v: ctx.check_refs(v.evidence),
    )
    ctx.read_refs.update(refs)  # CRL-213: only once the gate answered
    return verdict


async def run_discovery(ctx: StageContext, audience_hint: str = "") -> DiscoveryResult:
    refs = select_units(ctx, ctx.cfg.pipeline.gate_unit_budget_tokens)
    return await ctx.runner.run(
        role="gate",
        model_key=ctx.model_key("gate"),
        prompt_id="discover",
        prompt_vars={"audience_hint": audience_hint, "tone": ctx.pack.tone},
        payload={
            "task": "discover",
            "audience_hint": audience_hint,
            "digests": ctx.digest_payload(),
            "units": ctx.unit_payload(refs),
        },
        output_type=DiscoveryResult,
        validate=lambda r: ctx.check_refs([e for c in r.candidates for e in c.evidence]),
    )
