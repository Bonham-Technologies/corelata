"""Digests for sources too long to show a model in full (spec §5.4). The writer role
summarises each source in chunks that fit pipeline.digest_chunk_tokens; sections are
concatenated in document order and traced like any stage output. A source is digested when it
exceeds pipeline.digest_threshold_tokens, or when the writer could not otherwise see every
non-digested source in full (writer_overflow, spec §7.4). Where the host keeps summaries
(`ctx.digest_store`, CRL-338), a part whose request was answered before is read from there and not
sent."""

import hashlib
import json
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from corelata.ingest.injection import suspect_flag
from corelata.llm.agent import AgentRunner
from corelata.schema import Digest, DigestOutput, DigestSection, ReusedSummary, Source
from corelata.schema.source import unit_ref
from corelata.stages.context import StageContext, StageError, estimate_tokens
from corelata.stages.digest_store import StoredSummary, SummaryKey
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


@dataclass(frozen=True)
class _Part:
    """Part `n` of `of` of a source's digest: one writer request."""

    source: Source
    chunk: list[int]  # unit indexes
    n: int
    of: int

    def refs(self) -> list[str]:
        refs = self.source.refs()
        return [refs[i] for i in self.chunk]

    def request(self, label: str) -> dict[str, Any]:
        """The arguments of its model call, with the source under `label`."""
        units = [self.source.units[i] for i in self.chunk]
        return {
            "prompt_id": "digest",
            "prompt_vars": {},
            "payload": {
                "task": "digest",
                "source": {"id": label, "name": self.source.name},
                "part": {"index": self.n, "of": self.of},
                "units": [
                    {"ref": unit_ref(label, u.id), "text": u.text} | suspect_flag(u.meta)
                    for u in units
                ],
            },
            "output_type": DigestOutput,
        }


# The label a source has in `summary_key`, whatever its place among a run's sources. Raise the
# version when stored summaries must not be read by newer code.
_KEY_LABEL = "src"
_KEY_VERSION = 1


def summary_key(ctx: StageContext, part: _Part) -> SummaryKey:
    """CRL-338: what identifies a part's summary: the whole request (model id, prompt, units,
    schema, sampling and `request_extra`), the server it goes to, and the two settings that say
    how a source is cut into parts. The source's label is left out: it is only the source's place
    among the run's sources, so the same source chosen beside others is still found."""
    model_key = ctx.model_key("writer")
    model = ctx.cfg.models[model_key]
    backend = ctx.cfg.backends[model.backend]
    request = ctx.runner.first_request(model_key=model_key, **part.request(_KEY_LABEL))
    shaped_by = {
        "version": _KEY_VERSION,
        "request": request.model_dump(mode="json"),
        "backend": model.backend,
        "kind": backend.kind,  # a plugin's client may send the same request differently
        "base_url": backend.base_url,
        "digest_chunk_tokens": ctx.cfg.pipeline.digest_chunk_tokens,
        "bytes_per_token": model.bytes_per_token,
    }
    text = json.dumps(shaped_by, sort_keys=True)
    return SummaryKey(part.source.id, hashlib.sha256(text.encode("ascii")).hexdigest())


def _names(text: str, label: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(label)}(?!\w)", text) is not None


def _stored_sections(part: _Part, stored: StoredSummary) -> list[DigestSection] | None:
    """A stored summary as this run's sections, or None when it cannot stand for this part's
    answer: it no longer passes the check an answer must, or its text names the label the source
    had where it was made, which is another source's here."""
    source = part.source
    try:
        out = DigestOutput.model_validate({"sections": stored.sections})
    except ValidationError:
        return None
    if stored.label != source.id and any(_names(s.summary, stored.label) for s in out.sections):
        return None
    for section in out.sections:
        section.unit_refs = [unit_ref(source.id, unit_id) for unit_id in section.unit_refs]
    return None if _validator(source, part.refs())(out) else out.sections


async def _digest_part(ctx: StageContext, runner: AgentRunner, part: _Part) -> list[DigestSection]:
    out = await runner.run(
        role="writer",
        model_key=ctx.model_key("writer"),
        **part.request(part.source.id),
        validate=_validator(part.source, part.refs()),
    )
    return out.sections


async def _digest_and_keep(
    ctx: StageContext, runner: AgentRunner, part: _Part, key: SummaryKey
) -> list[DigestSection]:
    """`_digest_part`, its answer kept for later runs as soon as it is there, so a failure or a
    cancel elsewhere in the stage does not lose it."""
    sections = await _digest_part(ctx, runner, part)
    assert ctx.digest_store is not None
    model = ctx.cfg.models[ctx.model_key("writer")]
    await ctx.digest_store.keep(
        key,
        StoredSummary(
            label=part.source.id,
            sections=[
                {"summary": s.summary, "unit_refs": [r.split("/", 1)[1] for r in s.unit_refs]}
                for s in sections
            ],
            sizes=list(runner.log.sizes),
            backend=model.backend,
            model=model.name or ctx.model_key("writer"),
        ),
    )
    return sections


async def _stored(
    ctx: StageContext, plan: list[_Part], keys: list[SummaryKey]
) -> tuple[dict[int, list[DigestSection]], dict[int, ReusedSummary]]:
    """What the host's store has of `plan`: each part's sections by its place in the plan, and
    where those this execution did not make itself came from. The prompt sizes of the latter are
    logged once, beside the run's own, so a server that cut them is named as if this run had sent
    them (CRL-239); its usage counts only its own calls."""
    if ctx.digest_store is None or not plan:
        return {}, {}
    found = await ctx.digest_store.find(keys)
    answers: dict[int, list[DigestSection]] = {}
    reused: dict[int, ReusedSummary] = {}
    for i, (part, key) in enumerate(zip(plan, keys, strict=True)):
        if (stored := found.get(key)) is None:
            continue
        if (sections := _stored_sections(part, stored)) is None:
            continue
        answers[i] = sections
        if stored.made_by is None:
            continue
        reused[i] = ReusedSummary(
            part=part.n,
            of=part.of,
            made_by=stored.made_by.kind,
            made_by_id=stored.made_by.id,
            made_at=stored.made_by.at,
            model=stored.model,
            backend=stored.backend,
        )
        if key not in ctx.reused_summaries:
            ctx.reused_summaries.add(key)
            ctx.runner.log.stored_sizes.extend(stored.sizes)
    return answers, reused


async def run_digests(ctx: StageContext, *, force: Collection[str] = ()) -> dict[str, Digest]:
    """Digest every source over the threshold and every source named in `force`, in document order.
    CRL-338: a part the host's store has an answer for is not sent. CRL-170: the other chunks of
    every such source are independent, so they are requested together, at most the writer backend's
    `max_concurrency` at a time (each holds its slot through its retries and its repair turn). Each
    records its calls into its own log; those records and prompt sizes (CRL-239) join the run's log
    in document order, so the digests, the trace and the usage are those of one request at a time
    whatever order the replies arrive in (`calls_in_order`). A chunk that fails cancels the others
    and fails the stage with its error (the first in document order when several failed);
    cancelling the stage cancels every outstanding request."""
    check_unit_sizes(ctx, force)
    per_token = ctx.bytes_per_token("writer")
    budget = ctx.cfg.pipeline.digest_chunk_tokens
    targets = _to_digest(ctx, force)
    plan = [
        _Part(source, chunk, n, len(chunks))
        for source in targets
        for chunks in [chunk_units(source, budget, per_token)]
        for n, chunk in enumerate(chunks, start=1)
    ]
    keys = [] if ctx.digest_store is None else [summary_key(ctx, part) for part in plan]
    answers, reused = await _stored(ctx, plan, keys)
    to_send = [i for i in range(len(plan)) if i not in answers]

    def request(i: int) -> Call[list[DigestSection]]:
        if ctx.digest_store is None:
            return lambda runner: _digest_part(ctx, runner, plan[i])
        return lambda runner: _digest_and_keep(ctx, runner, plan[i], keys[i])

    tasks = await calls_in_order(ctx, ctx.model_key("writer"), [request(i) for i in to_send])
    if (failure := first_failure(tasks)) is not None:
        raise failure
    answers |= {i: task.result() for i, task in zip(to_send, tasks, strict=True)}
    digests = {s.id: Digest(source_id=s.id, sections=[]) for s in targets}
    for i, part in enumerate(plan):
        digest = digests[part.source.id]
        digest.sections.extend(answers[i])
        if i in reused:
            digest.reused.append(reused[i])
    return digests
