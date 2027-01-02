"""Digests of oversized sources (spec §5.4)."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class DigestSection(BaseModel):
    summary: str
    unit_refs: list[str] = Field(description="The units this section covers")


class DigestOutput(BaseModel):
    sections: list[DigestSection]


class DigestMaker(StrEnum):
    """What a stored summary was first made for (CRL-338)."""

    RUN = "run"
    SUGGESTION = "suggestion"
    CHANGE_CHECK = "change_check"


class ReusedSummary(BaseModel):
    """One part of a source's digest that this run read from an earlier run, suggestion or check
    of new sources in its project instead of asking the model again (CRL-338)."""

    part: int = Field(description="The part of the source's digest, from 1")
    of: int = Field(description="How many parts the source's digest has")
    made_by: DigestMaker = Field(
        description="`run`: a report or a check; `suggestion`: Suggest value; `change_check`: a "
        "check of what new sources change"
    )
    made_by_id: str = Field(
        description="The id of that run or discovery; this run's own id when an earlier attempt "
        "of it, stopped by its worker's end, made the summary"
    )
    made_at: datetime
    model: str
    backend: str


class Digest(BaseModel):
    source_id: str
    sections: list[DigestSection]
    # CRL-338: left out when this run's own calls made every part
    reused: list[ReusedSummary] = Field(
        default_factory=list,
        description="The parts an earlier run or suggestion made, in order",
        exclude_if=lambda reused: not reused,
    )
