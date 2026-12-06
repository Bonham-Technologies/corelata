"""The likelihood probe's record (CRL-146): each key judgment's likelihood term re-estimated by
the auditor's model from the judgment, its term masked, and its cited units alone. Advisory: it
is no finding and changes nothing the run delivers. A run records it as the output of one stage
named `likelihood_probe` (`stages/probe.py`), so it needs no column of its own."""

from collections.abc import Sequence

from pydantic import BaseModel, Field

from corelata.schema.run import StageResult

PROBE_STAGE = "likelihood_probe"


def _empty(items: list) -> bool:
    return not items


class JudgmentProbe(BaseModel):
    key_judgment: int = Field(description="The key judgment's number in the report, from 1")
    writer_term: str = Field(description="The likelihood term the writer used")
    masked_text: str = Field(description="What each call read, the writer's term masked")
    samples: list[str] = Field(description="The term each completed call picked, in call order")
    # The calls that failed, one error each; left out of every dump when none failed.
    errors: list[str] = Field(default_factory=list, exclude_if=_empty)
    flagged: bool = Field(
        description="The writer's term and the samples lie more than one row of the likelihood "
        "table apart"
    )


class LikelihoodProbe(BaseModel):
    model: str = Field(description="The model the calls went to (the auditor's)")
    samples: int = Field(description="Calls per key judgment (pipeline.likelihood_probe.samples)")
    judgments: list[JudgmentProbe] = Field(
        description="The key judgments probed: those with a likelihood term and cited units"
    )

    @property
    def flagged(self) -> list[JudgmentProbe]:
        return [j for j in self.judgments if j.flagged]


def probe_of(stages: Sequence[StageResult]) -> LikelihoodProbe | None:
    """The run's probe: the output of its last completed `likelihood_probe` stage; None when the
    probe did not run (`pipeline.likelihood_probe.samples: 0`, every run before CRL-146)."""
    for stage in reversed(stages):
        if stage.stage == PROBE_STAGE and stage.ok and stage.output is not None:
            return LikelihoodProbe.model_validate(stage.output)
    return None
