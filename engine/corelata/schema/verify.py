"""The verifier's verdict on one claim (CRL-145): whether the passages the claim cites support it.
Quote anchoring (CRL-93) proves a quoted span is in its unit, not that it supports the claim; the
optional `roles.verifier` asks one small question per claim and the engine records the answer."""

from enum import StrEnum

from pydantic import BaseModel, Field


class SupportVerdict(StrEnum):
    SUPPORTED = "supported"
    PARTLY = "partly"
    NOT_SUPPORTED = "not_supported"


class ClaimSupport(BaseModel):
    """What the verifier returns for one claim: the per-call schema is this model, an enum and a
    string, so every OpenAI-compatible server can enforce it."""

    verdict: SupportVerdict
    reason: str = Field(description="One line: what in the cited passages decided the verdict")


class ClaimVerification(BaseModel):
    """One verdict as the run records it: in the `verifying` stage's output (every iteration) and
    in the delivered report's `metadata.verifications` (the delivered draft's)."""

    claim_id: str
    verdict: SupportVerdict
    reason: str
    cited_units: list[str]  # the refs the verifier read, as the claim cites them
    iteration: int
    prompt_id: str
    prompt_version: int
    model: str  # the model id sent to the server
