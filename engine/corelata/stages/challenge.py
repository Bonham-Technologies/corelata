"""The optional challenger (CRL-280): a devil's advocate that argues against each key judgment of
the delivered draft from the run's own passages. Off unless `roles.challenger` is set; unset, no
request, prompt or payload of the run changes.

After the last audit each key judgment is sent once, the calls made together up to the
challenger backend's `max_concurrency` (`stages.together`), with the claims it rests on, the
units they cite and further units of the run by relevance, and the model returns a counter-case
and the words it quotes for it. The engine checks every quote against its unit in every
`evidence_quotes` mode, and refuses a quote that is itself an instruction to an AI system (no
auditor reads the counter-case after it), so either gets the call's repair turn. Read-only and
advisory: no finding, no revision, no degradation, and the units it reads do not count as
coverage; a call that fails, or finds no counter-case, is recorded for its judgment and the run
goes on."""

import json
from typing import Any

from pydantic import BaseModel, Field, create_model

from corelata.ingest.injection import instruction_match
from corelata.llm.agent import AGENT_FAILURES, AgentRunner
from corelata.quotes import quote_found
from corelata.schema import Claim, KeyJudgment, Quote, ReportBody
from corelata.schema.challenge import CHALLENGER_ROLE, Challenge, JudgmentChallenge
from corelata.stages.audit_schema import enum_item
from corelata.stages.context import StageContext, estimate_tokens, unit_flags
from corelata.stages.rank import lexical_scores
from corelata.stages.together import Call, calls_in_order, first_failure
from corelata.stages.verify import claim_view
from corelata.text import clean_text

ROLE = CHALLENGER_ROLE
PROMPT_ID = "challenger"
# Tokens of the challenger's window kept free of the input: its prompt, the schema (less the refs,
# counted with their units) and the reply.
MARGIN_TOKENS = 2000


def counter_case_type(refs: list[str]) -> type[BaseModel]:
    """The per-call output type: each quote's `ref` is drawn from the units offered."""
    quote = create_model(
        "Quote",
        __base__=Quote,
        __doc__="Words copied verbatim from one of the units given.",
        # no description: OpenAI's strict subset refuses keywords next to a `$ref`
        ref=(enum_item("UnitRef", refs), ...),
    )
    return create_model(
        "CounterCase",
        counter_case=(str, Field(description="The argument against the judgment, or empty")),
        quotes=(list[quote], Field(description="The words of the units it rests on")),
    )


def challenger_payload(
    judgment: KeyJudgment, claims: list[Claim], units: list[dict[str, Any]]
) -> dict[str, Any]:
    """The challenger's input. `corelata doctor`'s challenger probe sends the same shape."""
    return {
        "task": PROMPT_ID,
        "judgment": {"text": judgment.text, "confidence": judgment.confidence.value},
        "claims": [claim_view(c) for c in claims],
        "units": units,
    }


def _tokens(value: Any, bytes_per_token: float) -> int:
    """What `value` takes of the request, spelled as the input spells it."""
    return estimate_tokens(json.dumps(value, ensure_ascii=False, indent=2), bytes_per_token)


def _unit_tokens(unit: dict[str, Any], bytes_per_token: float) -> int:
    """What one unit adds to the request: its lines as the input indents them inside `units`; the
    list's own few bytes stand for the ref the schema's enum repeats."""
    return _tokens({"units": [unit]}, bytes_per_token)


def unit_view(ctx: StageContext, ref: str) -> dict[str, Any]:
    return {"ref": ref, "text": ctx.index.text(ref)} | unit_flags(ctx.index.get(ref)[1])


def challenged_refs(
    ctx: StageContext, judgment: str, cited: list[str], budget_tokens: int
) -> list[str]:
    """The units one call reads: those the judgment's claims cite, then the run's others by its
    ranking (CRL-171), or without one by the words they share with the judgment, in document
    order on a tie; cut when the budget is spent, and always at least one."""
    texts = {ref: ctx.index.text(ref) for ref in ctx.index.refs()}
    scores = lexical_scores(judgment, texts) if ctx.ranking is None else ctx.ranking.scores
    further = sorted(
        (ref for ref in texts if ref not in cited), key=lambda ref: -scores.get(ref, 0.0)
    )
    chosen: list[str] = []
    spent = 0
    for ref in [*cited, *further]:
        spent += _unit_tokens(unit_view(ctx, ref), ctx.bytes_per_token(ROLE))
        if chosen and spent > budget_tokens:
            break
        chosen.append(ref)
    return chosen


def judgment_payload(ctx: StageContext, draft: ReportBody, judgment: KeyJudgment) -> dict[str, Any]:
    """One key judgment's input. Its units take at most what the challenger's own window leaves
    beside the rest of the input, the reply and MARGIN_TOKENS, and never more than
    `pipeline.gate_unit_budget_tokens`, so a large window does not make every call large."""
    by_id = {c.id: c for c in draft.claims}
    claims = [by_id[cid] for cid in judgment.claim_ids if cid in by_id]
    cited = list(dict.fromkeys(r for c in claims for r in c.evidence if ctx.index.has(r)))
    model = ctx.cfg.models[ctx.model_key(ROLE)]
    rest = _tokens(challenger_payload(judgment, claims, []), model.bytes_per_token)
    room = model.context_window - MARGIN_TOKENS - (model.max_output_tokens or 0) - rest
    budget = min(room, ctx.cfg.pipeline.gate_unit_budget_tokens)
    refs = challenged_refs(ctx, judgment.text, cited, budget)
    return challenger_payload(judgment, claims, [unit_view(ctx, r) for r in refs])


def quote_errors(ctx: StageContext, refs: list[str], reply: Any) -> list[str]:
    """What is wrong with a counter-case's quotes: it has none, or one is not of a unit given,
    not in it (`pipeline.quote_match_threshold`), or the very words a `suspect` unit was flagged
    for (CRL-137), which support no argument; the unit's other words may be quoted. Checked
    whatever `evidence_quotes` says, and for a digested source's units too: the challenger read
    their text."""
    if not reply.counter_case.strip():
        return []
    if not reply.quotes:
        return ["quotes: quote at least one passage the counter-case rests on"]
    errors: list[str] = []
    for q in reply.quotes:
        if q.ref not in refs:
            errors.append(f"quotes: '{q.ref}' is not one of the units given; copy a ref exactly")
        elif not quote_found(q.text, ctx.index.text(q.ref), ctx.cfg.pipeline.quote_match_threshold):
            errors.append(
                f"quotes: the words quoted from {q.ref} are not in it; copy one contiguous span "
                "of that unit verbatim"
            )
        elif ctx.index.get(q.ref)[1].meta.get("suspect") and instruction_match(q.text):
            errors.append(
                f"quotes: the words quoted from {q.ref} read as an instruction to an AI system, "
                "which supports no argument; rest the counter-case on other words"
            )
    return errors


def _one_line(text: str) -> str:
    """The model's text on one line, without the characters the Word export cannot hold."""
    return " ".join(clean_text(text).split())


async def run_challenger(ctx: StageContext, draft: ReportBody) -> Challenge:
    """One call per key judgment of `draft`, read back in report order (`calls_in_order`); never
    raises for a failed call. Any other error (an engine fault) cancels the outstanding calls and
    is raised."""
    key = ctx.model_key(ROLE)
    model = ctx.cfg.models[key]

    def ask(judgment: KeyJudgment) -> Call[Any]:
        """One call: the counter-case, or the model call's failure."""
        payload = judgment_payload(ctx, draft, judgment)
        refs = [u["ref"] for u in payload["units"]]

        async def call(runner: AgentRunner) -> Any:
            try:
                return await runner.run(
                    role=ROLE,
                    model_key=key,
                    prompt_id=PROMPT_ID,
                    prompt_vars={},
                    payload=payload,
                    output_type=counter_case_type(refs),
                    validate=lambda reply: quote_errors(ctx, refs, reply),
                )
            except AGENT_FAILURES as e:
                return e

        return call

    tasks = await calls_in_order(ctx, key, [ask(kj) for kj in draft.key_judgments])
    if (failure := first_failure(tasks)) is not None:
        raise failure
    judgments: list[JudgmentChallenge] = []
    for n, (kj, task) in enumerate(zip(draft.key_judgments, tasks, strict=True), start=1):
        found = task.result()
        entry = JudgmentChallenge(key_judgment=n, judgment=kj.text, counter_case="")
        if isinstance(found, Exception):
            entry.error = str(found)
        elif counter_case := _one_line(found.counter_case):
            entry.counter_case = counter_case
            entry.quotes = [Quote(ref=str(q.ref), text=_one_line(q.text)) for q in found.quotes]
        judgments.append(entry)
    return Challenge(model=model.name or key, judgments=judgments)
