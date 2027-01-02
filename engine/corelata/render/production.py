"""The section "How this report was produced" (CRL-139): the lines a profile with
`format.production_statement: true` adds to the end of every render, from the trace alone: the
model each role used, the standards pack and its hash, the audit result and how many claims a
reviewer checked."""

from corelata.schema import ClaimMark, ReportEdits, RunKind, RunRecord, SentenceOrigin
from corelata.schema.challenge import CHALLENGER_ROLE
from corelata.schema.probe import PROBE_STAGE, LikelihoodProbe, probe_of
from corelata.schema.review import checked_by, current_marks
from corelata.standards.schema import ResolvedPack

# Roles that had no part in the report, so the statement's models leave them out: the likelihood
# probe has its own line when asked for (CRL-146), the challenger its annex (CRL-280).
ADVISORY_ROLES = (PROBE_STAGE, CHALLENGER_ROLE)
# The roles in the order a run calls them; a role this list does not know comes after, by name.
ROLE_ORDER = ("gate", "digest", "structurer", "writer", "conveyor", "auditor")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def names(people: list[str]) -> str:
    """ "ana", "ana and bob", "ana, bob and cy"."""
    if len(people) < 2:
        return "".join(people)
    return f"{', '.join(people[:-1])} and {people[-1]}"


def _models(record: RunRecord) -> str:
    by_role: dict[str, list[str]] = {}
    for reused in (part for digest in record.digests for part in digest.reused):
        # CRL-338: a summary kept from an earlier run was written by the writer's model too
        models = by_role.setdefault("writer", [])
        if reused.model not in models:
            models.append(reused.model)
    for call in record.llm_calls:
        if call.ok and call.role not in ADVISORY_ROLES:
            models = by_role.setdefault(call.role, [])
            if call.model not in models:
                models.append(call.model)
    order = {role: i for i, role in enumerate(ROLE_ORDER)}
    roles = sorted(by_role, key=lambda r: (order.get(r, len(order)), r))
    if not roles:
        return "Models: none recorded."
    return "Models: " + "; ".join(f"{r} {', '.join(by_role[r])}" for r in roles) + "."


def production_lines(record: RunRecord, pack: ResolvedPack) -> list[str] | None:
    """The section's lines, or None when the profile leaves it off, the run has no report, or
    the run is a check: a check's report was written elsewhere (CRL-94), so neither its models
    nor review marks (which a check cannot have) say how it was produced. A check of a report
    Corelata delivered and the analyst edited (CRL-168) has the section, with a line on how much
    of it the analyst wrote; its models are those that read the analyst's sentences."""
    report = record.report
    if not pack.format.production_statement or report is None:
        return None
    edits = report.metadata.edits
    if record.kind is RunKind.CHECK and edits is None:
        return None
    profile = f", profile {pack.profile}" if pack.profile else ""
    meta = report.metadata
    audit = (
        f"{_plural(len(meta.open_findings), 'finding')} open at delivery"
        if meta.open_findings
        else "no findings open at delivery"
    )
    if meta.degradations:
        audit += f"; {_plural(len(meta.degradations), 'stage')} incomplete"
    current = current_marks(record.review_marks)
    marked = [current[c.id] for c in report.claims if c.id in current]
    checked = {m.claim_id for m in marked if m.mark is ClaimMark.CHECKED}
    who = names(checked_by(record.review_marks, checked))
    review = f"{len(checked)} of {_plural(len(report.claims), 'claim')} checked"
    if who:
        review += f" by {who}"
    if disputed := len(marked) - len(checked):
        review += f"; {disputed} disputed"
    lines = [
        _models(record),
        f"Standards pack: {pack.name} {pack.version}{profile} (hash {record.pack_hash}).",
        f"Audit: {audit} after {_plural(record.iterations, 'revision')}.",
        f"Review: {review}.",
    ]
    if edits is not None:
        lines.append(f"Edits: {edited_line(edits)}.")
    probe = probe_of(record.stages) if pack.format.likelihood_probe else None
    if probe is not None:
        lines.append(probe_line(probe))
    return lines


def edited_line(edits: ReportEdits) -> str:
    """ "2 of 14 sentences edited by the analyst after drafting" (CRL-168): the sentences the
    analyst rewrote or added, of all the edited report's sentences."""
    by_analyst = sum(1 for s in edits.sentences if s.origin is not SentenceOrigin.MODEL)
    return (
        f"{by_analyst} of {_plural(len(edits.sentences), 'sentence')} edited by the analyst "
        "after drafting"
    )


def probe_line(probe: LikelihoodProbe) -> str:
    """CRL-146: the line `format.likelihood_probe` adds to the section."""
    flagged = len(probe.flagged)
    return (
        "Likelihood probe (advisory): each key judgment's likelihood re-estimated "
        f"{_plural(probe.samples, 'time')} by {probe.model} from its cited evidence alone; "
        f"{flagged} of {_plural(len(probe.judgments), 'key judgment')} flagged as unstable."
    )
