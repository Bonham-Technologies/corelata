"""The optional ranker's record (CRL-171). With `roles.ranker` set, a report run scores every unit
of its own sources against the value statement once, after ingest, and records it as the output
of one stage named `ranking`; the gate's and the writer's choices are recorded with their stages'
outputs (`ranked_units`), so nothing needs a column of its own. No index outlives the run."""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

from corelata.schema.run import RunState, StageResult

RANKING_STAGE = "ranking"
RANKED_UNITS = "ranked_units"  # the key a gating or drafting stage output lists them under


FIRST_LINE_MAX = 160  # characters of a ranked unit's first line the trace summary carries


def _none(value: str | None) -> bool:
    return value is None


def first_line(text: str) -> str:
    """A unit's first non-blank line with its whitespace collapsed, cut at `FIRST_LINE_MAX`
    characters with an ellipsis (CRL-233)."""
    line = next((" ".join(ln.split()) for ln in text.splitlines() if ln.strip()), "")
    return line if len(line) <= FIRST_LINE_MAX else line[: FIRST_LINE_MAX - 1].rstrip() + "…"


class RankedUnit(BaseModel):
    ref: str = Field(description="The unit chosen, `<source_id>/<unit_id>`")
    score: float = Field(description="Its score: the ranker's, or the lexical weighting's")
    rank: int = Field(description="Its place among the units it was chosen from, from 1")
    first_line: str | None = Field(
        None,
        exclude_if=_none,
        description="The trace summary's only: the unit's first line of text, cut at "
        f"{FIRST_LINE_MAX} characters (CRL-233); absent from a stage's output, and when the "
        "unit is not found",
    )


class RankingOutput(BaseModel):
    """The `ranking` stage's output."""

    model: str = Field(description="The ranker's model id, as sent to the server")
    kind: Literal["embeddings", "rerank"] = Field(description="The ranker model's kind")
    method: Literal["ranker", "lexical"] = Field(
        description="`ranker`: the scores are the ranker's; `lexical`: the ranker failed and the "
        "units were scored by a BM25-style lexical weighting instead"
    )
    units: int = Field(description="The units scored")
    error: str | None = Field(
        None, exclude_if=_none, description="Why the ranker failed; absent when it did not"
    )


class RankingSummary(RankingOutput):
    """What the trace summary and the Process tab show of a run's ranking."""

    gate_units: list[RankedUnit] = Field(
        description="The units the gate read in full, in the order chosen (its last call)"
    )
    writer_units: list[RankedUnit] = Field(
        description="The units of digested sources the writer read in full beside their digests "
        "(its last call)"
    )


def ranked_output(units: list[RankedUnit]) -> dict[str, Any]:
    """A gating or drafting stage output's `ranked_units`."""
    return {RANKED_UNITS: [u.model_dump() for u in units]}


def _last_ranked(stages: Sequence[StageResult], state: RunState) -> list[RankedUnit]:
    for stage in reversed(stages):
        if stage.stage == state.value and stage.ok and stage.output is not None:
            return [RankedUnit.model_validate(u) for u in stage.output.get(RANKED_UNITS, [])]
    return []


def ranking_of(stages: Sequence[StageResult]) -> RankingSummary | None:
    """The run's ranking: its `ranking` stage's output with the units the last completed gating
    and drafting stages chose; None when the run had no ranker (every run before CRL-171)."""
    for stage in reversed(stages):
        if stage.stage == RANKING_STAGE and stage.output is not None:
            return RankingSummary(
                **RankingOutput.model_validate(stage.output).model_dump(),
                gate_units=_last_ranked(stages, RunState.GATING),
                writer_units=_last_ranked(stages, RunState.DRAFTING),
            )
    return None


def ranked_refs(ranking: RankingSummary | None) -> set[str]:
    """The refs of the units the summary's ranking lists, gate's and writer's."""
    if ranking is None:
        return set()
    return {u.ref for u in [*ranking.gate_units, *ranking.writer_units]}


def with_first_lines(
    ranking: RankingSummary | None, texts: Mapping[str, str]
) -> RankingSummary | None:
    """The ranking with each listed unit's `first_line` from `texts` (its text by ref), so the
    Process tab can say what a passage is (CRL-233); a unit `texts` lacks keeps none."""
    if ranking is None:
        return None

    def lined(units: Iterable[RankedUnit]) -> list[RankedUnit]:
        return [
            u.model_copy(update={"first_line": first_line(texts[u.ref]) or None})
            if u.ref in texts
            else u
            for u in units
        ]

    return ranking.model_copy(
        update={
            "gate_units": lined(ranking.gate_units),
            "writer_units": lined(ranking.writer_units),
        }
    )
