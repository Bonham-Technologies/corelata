"""Read a run's trace and answer what the review screens ask (spec §10.3): what happened when,
what failed in which iteration, where a claim's evidence sits, how a draft changed between
iterations. Pure functions of RunRecord; the CLI calls them now and the API will from M4a."""

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

from pydantic import BaseModel, Field, ValidationError

from corelata.ingest.units import ocr_note, ocr_page_count, ocr_picture_count
from corelata.processing import derived_processing
from corelata.schema import (
    Claim,
    DigestMaker,
    Finding,
    GateVerdict,
    PriorReport,
    Report,
    ReportBody,
    ReportStatus,
    ReusedSummary,
    RunRecord,
    RunState,
    Source,
    SourceKind,
    SourceStatement,
    Usage,
    Verdict,
    reliability_tier,
)
from corelata.schema.challenge import Challenge, challenge_of
from corelata.schema.changes import (
    ChangeCheck,
    ChangeCheckResult,
    ChangeEffect,
    CheckedReport,
    JudgmentChangeFound,
)
from corelata.schema.coverage import CoverageCounts, coverage_counts
from corelata.schema.overlap import SourceOverlapCount, overlap_counts, overlap_of
from corelata.schema.probe import LikelihoodProbe, probe_of
from corelata.schema.ranking import RankingSummary, ranked_refs, ranking_of, with_first_lines
from corelata.stages.audit import open_findings


def _empty(value: list | str) -> bool:
    return not value


class TraceError(ValueError):
    """A run directory or record the trace tools cannot use; the message says why."""


class SourceSummary(BaseModel):
    id: str
    name: str
    kind: SourceKind
    format: str
    sha256: str  # of the uploaded bytes: joins the run to the project's source list (spec §10.3)
    units: int
    digested: bool
    coglossa_run_id: str | None
    # CRL-96: a Coglossa export's lowest span reliability tier (`schema.reliability_tier`)
    reliability_tier: str | None = None
    ocr_pages: int  # pages whose text OCR recovered from a scan (CRL-95); 0 for none
    ocr_pictures: int  # pictures OCR read text in (CRL-174); 0 for none
    # CRL-137: units the document hides from its reader, kept here and sent to no model, and
    # units whose text reads as an instruction to an AI system (`meta.suspect`)
    hidden_units: int
    suspect_units: int
    # CRL-138: what the analyst stated about the source when the run was queued. The report's
    # entry carries each of these values as stated by the analyst; every other value of the
    # entry the model inferred. Left out when nothing was stated.
    stated: SourceStatement = Field(
        default_factory=SourceStatement, exclude_if=lambda stated: not stated.values()
    )
    # CRL-319: who uploaded it, and who had last changed what is stated when the run was queued;
    # left out when unknown
    uploaded_by: str | None = Field(None, exclude_if=lambda name: name is None)
    stated_by: str | None = Field(None, exclude_if=lambda name: name is None)
    # CRL-278: how the engine says the source's text was made (`corelata.processing`), beside what
    # the analyst stated of it above; left out for a source read as it was written (a factory, so
    # the web client's type says it may be missing)
    processing: str = Field(default_factory=str, exclude_if=_empty)
    # CRL-277: the sources this one overlaps (`schema.overlap`), copied from the run's `overlap`
    # stage so the Sources tab reads them off the summary; left out when there are none
    overlaps: list[SourceOverlapCount] = Field(default_factory=list, exclude_if=_empty)
    # CRL-338: the parts of a digested source's summary that an earlier run or suggestion made and
    # this run read instead of asking the model again, copied from its digest; left out when none
    reused: list[ReusedSummary] = Field(default_factory=list, exclude_if=_empty)


class UnitCount(NamedTuple):
    """What the summary shows of a source's units, when they are counted without being loaded
    (`store.records.unit_counts`, CRL-124)."""

    units: int
    reliability_tier: str | None
    hidden: int = 0  # CRL-137: `meta.hidden` units
    suspect: int = 0  # CRL-137: `meta.suspect` units


class StageLine(BaseModel):
    stage: str
    iteration: int
    ok: bool
    duration_ms: int
    error: str | None


class IterationFindings(BaseModel):
    iteration: int
    failed: list[str]  # rule ids with verdict fail, sorted
    open: list[str]  # finding ids that would loop (fail + blocking/major), sorted
    passed: int
    attested: int
    not_applicable: int


class TraceSummary(BaseModel):
    run_id: str
    state: RunState
    status: ReportStatus | None
    error: str | None
    value_statement: str
    pack_name: str
    pack_hash: str
    profile: str | None
    iterations: int
    max_iterations: int
    sources: list[SourceSummary]
    gate: GateVerdict | None
    stages: list[StageLine]
    findings: list[IterationFindings]
    open_findings: list[Finding]
    usage: Usage
    prompt_versions: dict[str, int]
    # CRL-97: the earlier accepted reports the run was given (the Process tab lists them); left
    # out when there are none
    prior_reports: list[PriorReport] = Field(default_factory=list, exclude_if=_empty)
    # CRL-317: the check of new sources this update came from, without its model calls (the
    # Process tab shows it); left out when there is none
    change_check: ChangeCheckResult | None = Field(None, exclude_if=lambda c: c is None)
    # CRL-146: the likelihood probe's terms next to the writer's (the Process tab shows them);
    # left out when the run did not probe
    likelihood_probe: LikelihoodProbe | None = Field(None, exclude_if=lambda p: p is None)
    # CRL-280: the challenger's counter-case to each key judgment (the Process tab shows them);
    # left out when the run had no challenger
    challenge: Challenge | None = Field(None, exclude_if=lambda c: c is None)
    # CRL-171: the ranker's model and the units the gate and the writer read in full by its
    # scores (the Process tab shows them); left out when the run had no ranker
    ranking: RankingSummary | None = Field(None, exclude_if=lambda r: r is None)
    # CRL-213: per source, how many passages the report cites, how many a model read in full
    # without citing them, how many no model read in full (the Sources tab shows them); left out
    # when the run recorded none (a check, a run that delivered no report, older runs)
    coverage: list[CoverageCounts] | None = Field(None, exclude_if=lambda c: c is None)


class EvidenceUnit(BaseModel):
    ref: str
    source_id: str
    source_name: str
    locator: str
    text: str


class ClaimProvenance(BaseModel):
    claim: Claim
    evidence: list[EvidenceUnit]
    cited_by: list[str]  # "key_judgments[0]", "analysis[1].paragraphs[2]", "alternatives[0]"


class DraftChanges(BaseModel):
    title_changed: bool
    claims_added: list[str]
    claims_removed: list[str]
    claims_reworded: list[str]
    key_judgments_changed: bool
    sections_changed: list[str]  # headings whose paragraphs differ, or that appear/disappear


class CallSummary(BaseModel):
    """An LLMCallRecord without its request and response bodies or the model's reasoning (the
    trace download has them)."""

    role: str
    backend: str
    model: str
    prompt_id: str
    prompt_version: int
    attempt: int
    ok: bool
    latency_ms: int
    tokens_in: int | None
    tokens_out: int | None
    error: str | None


class DraftStep(BaseModel):
    role: str
    iteration: int
    changes: DraftChanges | None  # against the draft before it; None for the first draft


class RunTrace(BaseModel):
    """`GET /api/runs/{id}/trace` (spec §10.1): the summary plus what the Process tab shows
    (spec §10.3) — how each draft changed the one before it, and every model call."""

    summary: TraceSummary
    drafts: list[DraftStep]
    calls: list[CallSummary]


def delivered_open_findings(record: RunRecord) -> list[Finding]:
    """What the appendix lists: the findings `metadata.open_findings` names, which are the last
    completed audit's looping failures (the previous one's when the last audit did not complete,
    R-M11-2, less any engine-check failure the engine no longer finds on the delivered draft,
    CRL-30)."""
    if record.report is None:
        return []
    ids = set(record.report.metadata.open_findings)
    return [f for f in record.findings if f.id in ids]


def load_record(run_dir: Path) -> RunRecord:
    path = run_dir / "trace.json"
    if not path.is_file():
        raise TraceError(f"no trace.json in {run_dir}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise TraceError(f"{path}: trace.json is not valid JSON: {e}") from e
    try:
        return RunRecord.model_validate(data)
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(p) for p in first["loc"]) or "(top level)"
        raise TraceError(
            f"{path}: trace.json is not a Corelata run record ({where}: {first['msg']})"
        ) from e


def ranked_texts(ranking: RankingSummary | None, sources: Sequence[Source]) -> dict[str, str]:
    """The text of each unit the ranking lists that `sources` hold, by ref (CRL-233)."""
    wanted = ranked_refs(ranking)
    return {ref: u.text for s in sources for u in s.units if (ref := f"{s.id}/{u.id}") in wanted}


def unit_count(source: Source) -> UnitCount:
    return UnitCount(
        len(source.units),
        reliability_tier(source),
        hidden=sum(bool(u.meta.get("hidden")) for u in source.units),
        suspect=sum(bool(u.meta.get("suspect")) for u in source.units),
    )


def hidden_note(n: int) -> str:
    """What a reader is told about a source's hidden text (CRL-137), as the Sources tab says it."""
    return f"{n} hidden passage{'' if n == 1 else 's'} withheld from the models"


def suspect_note(n: int) -> str:
    """What a reader is told about a source's suspect units (CRL-137)."""
    return f"{n} passage{'' if n == 1 else 's'} read as instructions to an AI"


def summarize(
    record: RunRecord,
    units: Mapping[str, UnitCount] | None = None,
    coverage: list[CoverageCounts] | None = None,
    ranked: Mapping[str, str] | None = None,
) -> TraceSummary:
    """`units`: each source's counted units, for a record loaded without them; None counts the
    record's own. `coverage`: the coverage counts the database took, for a record loaded without
    the coverage lists (CRL-219); None counts the record's stages' own (none, when they were left
    out). `ranked`: the text of each unit the ranking lists, by ref, for such a record; None reads
    the record's own (`ranked_texts`)."""
    if units is None:
        units = {s.id: unit_count(s) for s in record.sources}
    ranking = ranking_of(record.stages)
    if ranked is None:
        ranked = ranked_texts(ranking, record.sources)
    digests = {d.source_id: d for d in record.digests}
    overlap = overlap_of(record.stages)
    by_iteration: dict[int, list[Finding]] = {}
    for f in record.findings:
        by_iteration.setdefault(f.iteration, []).append(f)
    findings = [
        IterationFindings(
            iteration=it,
            failed=sorted(f.rule_id for f in fs if f.verdict is Verdict.FAIL),
            open=sorted(f.id for f in open_findings(fs)),
            passed=sum(f.verdict is Verdict.PASS for f in fs),
            attested=sum(f.verdict is Verdict.ATTESTED for f in fs),
            not_applicable=sum(f.verdict is Verdict.NOT_APPLICABLE for f in fs),
        )
        for it, fs in sorted(by_iteration.items())
    ]
    return TraceSummary(
        run_id=record.run_id,
        state=record.state,
        status=record.status,
        error=record.error,
        value_statement=record.value_statement,
        pack_name=record.pack_name,
        pack_hash=record.pack_hash,
        profile=record.profile,
        iterations=record.iterations,
        max_iterations=record.max_iterations,
        sources=[
            SourceSummary(
                id=s.id,
                name=s.name,
                kind=s.kind,
                format=s.format,
                sha256=s.sha256,
                units=units[s.id].units,
                digested=s.id in digests,
                coglossa_run_id=s.provenance.get("coglossa_run_id"),
                reliability_tier=units[s.id].reliability_tier,
                ocr_pages=ocr_page_count(s),
                ocr_pictures=ocr_picture_count(s),
                hidden_units=units[s.id].hidden,
                suspect_units=units[s.id].suspect,
                stated=s.stated,
                uploaded_by=s.uploaded_by,
                stated_by=s.stated_by,
                processing=derived_processing(s),
                overlaps=overlap_counts(overlap, s.id),
                reused=digests[s.id].reused if s.id in digests else [],
            )
            for s in record.sources
        ],
        gate=record.gate,
        stages=[
            StageLine(
                stage=s.stage,
                iteration=s.iteration,
                ok=s.ok,
                duration_ms=int((s.finished_at - s.started_at).total_seconds() * 1000),
                error=s.error,
            )
            for s in record.stages
        ],
        findings=findings,
        open_findings=delivered_open_findings(record),
        usage=record.usage,
        prompt_versions=record.prompt_versions,
        prior_reports=record.prior_reports,
        change_check=change_check_result(record.change_check),
        likelihood_probe=probe_of(record.stages),
        challenge=challenge_of(record.stages),
        ranking=with_first_lines(ranking, ranked),
        coverage=coverage if coverage is not None else coverage_counts(record.stages),
    )


def claim_provenance(record: RunRecord, claim_id: str) -> ClaimProvenance:
    if record.report is None:
        raise TraceError(f"run {record.run_id} has no report (state {record.state.value})")
    return report_claim_provenance(record.run_id, record.report, record.sources, claim_id)


def report_claim_provenance(
    run_id: str, report: Report, sources: Sequence[Source], claim_id: str
) -> ClaimProvenance:
    """`claim_provenance` from the only parts of the record it reads: the report and the
    sources' units (the API's claim read loads no more, CRL-103)."""
    claim = next((c for c in report.claims if c.id == claim_id), None)
    if claim is None:
        raise TraceError(f"unknown claim id '{claim_id}' in run {run_id}")
    units = {
        f"{s.id}/{u.id}": EvidenceUnit(
            ref=f"{s.id}/{u.id}", source_id=s.id, source_name=s.name, locator=u.locator, text=u.text
        )
        for s in sources
        for u in s.units
    }
    evidence = [units[r] for r in claim.evidence if r in units]
    cited_by = [
        f"key_judgments[{i}]"
        for i, kj in enumerate(report.key_judgments)
        if claim_id in kj.claim_ids
    ]
    for si, section in enumerate(report.analysis):
        for pi, p in enumerate(section.paragraphs):
            if claim_id in p.claim_ids:
                cited_by.append(f"analysis[{si}].paragraphs[{pi}]")
    cited_by += [
        f"alternatives[{i}]" for i, a in enumerate(report.alternatives) if claim_id in a.claim_ids
    ]
    return ClaimProvenance(claim=claim, evidence=evidence, cited_by=cited_by)


def draft_changes(prev: ReportBody, new: ReportBody) -> DraftChanges:
    before = {c.id: c for c in prev.claims}
    after = {c.id: c for c in new.claims}
    prev_sections = {s.heading: [p.model_dump() for p in s.paragraphs] for s in prev.analysis}
    new_sections = {s.heading: [p.model_dump() for p in s.paragraphs] for s in new.analysis}
    return DraftChanges(
        title_changed=prev.title != new.title,
        claims_added=sorted(set(after) - set(before)),
        claims_removed=sorted(set(before) - set(after)),
        claims_reworded=sorted(
            cid for cid in before.keys() & after.keys() if before[cid] != after[cid]
        ),
        key_judgments_changed=[k.model_dump() for k in prev.key_judgments]
        != [k.model_dump() for k in new.key_judgments],
        sections_changed=sorted(
            h
            for h in prev_sections.keys() | new_sections.keys()
            if prev_sections.get(h) != new_sections.get(h)
        ),
    )


def run_trace(
    record: RunRecord,
    units: Mapping[str, UnitCount] | None = None,
    coverage: list[CoverageCounts] | None = None,
    ranked: Mapping[str, str] | None = None,
) -> RunTrace:
    """`units`, `coverage` and `ranked`: as for `summarize`."""
    steps: list[DraftStep] = []
    prev: ReportBody | None = None
    for draft in record.drafts:
        changes = None if prev is None else draft_changes(prev, draft.report)
        steps.append(DraftStep(role=draft.role, iteration=draft.iteration, changes=changes))
        prev = draft.report
    calls = [
        CallSummary.model_validate(
            c.model_dump(exclude={"request", "response", "reasoning", "reasoning_chars"})
        )
        for c in record.llm_calls
    ]
    summary = summarize(record, units, coverage, ranked)
    return RunTrace(summary=summary, drafts=steps, calls=calls)


def overlap_line(count: SourceOverlapCount, names: Mapping[str, str]) -> str:
    """CRL-277: `shares 3 passages with src2 (reprint.txt)`."""
    passages = "passage" if count.passages == 1 else "passages"
    return (
        f"shares {count.passages} {passages} with {count.source_id} "
        f"({names.get(count.source_id, '?')})"
    )


def probe_lines(probe: LikelihoodProbe) -> list[str]:
    """CRL-146: each probed key judgment, the writer's term and the terms re-estimated."""
    out = [f"likelihood probe (advisory, {probe.samples} samples per key judgment):"]
    for j in probe.judgments:
        line = (
            f"  key judgment {j.key_judgment}: writer '{j.writer_term}'; re-estimated "
            f"{', '.join(j.samples) or 'nothing'}"
        )
        if j.errors:
            line += f"; {len(j.errors)} call{'' if len(j.errors) == 1 else 's'} failed"
        out.append(line + ("  FLAGGED" if j.flagged else ""))
    return out


def challenge_lines(challenge: Challenge) -> list[str]:
    """CRL-280: each key judgment's counter-case and the words it quotes."""
    out = [f"counter-cases to the key judgments (advisory, by {challenge.model}):"]
    for j in challenge.judgments:
        found = j.counter_case or "no counter-case found"
        if j.error is not None:
            found = f"the call failed: {j.error}"
        out.append(f"  key judgment {j.key_judgment}: {found}")
        out += [f'    {q.ref}: "{q.text}"' for q in j.quotes]
    return out


def change_check_result(check: ChangeCheck | None) -> ChangeCheckResult | None:
    """The check without its model calls (CRL-317): what the review screens show of it."""
    if check is None:
        return None
    return ChangeCheckResult(**{name: getattr(check, name) for name in _CHECK_FIELDS})


_CHECK_FIELDS = tuple(ChangeCheckResult.model_fields)
_EFFECTS = {
    ChangeEffect.SUPPORTS: "supports",
    ChangeEffect.CONTRADICTS: "contradicts",
    ChangeEffect.INDICATOR_OBSERVED: "indicator observed for",
}


def change_lines(
    reports: Sequence[CheckedReport], findings: Sequence[JudgmentChangeFound]
) -> list[str]:
    """CRL-317: for each accepted report, what the new sources change of it."""
    out: list[str] = []
    for r in reports:
        out.append(f"  {r.run_id} {r.accepted_at:%Y-%m-%d} {r.title}")
        found = [f for f in findings if f.run_id == r.run_id]
        if r.cut:
            out.append("    not checked: over the token budget")
        elif not found:
            out.append("    no change found")
        for f in found:
            out.append(f"    {_EFFECTS[f.effect]} key judgment {f.judgment}: {f.judgment_text}")
            if f.indicator is not None:
                out.append(f"      indicator: {f.indicator}")
            out.append(f"      why: {f.reason} ({', '.join(p.ref for p in f.passages)})")
    return out


def ranking_lines(ranking: RankingSummary) -> list[str]:
    """CRL-171: who chose the passages read in full, and each one's rank and score."""
    if ranking.method == "ranker":
        head = f"passages chosen by {ranking.model} ({ranking.kind}, {ranking.units} units scored):"
    else:
        head = (
            f"passages chosen by lexical weighting (ranker {ranking.model} failed: "
            f"{ranking.error}):"
        )
    out = [head]
    for label, units in (("gate", ranking.gate_units), ("writer", ranking.writer_units)):
        shown = ", ".join(f"#{u.rank} {u.ref} ({u.score:g})" for u in units)
        out.append(f"  {label}: {shown or 'none'}")
    return out


def coverage_line(c: CoverageCounts) -> str:
    """CRL-213: one source's coverage, as `corelata trace` prints it."""
    line = (
        f"  {c.source_id}: {c.cited} of {c.passages} passages cited; "
        f"{c.read} read in full, not cited; "
        f"{c.not_read_summarised + c.not_read_withheld} not read in full"
    )
    why = []
    if c.not_read_summarised:
        why.append(f"{c.not_read_summarised} known only from its source's summary")
    if c.not_read_withheld:
        why.append(f"{c.not_read_withheld} left out for length")
    line += f" ({', '.join(why)})" if why else ""
    line += f"; {c.hidden} hidden" if c.hidden else ""
    if c.suspect_uncited:
        line += f"; {c.suspect_uncited} read as instructions to an AI, not cited"
    return line


_MADE_FOR = {
    DigestMaker.RUN: "run",
    DigestMaker.SUGGESTION: "suggestion",
    DigestMaker.CHANGE_CHECK: "check of new sources",
}


def reused_line(r: ReusedSummary, run_id: str) -> str:
    """Where one reused summary came from (CRL-338)."""
    maker = (
        "an earlier attempt of this run"
        if r.made_by_id == run_id
        else f"{_MADE_FOR[r.made_by]} {r.made_by_id}"
    )
    return (
        f"summary part {r.part} of {r.of}: reused from {maker}, made "
        f"{r.made_at:%Y-%m-%d %H:%M} by {r.model} ({r.backend})"
    )


def format_summary(s: TraceSummary, degradations: Sequence[str] = ()) -> str:
    """`degradations` are the delivered report's (`metadata.degradations`); the summary model
    does not carry them, so the schemas stay as they are."""
    out: list[str] = []
    if s.state is RunState.COMPLETED and s.status is not None:
        out.append(
            f"run {s.run_id}: completed {s.status.value} after {s.iterations} revision(s) "
            f"(max {s.max_iterations})"
        )
    else:
        out.append(f"run {s.run_id}: {s.state.value}" + (f": {s.error}" if s.error else ""))
    out += [f"degraded: {line}" for line in degradations]
    out.append(
        f"pack: {s.pack_name}@{s.pack_hash}" + (f" profile {s.profile}" if s.profile else "")
    )
    out.append(f"statement: {s.value_statement}")
    if s.prior_reports:
        out.append("earlier accepted reports:")
        out += [
            f"  {p.run_id} {p.accepted_at:%Y-%m-%d} {p.title}"
            + (" (cut: over the token budget)" if p.cut else "")
            for p in s.prior_reports
        ]
    if s.change_check is not None:
        new = ", ".join(c.name for c in s.change_check.sources)
        out.append(f"update from a check of new sources ({new}):")
        out += change_lines(s.change_check.reports, s.change_check.findings)
    out.append("sources:")
    names = {src.id: src.name for src in s.sources}
    for src in s.sources:
        extra = f", Coglossa run {src.coglossa_run_id}" if src.coglossa_run_id else ""
        extra += f", reliability tier {src.reliability_tier}" if src.reliability_tier else ""
        extra += ", digested" if src.digested else ""
        ocr = ocr_note(src.ocr_pages, src.ocr_pictures)
        extra += f", {ocr}" if src.ocr_pages or src.ocr_pictures else ""
        extra += f", {hidden_note(src.hidden_units)}" if src.hidden_units else ""
        extra += f", {suspect_note(src.suspect_units)}" if src.suspect_units else ""
        out.append(f"  {src.id} {src.name} ({src.format}, {src.units} units{extra})")
        out += [f"    processing: {src.processing}"] if src.processing else []
        stated = src.stated.values().items()
        out += [f"    {name}: {value} (stated by analyst)" for name, value in stated]
        out += [f"    {overlap_line(c, names)}" for c in src.overlaps]
        out += [f"    {reused_line(r, s.run_id)}" for r in src.reused]
    if s.gate is not None:
        supported = "supported" if s.gate.supported else "not supported"
        out.append(f"gate: {supported}, {s.gate.substance.value}; {' '.join(s.gate.reasons)}")
    out.append("stages:")
    for st in s.stages:
        flag = "ok  " if st.ok else "FAIL"
        err = f"  {st.error}" if st.error else ""
        out.append(f"  {st.stage:<11} it{st.iteration}  {flag} {st.duration_ms:>6} ms{err}")
    if s.findings:
        out.append("findings:")
        for it in s.findings:
            failed = ", ".join(it.failed) if it.failed else "none"
            out.append(
                f"  iteration {it.iteration}: failed {failed}; open {len(it.open)}; "
                f"passed {it.passed}; attested {it.attested}; n/a {it.not_applicable}"
            )
    if s.ranking is not None:
        out += ranking_lines(s.ranking)
    if s.coverage is not None:
        out.append("coverage (passages the report cites, and those read in full or not):")
        out += [coverage_line(c) for c in s.coverage]
    if s.likelihood_probe is not None:
        out += probe_lines(s.likelihood_probe)
    if s.challenge is not None:
        out += challenge_lines(s.challenge)
    if s.open_findings:
        out.append("open at delivery:")
        out += [f"  {f.id} ({f.severity}): {f.evidence}" for f in s.open_findings]
    by_role = "; ".join(
        f"{role} {u.get('calls', 0)} call(s), "
        f"{u.get('tokens_in', 0)} in / {u.get('tokens_out', 0)} out"
        for role, u in sorted(s.usage.by_role.items())
    )
    out.append(
        f"usage: {s.usage.calls} calls, {s.usage.tokens_in} in / {s.usage.tokens_out} out tokens"
        + (f"; {by_role}" if by_role else "")
    )
    return "\n".join(out) + "\n"
