"""A run's rows as the trace record and back (spec §8.4 invariant 5: every export is derived
from stored rows). `load_record` rebuilds the `RunRecord` that `corelata run` would have
written; `save_outcome` stores what a finished (or cancelled, or failed) run produced."""

import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from pydantic import TypeAdapter
from sqlalchemy import Integer, Text, bindparam, func, literal_column, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from corelata.llm.agent import CallLog
from corelata.schema import (
    ChangeCheck,
    Digest,
    Finding,
    GateVerdict,
    PriorReport,
    Report,
    ReportStatus,
    RunKind,
    RunRecord,
    RunState,
    Source,
    SourceKind,
)
from corelata.schema.context import ContextPassage, PassageContext, PassageHeader
from corelata.schema.coverage import (
    COVERAGE,
    CoverageCounts,
    CoveredPassage,
    Ordering,
    UnreadPassage,
)
from corelata.schema.document import BlockKind
from corelata.schema.source import lowest_tier
from corelata.stages.structure import REPORT_ID
from corelata.store import runs
from corelata.store.models import Run, RunSource, SourceRow, SourceUnitRow, StageResultRow
from corelata.trace import UnitCount


async def load_sources(
    s: AsyncSession, run_id: uuid.UUID, *, refs: Iterable[str] | None = None
) -> list[Source]:
    """The run's sources, named src1, src2, … by their position (RunSource.ordinal). `refs`
    ("src2/u14"): each source with only the units these name, none for a source they do not
    name; a claim read fetches its evidence and not the whole source (CRL-124)."""
    wanted: dict[str, set[str]] = {}
    for ref in refs or ():
        source_id, _, unit_id = ref.partition("/")
        wanted.setdefault(source_id, set()).add(unit_id)
    return [
        await runs.load_source(
            s,
            await runs.get_source(s, sid),
            as_id=f"src{i}",
            unit_ids=None if refs is None else wanted.get(f"src{i}", set()),
            **queued._asdict(),  # as the run was queued with it (CRL-138, CRL-319)
        )
        for i, (sid, queued) in enumerate(await runs.run_sources(s, run_id), start=1)
    ]


async def load_checked_report(
    s: AsyncSession, run: Run, *, with_units: bool = True
) -> Source | None:
    """A check run's report as the pipeline reads it (source id `report`, CRL-94); None for a
    report run."""
    if run.report_source_id is None:
        return None
    row = await runs.get_source(s, run.report_source_id)
    return await runs.load_source(s, row, as_id=REPORT_ID, unit_ids=None if with_units else ())


async def unit_counts(s: AsyncSession, run_id: uuid.UUID) -> dict[str, UnitCount]:
    """Each of the run's sources' unit count, Coglossa reliability tier and hidden and suspect
    units (CRL-137), counted in the database without reading a unit's text (CRL-124): what the
    trace summary shows of them."""
    tiers = func.array_agg(func.distinct(SourceUnitRow.meta["reliability"].astext)).filter(
        SourceRow.kind == SourceKind.COGLOSSA_EXPORT.value
    )
    hidden = func.count(SourceUnitRow.ordinal).filter(SourceUnitRow.meta["hidden"].astext == "true")
    suspect = func.count(SourceUnitRow.ordinal).filter(
        SourceUnitRow.meta["suspect"].astext == "true"
    )
    rows = await s.execute(
        select(func.count(SourceUnitRow.ordinal), tiers, hidden, suspect)
        .select_from(RunSource)
        .join(SourceRow, SourceRow.id == RunSource.source_id)
        .outerjoin(SourceUnitRow, SourceUnitRow.source_id == RunSource.source_id)
        .where(RunSource.run_id == run_id)
        .group_by(RunSource.ordinal)
        .order_by(RunSource.ordinal)
    )
    return {
        f"src{i}": UnitCount(
            units=count,
            reliability_tier=lowest_tier(found or ()),
            hidden=n_hidden,
            suspect=n_suspect,
        )
        for i, (count, found, n_hidden, n_suspect) in enumerate(rows, start=1)
    }


# CRL-213: one source's entry of the `rendering` stage output's `coverage`, and a page of one of
# its lists, picked in the database: Python never sees the rest of a list that can run to
# `ingest.max_units_per_source` entries (~3 MB), so a page validates at most a page of entries
_ONE_SOURCE = literal_column("'$.coverage[*] ? (@.source_id == $sid)'::jsonpath")
_SLICE = literal_column("'$[$from to $to]'::jsonpath")
_COVERED = TypeAdapter(list[CoveredPassage])
_UNREAD = TypeAdapter(list[UnreadPassage])


@dataclass(frozen=True)
class CoveragePage:
    ordered_by: Ordering
    total: int  # the whole list's length
    items: list[CoveredPassage] | list[UnreadPassage]


async def coverage_page(
    s: AsyncSession,
    run_id: uuid.UUID,
    source_id: str,
    which: Literal["read", "not_read"],
    *,
    offset: int,
    limit: int,
) -> CoveragePage | None:
    """A page of one source's `read` or `not_read` list (CRL-213), with the list's length, from
    the run's latest `rendering` stage output; None when the run recorded no coverage, or none for
    that source. The source, the list and the page's bounds are bound parameters; a page past the
    end is empty."""
    entry = (
        select(
            func.jsonb_path_query_first(
                StageResultRow.output, _ONE_SOURCE, func.jsonb_build_object("sid", source_id)
            ).label("entry")
        )
        .where(StageResultRow.run_id == run_id, StageResultRow.stage == RunState.RENDERING.value)
        .order_by(StageResultRow.ordinal.desc())
        .limit(1)
        .subquery()
    )
    listed = entry.c.entry.op("->")(bindparam("which", which, type_=Text))
    bounds = func.jsonb_build_object(
        "from",
        bindparam("first", offset, type_=Integer),
        "to",
        bindparam("last", offset + limit - 1, type_=Integer),
    )
    row = (
        await s.execute(
            select(
                entry.c.entry.op("->>")(bindparam("key", "ordered_by", type_=Text)),
                func.jsonb_array_length(listed),
                func.jsonb_path_query_array(listed, _SLICE, bounds).cast(Text),
            )
        )
    ).one_or_none()
    if row is None or row[0] is None:
        return None
    ordered_by, total, page = row
    adapter = _UNREAD if which == "not_read" else _COVERED
    return CoveragePage(ordered_by=ordered_by, total=total, items=adapter.validate_json(page))


# CRL-315: a Word table cell's locator (`ingest.docx`)
_CELL = re.compile(r"(table \d+) row (\d+) (col \d+)")


def _heading_locator(kind: str, locator: str) -> str | None:
    """The locator of the first row's cell above a Word table cell; None for any other passage
    and for a cell of the first row."""
    place = _CELL.fullmatch(locator) if kind == BlockKind.TABLE_CELL else None
    return f"{place[1]} row 1 {place[3]}" if place is not None and place[2] != "1" else None


async def _headings(
    s: AsyncSession, source: uuid.UUID, locators: set[str]
) -> dict[str, PassageHeader]:
    """The table cells at `locators`, by locator: one query, and none when there are none. A
    cell's hidden text is a unit of its own with the same locator, so a hidden unit is never a
    heading."""
    if not locators:
        return {}
    rows = await s.execute(
        select(SourceUnitRow.locator, SourceUnitRow.text, SourceUnitRow.meta).where(
            SourceUnitRow.source_id == source,
            SourceUnitRow.kind == BlockKind.TABLE_CELL.value,
            SourceUnitRow.locator.in_(sorted(locators)),
        )
    )
    return {
        locator: PassageHeader(text=body, suspect=bool(meta.get("suspect")))
        for locator, body, meta in rows
        if not meta.get("hidden")
    }


async def passage_context(
    s: AsyncSession, run_id: uuid.UUID, source_id: str, unit_id: str, *, before: int, after: int
) -> PassageContext | None:
    """Up to `before` passages before unit `unit_id` of the run's source `source_id` and `after`
    after it, in document order (CRL-315): with the unit itself, or without it when only one side
    is asked for (the next page of a list that has it). None when the run has no such source or
    the source no such unit. The unit's position is read alone, then a range of the units'
    primary key, so no call reads the whole source's text."""
    sources = await runs.run_source_ids(s, run_id)
    index = int(source_id.removeprefix("src")) - 1
    if index >= len(sources):
        return None
    source = sources[index]
    anchor = await s.scalar(
        select(SourceUnitRow.ordinal).where(
            SourceUnitRow.source_id == source, SourceUnitRow.unit_id == unit_id
        )
    )
    if anchor is None:
        return None
    # a source's units are stored once, numbered without a gap (`runs.add_source`)
    first = anchor - before if before or not after else anchor + 1
    last = anchor + after if after or not before else anchor - 1
    rows = (
        await s.execute(
            select(
                SourceUnitRow.ordinal,
                SourceUnitRow.unit_id,
                SourceUnitRow.text,
                SourceUnitRow.locator,
                SourceUnitRow.kind,
                SourceUnitRow.meta,
            )
            .where(
                SourceUnitRow.source_id == source,
                # one more on each side says whether the source goes on there
                SourceUnitRow.ordinal.between(first - 1, last + 1),
            )
            .order_by(SourceUnitRow.ordinal)
        )
    ).all()
    shown = [r for r in rows if first <= r.ordinal <= last]
    # a hidden unit is not shown, so it asks for no heading
    above = {
        r.unit_id: heading
        for r in shown
        if not r.meta.get("hidden") and (heading := _heading_locator(r.kind, r.locator))
    }
    headings = await _headings(s, source, set(above.values()))
    return PassageContext(
        source_id=source_id,
        items=[
            ContextPassage(
                ref=f"{source_id}/{r.unit_id}",
                # a hidden worksheet's name is in its rows' locators, so a hidden unit has neither
                locator="" if r.meta.get("hidden") else r.locator,
                kind=BlockKind(r.kind),
                text="" if r.meta.get("hidden") else r.text,
                hidden=bool(r.meta.get("hidden")),
                suspect=bool(r.meta.get("suspect")),
                ocr=bool(r.meta.get("ocr")),
                headers=[headings[above[r.unit_id]]] if above.get(r.unit_id) in headings else [],
            )
            for r in shown
        ],
        more_before=any(r.ordinal < first for r in rows),
        more_after=any(r.ordinal > last for r in rows),
    )


# CRL-219: the trace summary's coverage counts, taken from the latest `rendering` stage output
# that records coverage (as `coverage_of` picks it) in the database: the lists' lengths, and the
# `not_read` entries summarised, come back as numbers, so Python neither decodes nor validates
# lists of up to `ingest.max_units_per_source` entries a source. A run whose coverage lists no
# source answers one row of NULLs; a run with no coverage answers none.
_COVERAGE_COUNTS = text(
    """
    SELECT e ->> 'source_id' AS source_id,
           jsonb_array_length(e -> 'cited') AS cited,
           jsonb_array_length(e -> 'read') AS read,
           jsonb_array_length(e -> 'not_read') AS not_read,
           (SELECT count(*) FROM jsonb_array_elements(e -> 'not_read') AS p
             WHERE p ->> 'why' = 'summarised') AS summarised,
           (e ->> 'hidden')::integer AS hidden,
           (e ->> 'suspect_uncited')::integer AS suspect_uncited,
           e ->> 'ordered_by' AS ordered_by
      FROM (SELECT output -> :key AS listed
              FROM stage_result
             WHERE run_id = :run_id AND stage = :stage AND output ? :key
             ORDER BY ordinal DESC
             LIMIT 1) AS latest
      LEFT JOIN LATERAL jsonb_array_elements(latest.listed) WITH ORDINALITY AS c(e, n) ON true
     ORDER BY c.n
    """
).bindparams(bindparam("key", COVERAGE, type_=Text), bindparam("stage", RunState.RENDERING.value))


async def coverage_counts(s: AsyncSession, run_id: uuid.UUID) -> list[CoverageCounts] | None:
    """`schema.coverage.coverage_counts` of the run's stored stages, counted in the database
    (CRL-219); None when the run recorded no coverage (a check, a run that delivered no report,
    every run before CRL-213)."""
    rows = (await s.execute(_COVERAGE_COUNTS, {"run_id": run_id})).all()
    if not rows:
        return None
    return [
        CoverageCounts(
            source_id=r.source_id,
            passages=r.cited + r.read + r.not_read,
            cited=r.cited,
            read=r.read,
            not_read_summarised=r.summarised,
            not_read_withheld=r.not_read - r.summarised,
            hidden=r.hidden,
            suspect_uncited=r.suspect_uncited,
            ordered_by=r.ordered_by,
        )
        for r in rows
        if r.source_id is not None
    ]


async def load_report(s: AsyncSession, run_id: uuid.UUID) -> tuple[RunState, Report | None]:
    """The run's state and delivered report, and nothing else of the run row (CRL-103)."""
    row = (await s.execute(select(Run.state, Run.report).where(Run.id == run_id))).one_or_none()
    if row is None:
        raise runs.NotFoundError(f"run {run_id} not found")
    return RunState(row.state), Report.model_validate(row.report) if row.report else None


async def load_record(
    s: AsyncSession,
    run_id: uuid.UUID,
    *,
    with_io: bool = True,
    with_units: bool = True,
    with_coverage: bool = True,
) -> RunRecord:
    """`with_io=False`: the model calls without their stored request and response
    (`runs.load_llm_calls`), for readers that do not show them (CRL-103). `with_units=False`: the
    sources without their units, for the trace, which counts them (`unit_counts`, CRL-124).
    `with_coverage=False`: the stages without the `rendering` output's coverage lists, for the
    trace, which counts them (`coverage_counts`, CRL-219), and the re-renders, which never read
    them."""
    run = await runs.get_run(s, run_id)
    calls = await runs.load_llm_calls(s, run_id, with_io=with_io)
    return RunRecord(
        corelata_version=run.corelata_version,
        run_id=str(run.id),
        kind=RunKind(run.kind),
        created_at=run.created_at,
        state=RunState(run.state),
        status=ReportStatus(run.status) if run.status else None,
        value_statement=run.value_statement,
        profile=run.profile,
        parent_run_id=str(run.parent_run_id) if run.parent_run_id else None,
        started_by=run.started_by,
        extra_guidance=run.extra_guidance,
        pack_name=run.pack_name,
        pack_hash=run.pack_hash,
        pack_snapshot=run.pack_snapshot,
        config_hash=run.config_hash,
        prompt_versions=run.prompt_versions,
        sources=await load_sources(s, run_id, refs=None if with_units else ()),
        checked_report=await load_checked_report(s, run, with_units=with_units),
        derived_from_run_id=str(run.derived_from_run_id) if run.derived_from_run_id else None,
        digests=[Digest.model_validate(d) for d in run.digests],
        prior_reports=[PriorReport.model_validate(p) for p in run.prior_reports or []],
        gate=GateVerdict.model_validate(run.gate) if run.gate else None,
        stages=await runs.load_stages(s, run_id, with_coverage=with_coverage),
        drafts=await runs.load_drafts(s, run_id),
        findings=await runs.load_findings(s, run_id),
        report=Report.model_validate(run.report) if run.report else None,
        iterations=run.iteration,
        max_iterations=run.max_iterations,
        usage=CallLog(records=calls).usage(),
        llm_calls=calls,
        error=run.error,
        reviewer_findings=[Finding.model_validate(f) for f in run.reviewer_findings or []],
        review_marks=await runs.load_review_marks(s, run_id),
        change_check=_change_check(run, with_io=with_io),
    )


def _change_check(run: Run, *, with_io: bool) -> ChangeCheck | None:
    """The check of new sources the run came from (CRL-317), its model calls without their
    request and response when the run's are read without them."""
    if run.change_check is None:
        return None
    check = ChangeCheck.model_validate(run.change_check)
    if not with_io:
        bare = {"request": None, "response": None, "reasoning": None}
        check.llm_calls = [c.model_copy(update=bare) for c in check.llm_calls]
    return check


async def save_outcome(
    s: AsyncSession,
    run: Run,
    record: RunRecord,
    *,
    source_ids: list[uuid.UUID],
    stages_from: int = 0,
    calls_from: int = 0,
) -> None:
    """Store a finished run. `stages_from` and `calls_from` are how many stage results and
    model calls the observer already persisted while the run executed; the rest is appended.
    Drafts, findings and claims are written here in full. The caller holds the run row lock."""
    run.state = record.state.value
    run.status = record.status.value if record.status else None
    run.error = record.error
    run.gate = record.gate.model_dump(mode="json") if record.gate else None
    run.digests = [d.model_dump(mode="json") for d in record.digests]
    run.prior_reports = [p.model_dump(mode="json") for p in record.prior_reports]
    run.report = record.report.model_dump(mode="json") if record.report else None
    run.iteration = record.iterations
    run.token_usage = record.usage.model_dump()
    # The trace states what the run executed with, not what was current when it was queued.
    run.prompt_versions = record.prompt_versions
    run.corelata_version = record.corelata_version
    run.finished_at = await runs.db_now(s)
    for i, stage in enumerate(record.stages[stages_from:], start=stages_from):
        await runs.add_stage(s, run.id, i, stage)
    await runs.add_drafts(s, run.id, 0, record.drafts)
    await runs.add_findings(s, run.id, 0, record.findings)
    await runs.add_llm_calls(
        s, run.id, calls_from, record.llm_calls[calls_from:], stage=record.state.value
    )
    if record.report is not None:
        await runs.replace_claims(s, run.id, record.report, source_ids)
    # CRL-168: the delivered claims' marks a check of an edited report carried over; any other
    # run has none yet (marks come after delivery)
    await runs.carry_review_marks(s, run.id, record.review_marks)
    await s.flush()
