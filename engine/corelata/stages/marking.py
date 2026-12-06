"""The report's handling marking from its sources' (CRL-169). When the pack's lexicon orders its
handling markings (least restrictive first), the analyst states each source's marking and the
engine sets the report's to the most restrictive marking among all the run's sources, cited or
not, the earlier accepted reports the writer reads (their key judgments may be quoted) and, on a
return's rerun, the returned report (the writer reads its disputed claims verbatim). The model is
not asked for it. Corelata orders markings; it does not interpret a classification guide,
and it does not combine dissemination controls.

Every step fails closed: a run whose sources do not all state a marking, that is given an earlier
report whose marking is off the list, or that revises a returned report whose marking is off the
list or no longer recorded, stops before any model is called, and a derivation that meets any of
these stops the stage rather than fall back to a default."""

from collections.abc import Sequence

from corelata.schema import MarkingBasis, PriorReport, ReportBody, Source, SourceStatement
from corelata.stages.context import ReturnedReport, StageError
from corelata.standards.schema import Lexicon

RULE_SOURCES = "most restrictive stated marking among all the run's sources"
RULE_SOURCES_AND_REPORTS = (
    "most restrictive stated marking among all the run's sources and the earlier reports the "
    "writer read"
)
RULE_SOURCES_AND_RETURNED = (
    "most restrictive stated marking among all the run's sources and the returned report this "
    "run revises"
)
RULE_SOURCES_REPORTS_AND_RETURNED = (
    "most restrictive stated marking among all the run's sources, the earlier reports the "
    "writer read and the returned report this run revises"
)
RULES = {
    (False, False): RULE_SOURCES,
    (True, False): RULE_SOURCES_AND_REPORTS,
    (False, True): RULE_SOURCES_AND_RETURNED,
    (True, True): RULE_SOURCES_REPORTS_AND_RETURNED,
}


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


def prior_marking_errors(prior_reports: Sequence[PriorReport], lexicon: Lexicon) -> list[str]:
    """One error per earlier report the writer reads whose marking is not on the ordered list, or
    unknown: it could not be ranked, so it could raise the banner by an unknown amount. None when
    the pack does not order its markings (the model chooses the marking)."""
    if not lexicon.orders_markings:
        return []
    errors = []
    for report in prior_reports:
        marking = report.handling_marking
        if marking in lexicon.handling_markings:
            continue
        why = (
            f"'{marking}' is not in the lexicon's ordered list "
            f"({', '.join(lexicon.handling_markings)})"
            if marking
            else "not recorded"
        )
        errors.append(
            f"earlier report {report.run_id}: handling marking {why}; run without project memory "
            "(pipeline.prior_judgments.max_reports: 0)"
            + (" or add the marking to the list" if marking else "")
        )
    return errors


def returned_marking_errors(returned: ReturnedReport | None, lexicon: Lexicon) -> list[str]:
    """The error for a return's rerun whose returned report's marking is not on the ordered list,
    or no longer recorded: the rerun's writer reads that report's disputed claims verbatim, so
    its marking could raise the banner by an unknown amount. None when the run is no such rerun,
    or the pack does not order its markings (the model chooses the marking)."""
    if returned is None or not lexicon.orders_markings:
        return []
    marking = returned.handling_marking
    if marking in lexicon.handling_markings:
        return []
    why = (
        f"'{marking}' is not in the lexicon's ordered list ({', '.join(lexicon.handling_markings)})"
        if marking
        else "not recorded"
    )
    return [
        f"returned report {returned.run_id or '(deleted)'}: handling marking {why}; start a new "
        "run over the sources instead of returning this one"
    ]


def run_marking_errors(
    sources: Sequence[Source],
    lexicon: Lexicon,
    prior_reports: Sequence[PriorReport] = (),
    returned: ReturnedReport | None = None,
) -> list[str]:
    """What stops a run at its start: a stated marking off the list, a source without one, an
    earlier report the writer would read whose marking is off an ordered list, or, on a return's
    rerun, a returned report whose marking is off it or unrecorded."""
    named = [(f"source {s.name}", s.stated) for s in sources]
    errors = [e for name, stated in named for e in marking_errors(stated, lexicon, name)]
    return (
        errors
        + missing_marking_errors(named, lexicon)
        + prior_marking_errors(prior_reports, lexicon)
        + returned_marking_errors(returned, lexicon)
    )


def derive_marking(
    sources: Sequence[Source],
    lexicon: Lexicon,
    prior_reports: Sequence[PriorReport] = (),
    returned: ReturnedReport | None = None,
) -> MarkingBasis:
    """The most restrictive marking among all the run's sources, cited or not, the earlier
    reports the writer reads and, on a return's rerun, the returned report: every source of a
    run reaches the report (its entry in the sources section, which carries the analyst's stated
    descriptor and origin; the source summary; the units and digests the writer reads),
    `changes_from_previous` quotes earlier key judgments verbatim, and a rerun's writer reads
    the returned report's disputed claims verbatim, whatever the rerun itself still reads. The
    deciding source is the first, in run order, with that marking; an earlier report decides
    only when no source carries it, and the returned report only when neither does."""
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
    errors = prior_marking_errors(prior_reports, lexicon)
    if errors := errors + returned_marking_errors(returned, lexicon):
        raise StageError("marking", "; ".join(errors))
    returned_marking = [returned.handling_marking] if returned else []
    marking = max(
        [s.stated.handling_marking for s in sources]
        + [r.handling_marking for r in prior_reports]
        + returned_marking,
        key=rank.__getitem__,
    )
    source = next((s for s in sources if s.stated.handling_marking == marking), None)
    report = (
        None if source else next((r for r in prior_reports if r.handling_marking == marking), None)
    )
    return MarkingBasis(
        marking=marking,
        source_id=source.id if source else None,
        rule=RULES[bool(prior_reports), returned is not None],
        sources={s.id: s.stated.handling_marking for s in sources},
        prior_reports={r.run_id: r.handling_marking for r in prior_reports},
        prior_report_id=report.run_id if report else None,
        returned_report_id=returned.run_id if returned else None,
        returned_report_marking=returned.handling_marking if returned else None,
    )


def apply_marking(
    sources: Sequence[Source],
    lexicon: Lexicon,
    body: ReportBody,
    prior_reports: Sequence[PriorReport] = (),
    returned: ReturnedReport | None = None,
) -> tuple[ReportBody, MarkingBasis | None]:
    """`body` as a canonical `ReportBody` carrying the derived marking, and how it was derived,
    when the lexicon orders its markings; `body` and None when the model chooses it."""
    if not lexicon.orders_markings:
        return body, None
    basis = derive_marking(sources, lexicon, prior_reports, returned)
    fields = {name: getattr(body, name) for name in ReportBody.model_fields}
    return ReportBody(**{**fields, "handling_marking": basis.marking}), basis
