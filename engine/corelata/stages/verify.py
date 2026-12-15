"""The optional verifier (CRL-145): after conveyance, one small call per claim asks whether the
passages the claim cites support it; the claims are asked about together (CRL-228). Off unless
`roles.verifier` is set; unset, no request, prompt or payload of the run changes. A
`not_supported` verdict becomes an engine finding under `icd203.tc.8` (`verifier_problems`,
applied by `stages.audit.apply_engine_checks`), routed to the writer like the engine's other
checks; `partly` is shown to the reviewer and fails nothing."""

from typing import Any

from corelata.config import EvidenceQuotes
from corelata.schema import Claim, ReportBody
from corelata.schema.verify import ClaimSupport, ClaimVerification, SupportVerdict
from corelata.stages.context import StageContext, unit_flags
from corelata.stages.together import Call, answered, calls_in_order, first_failure

PROMPT_ID = "verifier"
ROLE = "verifier"
# The longest reason a verdict keeps: one line, whatever the model wrote.
REASON_CHARS = 300


def verifier_payload(claim: Claim, units: list[dict[str, Any]]) -> dict[str, Any]:
    """The verifier's input: the claim and its cited units (`cited_unit_payload`). `corelata
    doctor`'s verifier probe sends the same shape."""
    return {"task": "verifier", "claim": claim_view(claim), "cited_units": units}


def cited_unit_payload(ctx: StageContext, claim: Claim) -> list[dict[str, Any]]:
    """The units the claim cites, `{"ref", "text"}` each with the OCR and suspect flags the
    auditor sees (`unit_flags`); with `evidence_quotes` on, each also lists the words the claim
    quotes from it."""
    units: list[dict[str, Any]] = []
    for ref in cited_refs(ctx, claim):
        unit = {"ref": ref, "text": ctx.index.text(ref)} | unit_flags(ctx.index.get(ref)[1])
        if ctx.evidence_quotes is not EvidenceQuotes.OFF:
            unit["quotes"] = [q.text for q in claim.quotes if q.ref == ref]
        units.append(unit)
    return units


def claim_view(claim: Claim) -> dict[str, Any]:
    return {
        "id": claim.id,
        "text": claim.text,
        "kind": claim.kind.value,
        "likelihood_term": claim.likelihood_term,
    }


def cited_refs(ctx: StageContext, claim: Claim) -> list[str]:
    """The claim's evidence refs that name a unit of the run, in the claim's order, once each."""
    return list(dict.fromkeys(r for r in claim.evidence if ctx.index.has(r)))


def one_line(reason: str) -> str:
    flat = " ".join(reason.split())
    return flat if len(flat) <= REASON_CHARS else flat[: REASON_CHARS - 1] + "…"


async def run_verifier(
    ctx: StageContext,
    *,
    iteration: int,
    draft: ReportBody,
    done: dict[str, ClaimVerification] | None = None,
) -> list[ClaimVerification]:
    """A verdict for every claim of `draft` that cites a unit, in claim order; a claim that cites
    none is the engine's unsourced check's, and is not asked about. `done` keeps the verdicts
    already returned, so the stage's retry asks only about the claims still open. CRL-228: the
    claims are asked about together, at most the verifier backend's `max_concurrency` at a time,
    and read back in claim order (`calls_in_order`), so the verdicts, the trace and the usage are
    those of one call at a time. A claim whose call fails cancels the others and fails the stage
    with its error (the first in claim order); the verdicts already returned are kept in `done`,
    in claim order, first."""
    done = {} if done is None else done
    key = ctx.model_key(ROLE)
    model = ctx.cfg.models[key]
    version = ctx.runner.prompts.resolve(PROMPT_ID)[0]
    open_claims = [
        (claim, refs)
        for claim in draft.claims
        for refs in [cited_refs(ctx, claim)]
        if refs and claim.id not in done
    ]

    def ask(claim: Claim) -> Call[ClaimSupport]:
        payload = verifier_payload(claim, cited_unit_payload(ctx, claim))
        return lambda runner: runner.run(
            role=ROLE,
            model_key=key,
            prompt_id=PROMPT_ID,
            prompt_vars={"evidence_quotes": ctx.evidence_quotes.value},
            payload=payload,
            output_type=ClaimSupport,
        )

    tasks = await calls_in_order(ctx, key, [ask(claim) for claim, _ in open_claims])
    for (claim, refs), task in zip(open_claims, tasks, strict=True):
        if not answered(task):
            continue
        support = task.result()
        ctx.read_refs.update(refs)  # CRL-213: only once the verifier answered
        done[claim.id] = ClaimVerification(
            claim_id=claim.id,
            verdict=support.verdict,
            reason=one_line(support.reason),
            cited_units=refs,
            iteration=iteration,
            prompt_id=PROMPT_ID,
            prompt_version=version,
            model=model.name or key,
        )
    if (failure := first_failure(tasks)) is not None:
        raise failure
    for task in tasks:  # a call that cancelled itself is raised, as one at a time would raise it
        task.result()
    return [done[c.id] for c in draft.claims if c.id in done]


def verifier_problems(verdicts: list[ClaimVerification]) -> dict[str, list[str]]:
    """The engine's `icd203.tc.8` evidence for each claim the verifier found `not_supported`:
    `verifier: c3 not supported by src1/u2: <reason>`."""
    return {
        v.claim_id: [
            f"verifier: {v.claim_id} not supported by {', '.join(v.cited_units)}: {v.reason}"
        ]
        for v in verdicts
        if v.verdict is SupportVerdict.NOT_SUPPORTED
    }
