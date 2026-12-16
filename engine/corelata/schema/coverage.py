"""Source coverage (CRL-213): for each source, the passages the delivered report cites, those a
model read in full without the report citing them, and those no model read in full. The engine
computes it at delivery with no model call (`corelata.coverage`) and records it in the report
run's `rendering` stage output under `coverage`, so nothing needs a column of its own. The trace
summary carries only the counts; the passages route serves the lists a page at a time."""

from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

from corelata.schema.run import RunState, StageResult

COVERAGE = "coverage"  # the key the `rendering` stage output lists it under

Ordering = Literal["ranker", "lexical", "document"]
NotReadWhy = Literal["summarised", "withheld"]


def _none(value: Any) -> bool:
    return value is None


class CoveredPassage(BaseModel):
    """A passage the report does not cite, as the coverage lists it."""

    ref: str = Field(description="The passage, `<source_id>/<unit_id>`")
    score: float | None = Field(
        None,
        exclude_if=_none,
        description="Its score against the value statement (the ranker's, or the lexical "
        "weighting's on its fallback); absent when the run had no ranker or the ranking did not "
        "score it",
    )


class UnreadPassage(CoveredPassage):
    why: NotReadWhy = Field(
        description="`summarised`: its source was digested and no model read this passage in "
        "full, so the writer knew it only from the summary; `withheld`: the writer's token "
        "budget left it out"
    )


class CoverageCounts(BaseModel):
    """What the trace summary, `corelata trace` and the Sources tab show of a source's coverage."""

    source_id: str = Field(description="The source, `src1`, `src2`, …")
    passages: int = Field(
        description="The passages counted: every unit but the hidden ones and the uncited ones "
        "that read as instructions (`cited + read + not_read_summarised + not_read_withheld`)"
    )
    cited: int = Field(description="Passages a claim of the delivered report cites")
    read: int = Field(description="Passages a model read in full that no claim cites")
    not_read_summarised: int = Field(
        description="Passages no model read in full, known to the writer only from the source's "
        "summary"
    )
    not_read_withheld: int = Field(
        description="Passages no model read in full, left out by the writer's token budget"
    )
    hidden: int = Field(description="Passages the document hides from its reader (CRL-137)")
    suspect_uncited: int = Field(
        description="Passages that read as instructions to an AI (CRL-137) that no claim cites; "
        "counted, never listed"
    )
    ordered_by: Ordering = Field(
        description="How the uncited passages are listed: by the ranker's score, by the lexical "
        "weighting's score (the ranker failed), or in document order (no ranker)"
    )


class SourceCoverage(BaseModel):
    """One source's coverage as the `rendering` stage output records it."""

    source_id: str
    cited: list[str] = Field(description="The cited passages' refs, in document order")
    read: list[CoveredPassage]
    not_read: list[UnreadPassage]
    hidden: int
    suspect_uncited: int
    ordered_by: Ordering

    def counts(self) -> CoverageCounts:
        summarised = sum(p.why == "summarised" for p in self.not_read)
        return CoverageCounts(
            source_id=self.source_id,
            passages=len(self.cited) + len(self.read) + len(self.not_read),
            cited=len(self.cited),
            read=len(self.read),
            not_read_summarised=summarised,
            not_read_withheld=len(self.not_read) - summarised,
            hidden=self.hidden,
            suspect_uncited=self.suspect_uncited,
            ordered_by=self.ordered_by,
        )


class PassageView(BaseModel):
    """A passage of a source's coverage list with its text, as the Sources tab opens it."""

    ref: str = Field(description="The passage, `<source_id>/<unit_id>`")
    locator: str = Field(description="Where it is in its source")
    text: str = Field(description="Its text, as ingested")
    score: float | None = Field(
        None,
        exclude_if=_none,
        description="Its score; absent when the run had no ranker or the ranking did not score it",
    )
    why: NotReadWhy | None = Field(
        None, exclude_if=_none, description="Why no model read it in full; on `not_read` only"
    )


class SourcePassages(BaseModel):
    """`GET /api/runs/{run_id}/sources/{source_id}/passages`: one page of a source's uncited
    passages, in the order the coverage lists them."""

    source_id: str
    which: Literal["read", "not_read"]
    total: int = Field(description="How many passages the whole list holds")
    offset: int
    ordered_by: Ordering
    items: list[PassageView]


def coverage_of(stages: Sequence[StageResult]) -> list[SourceCoverage] | None:
    """The run's coverage from its `rendering` stage; None when the run recorded none (a check,
    a run that delivered no report, every run before CRL-213)."""
    for stage in reversed(stages):
        if stage.stage == RunState.RENDERING.value and stage.output and COVERAGE in stage.output:
            return [SourceCoverage.model_validate(c) for c in stage.output[COVERAGE]]
    return None


def coverage_counts(stages: Sequence[StageResult]) -> list[CoverageCounts] | None:
    found = coverage_of(stages)
    return None if found is None else [c.counts() for c in found]
