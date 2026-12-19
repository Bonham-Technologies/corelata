"""Source overlap (CRL-277): which of a report run's sources repeat each other's passages, as in
circular reporting, where two outlets print one wire story and read as two sources. The engine
works it out at the start of the run with no model call (`corelata.overlap`) and records it as
the output of one stage named `overlap`, so nothing needs a column of its own; the trace summary
copies each source's counts (`SourceSummary.overlaps`)."""

from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, Field

from corelata.schema.run import StageResult

OVERLAP_STAGE = "overlap"


def _none(value: object) -> bool:
    return value is None


class SharedPassages(BaseModel):
    """Two sources with at least one passage in common."""

    a: str = Field(description="The source earlier in the run's order, `src1`, `src2`, …")
    b: str = Field(description="The other source")
    a_passages: int = Field(description="Passages of `a` that repeat a passage of `b`")
    b_passages: int = Field(description="Passages of `b` that repeat a passage of `a`")
    overlaps: bool = Field(
        description="The shared passages make up at least 30% of the passages compared of the "
        "source with fewer of them (`overlap.SOURCE_SHARE`): the two sources overlap and fall in "
        "one group"
    )


class OverlapGroup(BaseModel):
    """Sources joined by overlapping pairs, directly or through one another."""

    sources: list[str] = Field(description="Its sources, two or more, in the run's order")


class PassageMatch(BaseModel):
    """Two passages of different sources found to repeat each other."""

    a: str = Field(description="The earlier passage, `<source_id>/<unit_id>`")
    b: str = Field(description="The later passage")
    containment: float = Field(
        description="How much of the shorter passage's 4-word sequences the other holds, 0 to 1 "
        "(estimated from both passages' sketches), rounded to three decimals"
    )


class SourceOverlap(BaseModel):
    """The `overlap` stage's output."""

    passages: int = Field(
        description="The passages compared: units of 8 words or more, hidden units excepted"
    )
    per_source_limit: int | None = Field(
        None,
        exclude_if=_none,
        description="Set when the sources had more passages than the check compares "
        "(`overlap.MAX_PASSAGES`): each source's first this many passages were compared; absent "
        "otherwise",
    )
    groups: list[OverlapGroup] = Field(description="The overlap groups, by their first source")
    pairs: list[SharedPassages] = Field(
        description="Every pair of sources sharing at least one passage, overlapping or not"
    )
    examples: list[PassageMatch] = Field(
        description="Up to 20 of the passage pairs found, in document order"
    )

    def group_of(self, source_id: str) -> OverlapGroup | None:
        return next((g for g in self.groups if source_id in g.sources), None)

    def edges(self, group: OverlapGroup) -> list[SharedPassages]:
        """The overlapping pairs that make up `group`."""
        members = set(group.sources)
        return [p for p in self.pairs if p.overlaps and {p.a, p.b} <= members]

    def payload(self) -> list[dict[str, Any]]:
        """What the gate, the writer and the auditor read (`source_overlap`): each group with
        the overlapping pairs that make it up."""
        return [
            {
                "sources": list(g.sources),
                "pairs": [p.model_dump(exclude={"overlaps"}) for p in self.edges(g)],
            }
            for g in self.groups
        ]


class SourceOverlapCount(BaseModel):
    """What the trace summary and the Sources tab say of one source's overlap with another."""

    source_id: str = Field(description="The other source, `src1`, `src2`, …")
    passages: int = Field(description="This source's passages that repeat that source's")


def overlap_of(stages: Sequence[StageResult]) -> SourceOverlap | None:
    """The run's source overlap: its last completed `overlap` stage's output; None for a run
    with fewer than two sources, a check run and every run before CRL-277."""
    for stage in reversed(stages):
        if stage.stage == OVERLAP_STAGE and stage.ok and stage.output is not None:
            return SourceOverlap.model_validate(stage.output)
    return None


def overlap_counts(overlap: SourceOverlap | None, source_id: str) -> list[SourceOverlapCount]:
    """The sources `source_id` overlaps, each with how many of its passages repeat that source's,
    in the run's order (CRL-277)."""
    if overlap is None:
        return []
    out = []
    for p in overlap.pairs:
        if p.overlaps and p.a == source_id:
            out.append(SourceOverlapCount(source_id=p.b, passages=p.a_passages))
        elif p.overlaps and p.b == source_id:
            out.append(SourceOverlapCount(source_id=p.a, passages=p.b_passages))
    return out
