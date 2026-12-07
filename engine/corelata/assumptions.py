"""Key assumptions and indicators (CRL-147, ICD 203 D.6.e(3) and (4)).

A pack turns them on by listing `assumptions` or `indicators` in its template's
`section_order`. With `assumptions` the writer states each claim of kind `assumption` once more
in `assumptions`, with what changes if it is wrong (`if_wrong`) and the key judgments that rest
on it; with `indicators` it ties each indicator to the key judgment or alternative it would move.
Both refer to key judgments and alternatives by number, 1 for the first.

Two kinds of check, as for quotes (CRL-93): what makes an entry meaningless (a claim id that is
no assumption, a number that names nothing, two entries for one claim) is a repair the writer
must make before its draft is accepted (`reply_errors`); what the standard asks of the report
as a whole (every assumption stated with what changes if it is wrong, every key judgment below
high confidence with an indicator) is the engine's check at audit, which a lenient model cannot
waive (`assumption_problems`, `indicator_problems`, applied by
`stages.audit.apply_engine_checks` under icd203.tc.3 and icd203.tc.4)."""

from dataclasses import dataclass, field

from corelata.schema import ClaimKind, Confidence, IndicatorMoves, ReportBody
from corelata.standards.schema import ResolvedPack

ASSUMPTIONS_RULE = "icd203.tc.3"
INDICATORS_RULE = "icd203.tc.4"
ASSUMPTIONS_FIX = (
    "Add an entry to assumptions for each claim of kind assumption, saying in if_wrong what "
    "changes in the analysis, and in which judgments, if it proves wrong."
)
INDICATORS_FIX = (
    "Add at least one indicator for each key judgment below high confidence: an observable "
    "development that would move it, with moves 'judgment' and ref the judgment's number."
)


@dataclass
class Problems:
    """What the engine found, as finding evidence, and the claims it concerns."""

    problems: list[str] = field(default_factory=list)
    claim_ids: list[str] = field(default_factory=list)


def _numbers(n: int) -> str:
    return f"the report has {n}" if n else "the report has none"


def reply_errors(pack: ResolvedPack, body: ReportBody) -> list[str]:
    """Repair messages for a writer's or conveyor's entries that cannot mean anything: an
    assumption entry for a claim that is not of kind assumption, or a second one for the same
    claim, and a number that names no key judgment or alternative. Nothing without the
    sections."""
    errors: list[str] = []
    n_judgments = len(body.key_judgments)
    if pack.assumptions:
        kinds = {c.id: c.kind for c in body.claims}
        seen: set[str] = set()
        for entry in body.assumptions:
            cid = entry.claim_id
            kind = kinds.get(cid)
            if kind is None:
                errors.append(
                    f"assumptions: unknown claim id '{cid}'; give an entry for each claim of "
                    'kind "assumption"'
                )
            elif kind is not ClaimKind.ASSUMPTION:
                errors.append(
                    f"assumptions: claim '{cid}' is a {kind.value}, not an assumption; give "
                    'entries only for claims of kind "assumption"'
                )
            elif cid in seen:
                errors.append(f"assumptions: claim '{cid}' has two entries; give it one")
            seen.add(cid)
            errors += [
                f"assumptions: claim '{cid}' names key judgment {k}; "
                f"{_numbers(n_judgments)} (number them from 1)"
                for k in entry.affects_key_judgments
                if not 1 <= k <= n_judgments
            ]
    if pack.indicators:
        counts = {
            IndicatorMoves.JUDGMENT: ("key judgment", n_judgments),
            IndicatorMoves.ALTERNATIVE: ("alternative", len(body.alternatives)),
        }
        for i, ind in enumerate(body.indicators):
            what, n = counts[ind.moves]
            if not 1 <= ind.ref <= n:
                errors.append(
                    f"indicators[{i}]: there is no {what} {ind.ref}; {_numbers(n)} "
                    "(number them from 1)"
                )
    return errors


def assumption_problems(pack: ResolvedPack, draft: ReportBody) -> Problems:
    """With the `assumptions` section, every claim of kind assumption needs an entry whose
    `if_wrong` says something (icd203.tc.3)."""
    out = Problems()
    if not pack.assumptions:
        return out
    stated = {}
    for entry in draft.assumptions:
        stated[entry.claim_id] = stated.get(entry.claim_id) or bool(entry.if_wrong.strip())
    for c in draft.claims:
        if c.kind is not ClaimKind.ASSUMPTION or stated.get(c.id):
            continue
        if c.id in stated:
            out.problems.append(f"assumption {c.id} does not say what changes if it is wrong")
        else:
            out.problems.append(f"assumption {c.id} has no entry in assumptions")
        out.claim_ids.append(c.id)
    return out


def indicator_problems(pack: ResolvedPack, draft: ReportBody) -> Problems:
    """With the `indicators` section, every key judgment below high confidence needs at least
    one indicator that would move it (icd203.tc.4)."""
    out = Problems()
    if not pack.indicators:
        return out
    moved = {i.ref for i in draft.indicators if i.moves is IndicatorMoves.JUDGMENT}
    for k, kj in enumerate(draft.key_judgments, start=1):
        if kj.confidence is Confidence.HIGH or k in moved:
            continue
        out.problems.append(
            f"key judgment {k} ({kj.confidence.value} confidence) has no indicator that would "
            "move it"
        )
        out.claim_ids += [cid for cid in kj.claim_ids if cid not in out.claim_ids]
    return out
