"""The challenger's record (CRL-280): a counter-case to each key judgment, argued by
`roles.challenger` from the run's own passages, with the words it quotes from them. For the
reviewer alone: it is no finding and changes nothing the run delivers. A run records it as the
output of one stage named `challenge` (`stages/challenge.py`), so it needs no column of its own."""

from collections.abc import Sequence

from pydantic import BaseModel, Field

from corelata.schema.report import Quote
from corelata.schema.run import StageResult

CHALLENGE_STAGE = "challenge"
# The role its calls are recorded under (`llm_calls[].role`).
CHALLENGER_ROLE = "challenger"


class JudgmentChallenge(BaseModel):
    key_judgment: int = Field(description="The key judgment's number in the report, from 1")
    judgment: str = Field(description="The key judgment's text")
    counter_case: str = Field(
        description="The argument against it; empty when the model found none or its call failed"
    )
    quotes: list[Quote] = Field(
        default_factory=list,
        description="The words it rests on, each found in its unit by the engine's quote check",
    )
    # Why the call failed; left out of every dump when it did not.
    error: str | None = Field(None, exclude_if=lambda e: e is None)


class Challenge(BaseModel):
    model: str = Field(description="The model the calls went to (roles.challenger)")
    judgments: list[JudgmentChallenge] = Field(description="Every key judgment, in report order")


def challenge_of(stages: Sequence[StageResult]) -> Challenge | None:
    """The run's counter-cases: the output of its last completed `challenge` stage; None when no
    challenger ran (`roles.challenger` unset, a check run, every run before CRL-280)."""
    for stage in reversed(stages):
        if stage.stage == CHALLENGE_STAGE and stage.ok and stage.output is not None:
            return Challenge.model_validate(stage.output)
    return None
