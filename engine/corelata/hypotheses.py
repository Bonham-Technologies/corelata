"""The hypotheses-by-evidence matrix (CRL-149, ICD 203 D.6.e(4): "the systematic evaluation of
differing hypotheses", icd203.tc.4).

A pack turns it on by listing `hypotheses_matrix` in its template's `section_order`. The writer
then says, for the main judgment (`main_judgment_evidence`, the first key judgment) and for each
alternative, which claims are consistent with it and which inconsistent; an alternative that no
claim tells apart from the main judgment says so with `no_discriminating_evidence`. The review
screen shows one row per claim and one column per hypothesis; the renders do not show it (the
owner's option A).

Two kinds of check, as for key assumptions (CRL-147): what makes an entry meaningless (an id that
names no claim, a claim both consistent and inconsistent with one hypothesis, the flag beside
inconsistent claims, no main judgment column) is a repair the writer or conveyor must make before
its draft is accepted (`reply_errors`); an alternative never tested against the evidence (no
inconsistent claim and no flag) is the engine's check at audit under icd203.tc.4, which a
lenient model cannot waive (`hypothesis_problems`, applied by
`stages.audit.apply_engine_checks`)."""

from corelata.assumptions import Problems
from corelata.schema import Alternative, HypothesisEvidence, ReportBody
from corelata.standards.schema import ResolvedPack

HYPOTHESES_RULE = "icd203.tc.4"
HYPOTHESES_FIX = (
    "Name for each alternative the claims inconsistent with it (inconsistent), the evidence that "
    "tells it apart from the main judgment, or set no_discriminating_evidence when no claim does."
)
MISSING_MAIN = (
    "main_judgment_evidence: missing; say which claims are consistent and which inconsistent "
    "with the main judgment, the first key judgment"
)


def _column_errors(
    where: str, column: HypothesisEvidence | Alternative, known: set[str]
) -> list[str]:
    errors = [
        f"{where}.{name}: unknown claim id '{cid}'; name only ids in claims"
        for name in ("consistent", "inconsistent")
        for cid in dict.fromkeys(getattr(column, name))
        if cid not in known
    ]
    inconsistent = set(column.inconsistent)
    errors += [
        f"{where}: claim '{cid}' is both consistent and inconsistent; put it in one list"
        for cid in dict.fromkeys(column.consistent)
        if cid in inconsistent and cid in known
    ]
    return errors


def reply_errors(pack: ResolvedPack, body: ReportBody) -> list[str]:
    """Repair messages for a writer's or conveyor's matrix that cannot mean anything, every one
    of them at once. Nothing without the section."""
    if not pack.hypotheses_matrix:
        return []
    known = {c.id for c in body.claims}
    main = body.main_judgment_evidence
    errors = (
        [MISSING_MAIN] if main is None else _column_errors("main_judgment_evidence", main, known)
    )
    for i, alt in enumerate(body.alternatives):
        where = f"alternatives[{i}]"
        errors += _column_errors(where, alt, known)
        if alt.no_discriminating_evidence and alt.inconsistent:
            errors.append(
                f"{where}: no_discriminating_evidence is true but inconsistent names claims; set "
                "it true only when no claim is inconsistent with the hypothesis"
            )
    return errors


def hypothesis_problems(pack: ResolvedPack, draft: ReportBody) -> Problems:
    """With the `hypotheses_matrix` section, every alternative needs at least one inconsistent
    claim or the explicit "no discriminating evidence" flag (icd203.tc.4): otherwise nothing
    shows it was ever tested against the evidence."""
    out = Problems()
    if not pack.hypotheses_matrix:
        return out
    for k, alt in enumerate(draft.alternatives, start=1):
        if alt.inconsistent or alt.no_discriminating_evidence:
            continue
        out.problems.append(
            f"alternative {k} ({alt.hypothesis}) has no inconsistent claim and is not flagged as "
            "having no discriminating evidence"
        )
        out.claim_ids += [
            cid for cid in [*alt.claim_ids, *alt.consistent] if cid not in out.claim_ids
        ]
    return out
