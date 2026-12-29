"""Digests for sources too long to show a model in full (spec §5.4). The writer role
summarises each source in chunks that fit pipeline.digest_chunk_tokens; sections are
concatenated in document order and traced like any stage output. A source is digested when it
exceeds pipeline.digest_threshold_tokens, or when the writer could not otherwise see every
non-digested source in full (writer_overflow, spec §7.4)."""

from collections.abc import Callable, Collection

from corelata.ingest.injection import suspect_flag
from corelata.llm.agent import AgentRunner
from corelata.schema import Digest, DigestOutput, DigestSection, Source
from corelata.stages.context import StageContext, StageError, estimate_tokens
from corelata.stages.together import Call, calls_in_order, first_failure


def needs_digest(ctx: StageContext, source: Source) -> bool:
    text = "\n".join(u.text for u in source.units)
    threshold = ctx.cfg.pipeline.digest_threshold_tokens
    return estimate_tokens(text, ctx.bytes_per_token("writer")) > threshold


def source_tokens(source: Source, bytes_per_token: float) -> int:
    """What a source costs the writer in full: its units' estimates summed, exactly as
    select_writer_units counts them."""
    return sum(estimate_tokens(u.text, bytes_per_token) for u in source.units)


def _digestible(source: Source, chunk_tokens: int, bytes_per_token: float) -> bool:
    return all(estimate_tokens(u.text, bytes_per_token) <= chunk_tokens for u in source.units)


def writer_overflow(ctx: StageContext) -> list[str]:
    """Spec §7.4: ids of sources under the digest threshold that must be digested anyway so the
    rest fit pipeline.writer_unit_budget_tokens. The largest goes first (document order breaks
    a tie), until the remaining non-digested sources fit or none remain. A source with a unit no
    digest request can hold is never forced: the writer's safety cut handles it (R-M8-4)."""
    return _overflow(ctx, ctx.cfg.pipeline.writer_unit_budget_tokens, "writer")[0]


def gate_overflow(ctx: StageContext) -> list[str]:
    """The same for pipeline.gate_unit_budget_tokens, for a check of new sources (CRL-317), which
    says that nothing was found and so must leave no passage unread. When what cannot be digested
    is over the budget by itself it is named too, and `run_digests` refuses it."""
    forced, rest = _overflow(ctx, ctx.cfg.pipeline.gate_unit_budget_tokens, "gate")
    return forced + rest


def _overflow(ctx: StageContext, budget: int, role: str) -> tuple[list[str], list[str]]:
    """The sources to digest so that the rest fit `budget` tokens of `role`'s model, and the
    rest when it is over the budget even so (none of it can be digested)."""
    chunk = ctx.cfg.pipeline.digest_chunk_tokens
    per_token = ctx.bytes_per_token(role)
    full = {s.id: source_tokens(s, per_token) for s in ctx.sources if not needs_digest(ctx, s)}
    writer = ctx.bytes_per_token("writer")  # digests are the writer's requests
    candidates = {sid: n for sid, n in full.items() if _digestible(ctx.source(sid), chunk, writer)}
    forced: list[str] = []
    while candidates and sum(full.values()) > budget:
        largest = max(candidates, key=candidates.__getitem__)
        forced.append(largest)
        del candidates[largest], full[largest]
    return forced, list(full) if sum(full.values()) > budget else []


def chunk_units(source: Source, budget_tokens: int, bytes_per_token: float) -> list[list[int]]:
    """Unit indexes grouped greedily in document order so each group fits the budget. A unit
    that alone exceeds the budget still gets its own group; check_unit_sizes refuses it first."""
    chunks: list[list[int]] = []
    current: list[int] = []
    spent = 0
    for i, unit in enumerate(source.units):
        cost = estimate_tokens(unit.text, bytes_per_token)
        if current and spent + cost > budget_tokens:
            chunks.append(current)
            current, spent = [], 0
        current.append(i)
        spent += cost
    if current:
        chunks.append(current)
    return chunks


def _to_digest(ctx: StageContext, force: Collection[str]) -> list[Source]:
    return [s for s in ctx.sources if s.id in force or needs_digest(ctx, s)]


def check_unit_sizes(ctx: StageContext, force: Collection[str] = ()) -> None:
    """Review Focus 6: a unit no digest request can hold fails the run before any model call."""
    budget = ctx.cfg.pipeline.digest_chunk_tokens
    per_token = ctx.bytes_per_token("writer")
    for source in _to_digest(ctx, force):
        for ref, unit in zip(source.refs(), source.units, strict=True):
            tokens = estimate_tokens(unit.text, per_token)
            if tokens > budget:
                raise StageError(
                    "ingesting",
                    f"unit {ref} ({unit.locator}) in source '{source.name}' (~{tokens} tokens) "
                    f"exceeds pipeline.digest_chunk_tokens ({budget}); split the source",
                )


def _validator(source: Source, expected: list[str]) -> Callable[[DigestOutput], list[str]]:
    def validate(out: DigestOutput) -> list[str]:
        errors: list[str] = []
        seen: list[str] = []
        for s in out.sections:
            for r in s.unit_refs:
                if r not in expected:
                    errors.append(f"unknown ref '{r}' for source {source.id}")
                elif r in seen:
                    errors.append(f"ref '{r}' appears in more than one section")
                seen.append(r)
        missing = [r for r in expected if r not in seen]
        if missing:
            errors.append(f"units not covered: {', '.join(missing[:5])}")
        return errors

    return validate


async def _digest_chunk(
    ctx: StageContext, runner: AgentRunner, source: Source, chunk: list[int], n: int, of: int
) -> list[DigestSection]:
    """One writer request: part `n` of `of` of a source's digest."""
    refs = source.refs()
    out = await runner.run(
        role="writer",
        model_key=ctx.model_key("writer"),
        prompt_id="digest",
        prompt_vars={},
        payload={
            "task": "digest",
            "source": {"id": source.id, "name": source.name},
            "part": {"index": n, "of": of},
            "units": [
                {"ref": refs[i], "text": source.units[i].text} | suspect_flag(source.units[i].meta)
                for i in chunk
            ],
        },
        output_type=DigestOutput,
        validate=_validator(source, [refs[i] for i in chunk]),
    )
    return out.sections


async def run_digests(ctx: StageContext, *, force: Collection[str] = ()) -> dict[str, Digest]:
    """Digest every source over the threshold and every source named in `force`, in document order.
    CRL-170: the chunks of every such source are independent, so they are requested together, at
    most the writer backend's `max_concurrency` at a time (each holds its slot through its retries
    and its repair turn). Each records its calls into its own log; those records and prompt sizes
    (CRL-239) join the run's log in document order, so the digests, the trace and the usage are
    those of one request at a time whatever order the replies arrive in (`calls_in_order`). A chunk
    that fails cancels the others and fails the stage with its error (the first in document order
    when several failed); cancelling the stage cancels every outstanding request."""
    check_unit_sizes(ctx, force)
    per_token = ctx.bytes_per_token("writer")
    budget = ctx.cfg.pipeline.digest_chunk_tokens
    targets = _to_digest(ctx, force)
    plan = [
        (source, chunk, n, len(chunks))
        for source in targets
        for chunks in [chunk_units(source, budget, per_token)]
        for n, chunk in enumerate(chunks, start=1)
    ]

    def request(part: tuple[Source, list[int], int, int]) -> Call[list[DigestSection]]:
        return lambda runner: _digest_chunk(ctx, runner, *part)

    tasks = await calls_in_order(ctx, ctx.model_key("writer"), [request(p) for p in plan])
    if (failure := first_failure(tasks)) is not None:
        raise failure
    sections: dict[str, list[DigestSection]] = {s.id: [] for s in targets}
    for (source, *_), task in zip(plan, tasks, strict=True):
        sections[source.id].extend(task.result())
    return {sid: Digest(source_id=sid, sections=found) for sid, found in sections.items()}
