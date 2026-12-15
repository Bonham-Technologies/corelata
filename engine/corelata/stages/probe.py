"""The likelihood probe (CRL-146): how stable each key judgment's likelihood term is when it is
re-estimated from the evidence alone.

The writer picks a word of estimative probability ("likely") for each judgment; the engine checks
that the word is valid ICD 203 wording (CRL-136), not that the cited evidence warrants it. With
`pipeline.likelihood_probe.samples` above 0, after the last audit each key judgment is sent that
many times, in independent calls to the auditor's model (made together, up to its backend's
`max_concurrency` at a time, CRL-228), as its text with every estimative word masked, plus the
units its claims cite, and each call picks one term from an enum of the pack lexicon's likelihood
terms. The trace records the terms next to the writer's and flags a judgment whose terms lie
more than one row of the likelihood table apart. Advisory only: no finding, no revision, no
degradation; a failed call is recorded and the run goes on.

The writer's term is the first likelihood term in the key judgment's text, else the
`likelihood_term` of the first `judgment` claim it rests on, whose text is then the one sent. A
key judgment with neither, or whose claims cite no unit, is not probed."""

import itertools
import re
from typing import Any, Literal

from pydantic import BaseModel, create_model

from corelata.llm.agent import AGENT_FAILURES, AgentRunner
from corelata.schema import ClaimKind, ReportBody
from corelata.schema.probe import JudgmentProbe, LikelihoodProbe
from corelata.stages.context import StageContext, unit_flags
from corelata.stages.together import Call, calls_in_order, first_failure
from corelata.standards.schema import Lexicon
from corelata.wording import WordingCheck, WordKind

PROMPT_ID = "likelihood_probe"
# What stands for a masked word. It has no letters, so no lexicon term can be found in it.
MASK = "___"


def estimate_type(lexicon: Lexicon) -> type[BaseModel]:
    """The per-call output type: one `term` whose enum is exactly the lexicon's likelihood terms,
    in lexicon order."""
    terms = tuple(t.term for t in lexicon.likelihood)
    return create_model("LikelihoodEstimate", term=(Literal[terms], ...))  # type: ignore[valid-type]


def _norm(text: str) -> str:
    return " ".join(text.casefold().split())


def _phrase(form: str) -> str:
    return r"\s+".join(map(re.escape, form.split()))


def mask_likelihood(text: str, lexicon: Lexicon, term: str) -> str:
    """`text` with every estimative word the lexicon lists (likelihood terms, alternates and
    unlisted words, with their adverbs; not confidence phrases) replaced by MASK, matched as
    `corelata.wording` matches them, and then any other occurrence of the writer's `term`, even
    inside a word, so the result never contains it."""
    listed = WordingCheck(lexicon).forms
    forms = sorted(
        (form for form, found in listed.items() if found.kind is not WordKind.CONFIDENCE),
        key=lambda f: (-len(f), f),
    )
    pattern = re.compile(rf"(?<!\w)(?:{'|'.join(map(_phrase, forms))})(?!\w)", re.IGNORECASE)
    masked = pattern.sub(MASK, text)
    masked = re.sub(_phrase(_norm(term)), MASK, masked, flags=re.IGNORECASE)
    if _norm(term) in _norm(masked):  # case folding the pattern does not match ("ß", "ss")
        masked = _norm(masked).replace(_norm(term), MASK)
    return masked


def probe_judgments(draft: ReportBody, lexicon: Lexicon) -> list[tuple[int, str, str, list[str]]]:
    """Each key judgment the probe reads: its number (from 1), the writer's term, the masked
    text and the refs its claims cite, once each in citation order."""
    check = WordingCheck(lexicon)
    spelled = {_norm(t.term): t.term for t in lexicon.likelihood}
    claims = {c.id: c for c in draft.claims}
    out: list[tuple[int, str, str, list[str]]] = []
    for n, kj in enumerate(draft.key_judgments, start=1):
        cited = [claims[cid] for cid in kj.claim_ids if cid in claims]
        refs = list(dict.fromkeys(r for c in cited for r in c.evidence))
        found = [f.phrase for f in check.find(kj.text) if f.kind is WordKind.TERM]
        if found:
            text, term = kj.text, spelled[found[0]]
        else:
            claim = next(
                (c for c in cited if c.kind is ClaimKind.JUDGMENT and c.likelihood_term), None
            )
            if claim is None:
                continue
            text, term = claim.text, claim.likelihood_term or ""
        if refs:
            out.append((n, term, mask_likelihood(text, lexicon, term), refs))
    return out


def spread_flagged(lexicon: Lexicon, writer_term: str, samples: list[str]) -> bool:
    """Whether the writer's term and the sampled terms lie more than one row of the likelihood
    table apart (rows ordered by their probability band); never without a sample."""
    order = sorted(lexicon.likelihood, key=lambda t: (t.low, t.high))
    rows = {t.term: i for i, t in enumerate(order)}
    picked = [rows[s] for s in samples if s in rows]
    if not picked:
        return False
    if writer_term in rows:
        picked.append(rows[writer_term])
    return max(picked) - min(picked) > 1


async def run_likelihood_probe(ctx: StageContext, draft: ReportBody) -> LikelihoodProbe:
    """`samples` calls per key judgment; never raises for a failed call. CRL-228: every sample of
    every judgment is requested together, at most the auditor backend's `max_concurrency` at a
    time, and read back in judgment and sample order (`calls_in_order`), so the samples, the
    errors, the trace and the usage are those of one call at a time. Any other error (an
    engine fault) cancels the outstanding calls and is raised."""
    lexicon = ctx.pack.lexicon
    samples = ctx.cfg.pipeline.likelihood_probe.samples
    model_key = ctx.model_key("auditor")
    model = ctx.cfg.models[model_key]
    judgments: list[JudgmentProbe] = []
    if not lexicon.likelihood:  # no term to offer: an empty enum is no schema at all
        return LikelihoodProbe(model=model.name or model_key, samples=samples, judgments=judgments)
    output_type = estimate_type(lexicon)
    terms = [t.model_dump() for t in lexicon.likelihood]
    probed: list[tuple[int, str, str, dict[str, Any]]] = []
    for n, term, text, refs in probe_judgments(draft, lexicon):
        known = [r for r in refs if ctx.index.has(r)]
        if not known:
            continue
        payload: dict[str, Any] = {
            "task": PROMPT_ID,
            "judgment": text,
            "likelihood_terms": terms,
            "units": [
                {"ref": r, "text": ctx.index.text(r)} | unit_flags(ctx.index.get(r)[1])
                for r in known
            ],
        }
        probed.append((n, term, text, payload))

    def sample(payload: dict[str, Any]) -> Call[str | Exception]:
        """One call: the term picked, or the model call's failure."""

        async def call(runner: AgentRunner) -> str | Exception:
            try:
                estimate = await runner.run(
                    role=PROMPT_ID,
                    model_key=model_key,
                    prompt_id=PROMPT_ID,
                    prompt_vars={},
                    payload=payload,
                    output_type=output_type,
                )
            except AGENT_FAILURES as e:
                return e
            return estimate.term  # type: ignore[attr-defined]

        return call

    tasks = await calls_in_order(
        ctx, model_key, [sample(payload) for *_, payload in probed for _ in range(samples)]
    )
    if (failure := first_failure(tasks)) is not None:
        raise failure
    outcomes = iter(task.result() for task in tasks)
    for n, term, text, _ in probed:
        picked: list[str] = []
        errors: list[str] = []
        for outcome in itertools.islice(outcomes, samples):
            if isinstance(outcome, str):
                picked.append(outcome)
            else:
                errors.append(str(outcome))
        judgments.append(
            JudgmentProbe(
                key_judgment=n,
                writer_term=term,
                masked_text=text,
                samples=picked,
                errors=errors,
                flagged=spread_flagged(lexicon, term, picked),
            )
        )
    return LikelihoodProbe(model=model.name or model_key, samples=samples, judgments=judgments)
