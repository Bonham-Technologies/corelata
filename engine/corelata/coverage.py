"""Source coverage (CRL-213): which passages of each source the delivered report cites, which a
model read in full without the report citing them, and which no model read in full. A pure
function of the sources, the report's citations and what the run read; no model is called."""

from collections.abc import Collection, Mapping, Sequence
from typing import Literal

from corelata.schema import Source
from corelata.schema.coverage import CoveredPassage, SourceCoverage, UnreadPassage


def _by_score(item: tuple[int, CoveredPassage]) -> tuple[bool, float, int]:
    """Scored first, highest score first, then document order."""
    position, passage = item
    return (passage.score is None, -(passage.score or 0.0), position)


def source_coverage(
    sources: Sequence[Source],
    *,
    cited: Collection[str],
    read: Collection[str],
    digested: Collection[str],
    scores: Mapping[str, float] | None = None,
    method: Literal["ranker", "lexical"] = "ranker",
) -> list[SourceCoverage]:
    """Each unit of each source in exactly one bucket, in this precedence: hidden (counted), cited
    (any delivered claim's evidence; a cited unit that reads as an instruction is still cited),
    suspect and not cited (counted), read (a model answered a request carrying its full text),
    not read (`summarised` when its source was digested, else `withheld` by the writer's budget).
    With `scores` (a ranking, or its lexical fallback) the read and unread lists go highest score
    first, document order breaking ties; a unit the ranking did not score has no score (CRL-220:
    never 0, which would read as scored zero) and goes after the scored ones. Without, document
    order."""
    cited, read, digested = set(cited), set(read), set(digested)
    out: list[SourceCoverage] = []
    for source in sources:
        hidden = suspect = 0
        cited_refs: list[str] = []
        read_list: list[tuple[int, CoveredPassage]] = []
        unread: list[tuple[int, UnreadPassage]] = []
        why = "summarised" if source.id in digested else "withheld"
        for position, (ref, unit) in enumerate(zip(source.refs(), source.units, strict=True)):
            if unit.meta.get("hidden"):
                hidden += 1
            elif ref in cited:
                cited_refs.append(ref)
            elif unit.meta.get("suspect"):
                suspect += 1
            else:
                found = None if scores is None else scores.get(ref)
                score = None if found is None else round(found, 6)
                if ref in read:
                    read_list.append((position, CoveredPassage(ref=ref, score=score)))
                else:
                    unread.append((position, UnreadPassage(ref=ref, score=score, why=why)))
        if scores is not None:
            read_list.sort(key=_by_score)
            unread.sort(key=_by_score)
        out.append(
            SourceCoverage(
                source_id=source.id,
                cited=cited_refs,
                read=[p for _, p in read_list],
                not_read=[p for _, p in unread],
                hidden=hidden,
                suspect_uncited=suspect,
                ordered_by="document" if scores is None else method,
            )
        )
    return out
