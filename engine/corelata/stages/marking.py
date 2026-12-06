"""The report's handling marking from its sources' (CRL-169). When the pack's lexicon orders its
handling markings (least restrictive first), the analyst states each source's marking and the
engine sets the report's to the most restrictive marking among all the run's sources, cited or
not. The model is not asked for it. Corelata orders markings; it does not interpret a classification
guide, and it does not combine dissemination controls.

Every step fails closed: a run whose sources do not all state a marking stops before any model is
called, and a derivation that meets a source without a marking, or a marking off the list, stops
the stage rather than fall back to a default."""

from collections.abc import Sequence

from corelata.schema import MarkingBasis, ReportBody, Source, SourceStatement
from corelata.stages.context import StageError
from corelata.standards.schema import Lexicon

RULE_SOURCES = "most restrictive stated marking among all the run's sources"


def marking_errors(stated: SourceStatement, lexicon: Lexicon, source: str) -> list[str]:
    """A stated marking must be one of the lexicon's `handling_markings`."""
    marking = stated.handling_marking
    if not marking or marking in lexicon.handling_markings:
        return []
    return [
        f"{source}: handling marking '{marking}' is not in the lexicon "
        f"(allowed: {', '.join(lexicon.handling_markings)})"
    ]


def missing_marking_errors(
    named: Sequence[tuple[str, SourceStatement]], lexicon: Lexicon
) -> list[str]:
    """One error naming each source of a run without a stated marking, when the pack orders its
    markings or another source of the run states one; none when no source of an unordered pack
    states one, which is how every run behaved before."""
    if not lexicon.orders_markings and not any(s.handling_marking for _, s in named):
        return []
    why = (
        "the pack sets the report's handling marking from its sources', so state one for every "
        "source of the run"
        if lexicon.orders_markings
        else "another source of the run has one; state one for every source of the run or for none"
    )
    return [
        f"{name}: no handling marking is stated; {why}"
        for name, stated in named
        if not stated.handling_marking
    ]


def run_marking_errors(sources: Sequence[Source], lexicon: Lexicon) -> list[str]:
    """What stops a run at its start: a stated marking off the list, or a source without one."""
    named = [(f"source {s.name}", s.stated) for s in sources]
    errors = [e for name, stated in named for e in marking_errors(stated, lexicon, name)]
    return errors + missing_marking_errors(named, lexicon)


def derive_marking(sources: Sequence[Source], lexicon: Lexicon) -> MarkingBasis:
    """The most restrictive stated marking among all the run's sources, cited or not: every
    source of a run reaches the report (its entry in the sources section, which carries the
    analyst's stated descriptor and origin; the source summary; the units and digests the writer
    reads). The deciding source is the first, in run order, with that marking."""
    rank = {marking: i for i, marking in enumerate(lexicon.handling_markings)}
    for s in sources:
        marking = s.stated.handling_marking
        if not marking:
            raise StageError("marking", f"source {s.id} has no stated handling marking")
        if marking not in rank:
            raise StageError(
                "marking",
                f"source {s.id}: '{marking}' is not in the lexicon's ordered list of handling "
                "markings",
            )
    deciding = max(sources, key=lambda s: rank[s.stated.handling_marking])
    return MarkingBasis(
        marking=deciding.stated.handling_marking,
        source_id=deciding.id,
        rule=RULE_SOURCES,
        sources={s.id: s.stated.handling_marking for s in sources},
    )


def apply_marking(
    sources: Sequence[Source], lexicon: Lexicon, body: ReportBody
) -> tuple[ReportBody, MarkingBasis | None]:
    """`body` as a canonical `ReportBody` carrying the derived marking, and how it was derived,
    when the lexicon orders its markings; `body` and None when the model chooses it."""
    if not lexicon.orders_markings:
        return body, None
    basis = derive_marking(sources, lexicon)
    fields = {name: getattr(body, name) for name in ReportBody.model_fields}
    return ReportBody(**{**fields, "handling_marking": basis.marking}), basis
