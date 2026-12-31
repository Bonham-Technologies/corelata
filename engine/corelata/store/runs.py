"""Data access for projects, sources, runs and everything a run produces (spec §8.3). Functions
take an AsyncSession and never commit: the caller owns the transaction
(`async with db.session() as s, s.begin(): ...`)."""

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Collection, Iterable, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import (
    Row,
    Text,
    and_,
    bindparam,
    case,
    cast,
    delete,
    func,
    null,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from corelata.schema import (
    TERMINAL_STATES,
    BlockKind,
    ChangeCheck,
    CheckedAssumption,
    CheckedIndicator,
    CheckedReport,
    ClaimKind,
    DraftRecord,
    Finding,
    IndicatorMoves,
    LatestRun,
    LLMCallRecord,
    PriorJudgment,
    PriorReport,
    ProjectSummary,
    Report,
    ReviewDecision,
    ReviewMark,
    RunState,
    Source,
    SourceKind,
    SourceNotice,
    SourceStatement,
    SourceUnit,
    StageResult,
    Verdict,
    split_ref,
)
from corelata.schema.coverage import COVERAGE
from corelata.store.db import error_reason
from corelata.store.models import (
    AuditFindingRow,
    ClaimEvidenceRow,
    ClaimRow,
    DraftRow,
    ExportRow,
    LLMCall,
    Project,
    ReviewEvent,
    ReviewMarkRow,
    Run,
    RunSource,
    SourceRow,
    SourceUnitRow,
    StageResultRow,
)

log = logging.getLogger("corelata.store")

_BATCH = 1000

# The channel every change to a run's progress is announced on; the payload is the run id. The
# API's progress listener LISTENs on it (CRL-22, R-M14-3).
RUN_CHANNEL = "corelata_run"
_NOTIFY = text("SELECT pg_notify(:channel, :payload)")


class NotFoundError(LookupError):
    """A requested row does not exist; the message is safe to show to a user."""


async def notify_run(s: AsyncSession, run_id: uuid.UUID) -> None:
    """Announce a change to the run in the caller's transaction: Postgres delivers
    `NOTIFY corelata_run, '<run_id>'` to every listener when the transaction commits, never if
    it rolls back, and once however often one transaction calls this. Call it after the
    transaction's writes to the run. The flush comes first, so a failing write still fails here;
    the notification itself runs in a savepoint, and its failure is logged and swallowed: a
    progress stream falls back to its heartbeat, a run never fails for it (R-M14-3)."""
    await s.flush()
    try:
        async with s.begin_nested():
            await s.execute(_NOTIFY, {"channel": RUN_CHANNEL, "payload": str(run_id)})
    except SQLAlchemyError as e:
        if isinstance(e, DBAPIError) and e.connection_invalidated:
            raise  # a lost connection is the caller's DB error, not a notification failure
        log.warning(
            "run %s: progress notification not sent: %s",
            run_id,
            error_reason(e),
            extra={"run_id": str(run_id)},
        )


# ---------------------------------------------------------------- projects


async def get_or_create_project(s: AsyncSession, name: str) -> Project:
    await s.execute(
        pg_insert(Project)
        .values(id=uuid.uuid4(), name=name)
        .on_conflict_do_nothing(index_elements=[Project.name])
    )
    return await find_project(s, name)


async def find_project(s: AsyncSession, name: str, *, for_update: bool = False) -> Project:
    """The project named `name`; with `for_update`, its row locked until the transaction ends."""
    query = select(Project).where(Project.name == name)
    if for_update:
        query = query.with_for_update()
    project = await s.scalar(query)
    if project is None:
        raise NotFoundError(f"project '{name}' not found")
    return project


async def get_project(s: AsyncSession, project_id: uuid.UUID) -> Project:
    project = await s.get(Project, project_id)
    if project is None:
        raise NotFoundError(f"project {project_id} not found")
    return project


async def list_projects(s: AsyncSession) -> list[Project]:
    return list(await s.scalars(select(Project).order_by(Project.created_at, Project.name)))


class ProjectAccess(NamedTuple):
    """The project a project, run or discovery id leads to, and its stored `groups` as stored:
    read through `corelata.groups.stored_groups`, which fails closed (CRL-214)."""

    project_id: uuid.UUID
    groups: Any


async def project_access(s: AsyncSession, project_id: uuid.UUID) -> ProjectAccess | None:
    """None for an unknown project; one statement, the groups column alone."""
    query = select(Project.id, Project.groups).where(Project.id == project_id)
    row = (await s.execute(query)).first()
    return None if row is None else ProjectAccess(row.id, row.groups)


async def run_access(s: AsyncSession, run_id: uuid.UUID) -> ProjectAccess | None:
    """The run's project and its groups (one join); None for an unknown run."""
    query = (
        select(Project.id, Project.groups)
        .join(Run, Run.project_id == Project.id)
        .where(Run.id == run_id)
    )
    row = (await s.execute(query)).first()
    return None if row is None else ProjectAccess(row.id, row.groups)


async def set_project_groups(s: AsyncSession, project_id: uuid.UUID, groups: list[str]) -> None:
    """Restrict the project to `groups` (already cleaned); an empty list opens it (NULL)."""
    await get_project(s, project_id)
    await s.execute(update(Project).where(Project.id == project_id).values(groups=groups or None))


# A return whose revision ended in one of these produced no report, so the run is to review
# again (R-M15-1); the same set as `service.FREED_BY`, which a test pins.
FREED_BY = TERMINAL_STATES - {RunState.COMPLETED}
_TERMINAL = sorted(state.value for state in TERMINAL_STATES)
_FREED = sorted(state.value for state in FREED_BY)


def _review_field(name: str) -> Any:
    """A field of the stored `ReviewState` JSON as text; NULL when the run has none."""
    return func.jsonb_extract_path_text(Run.review_state, name)


# Each project's newest run, by the run list's order (CRL-24), which `ix_run_project_created`
# serves. Written out: SQLAlchemy 2.1 deprecates `.distinct(column)` for DISTINCT ON, and its
# replacement does not exist in 2.0, which the engine's dependency floor still allows.
_LATEST_RUN = (
    "SELECT DISTINCT ON (project_id) project_id, id, state, status, "
    "review_state->>'decision' AS decision, review_state->>'child_state' AS child_state "
    "FROM run {where}"
    "ORDER BY project_id, created_at DESC, id DESC"
)


def _to_review() -> Any:
    """A completed run nobody decided on, or whose return's revision ended without a report. A
    check run (CRL-94) is never to review: it takes no decision (R-CRL94-6)."""
    decision = _review_field("decision")
    freed = and_(decision == "returned", _review_field("child_state").in_(_FREED))
    return and_(
        Run.state == RunState.COMPLETED.value,
        Run.kind == "report",
        or_(decision.is_(None), freed),
    )


async def project_summaries(
    s: AsyncSession, project_id: uuid.UUID | None = None
) -> list[tuple[Project, ProjectSummary]]:
    """Every project (or the one `project_id` names) with its summary, in `list_projects`'s
    order: three statements whatever the number of projects, never one per project (M18 spec
    §7.1, R-M18-3). (1) the projects with their newest source's `created_at`; (2) one aggregate
    over `run` grouped by project, with FILTER clauses; (3) each project's newest run by
    `DISTINCT ON (project_id)`, which `ix_run_project_created` serves."""
    newest_source = (
        select(SourceRow.project_id, func.max(SourceRow.created_at).label("at"))
        .group_by(SourceRow.project_id)
        .subquery()
    )
    projects = (
        select(Project, newest_source.c.at)
        .outerjoin(newest_source, newest_source.c.project_id == Project.id)
        .order_by(Project.created_at, Project.name)
    )
    counts = select(
        Run.project_id,
        func.count().filter(Run.state.not_in(_TERMINAL)).label("writing"),
        func.count().filter(_to_review()).label("to_review"),
        func.count().filter(_accepted()).label("accepted"),
        func.max(Run.created_at).label("created"),
        func.max(Run.finished_at).label("finished"),
    ).group_by(Run.project_id)
    where, params = "", {}
    if project_id is not None:
        projects = projects.where(Project.id == project_id)
        counts = counts.where(Run.project_id == project_id)
        where, params = "WHERE project_id = :project_id ", {"project_id": project_id}
    latest = text(_LATEST_RUN.format(where=where))
    rows = (await s.execute(projects)).all()
    by_project = {r.project_id: r for r in await s.execute(counts)}
    newest = {r.project_id: r for r in await s.execute(latest, params)}
    found: list[tuple[Project, ProjectSummary]] = []
    for project, source_at in rows:
        count = by_project.get(project.id)
        run = newest.get(project.id)
        stamps = [project.created_at, source_at]
        if count is not None:
            stamps += [count.created, count.finished]
        found.append(
            (
                project,
                ProjectSummary(
                    last_activity_at=max(t for t in stamps if t is not None),
                    reports_writing=count.writing if count else 0,
                    reports_to_review=count.to_review if count else 0,
                    reports_accepted=count.accepted if count else 0,
                    latest_run=LatestRun(
                        run_id=str(run.id),
                        state=RunState(run.state),
                        status=run.status,
                        decision=run.decision,
                        child_state=run.child_state,
                    )
                    if run
                    else None,
                ),
            )
        )
    return found


async def delete_project(s: AsyncSession, project_id: uuid.UUID) -> None:
    await s.delete(await get_project(s, project_id))
    await s.flush()


# ---------------------------------------------------------------- sources


async def _insert_many(s: AsyncSession, table: Any, rows: list[dict[str, Any]]) -> None:
    for start in range(0, len(rows), _BATCH):
        await s.execute(pg_insert(table).values(rows[start : start + _BATCH]))


# CRL-182: the key of a stored source's provenance that holds what of its file the upload did not
# read (`SourceNotice`s), written on every upload since, an empty list when nothing was left out.
# It is the upload's record, never the source's: `load_source` and `stored_notices` take it out,
# so a run, its trace and the writer never see it.
NOTICES_KEY = "_upload_notices"


def stored_notices(
    provenance: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[SourceNotice] | None]:
    """A stored source's provenance without its upload notices, and the notices: None for a
    source stored before CRL-182, which has no record of them. `provenance` is not changed."""
    rest = dict(provenance or {})
    found = rest.pop(NOTICES_KEY, None)
    if found is None:
        return rest, None
    return rest, [SourceNotice.model_validate(n) for n in found]


async def add_source(
    s: AsyncSession,
    project_id: uuid.UUID,
    source: Source,
    *,
    storage_key: str,
    source_id: uuid.UUID | None = None,
    notices: list[SourceNotice] | None = None,
    uploaded_by: str | None = None,
) -> SourceRow:
    """Store a parsed source and its units. `source.id` (the in-run name) is not kept: a run
    names its sources src1, src2, … by position (see RunSource). `source.stated` is kept
    (CRL-138), NULL when nothing is stated. `notices`: what of the file was not read, kept under
    `NOTICES_KEY` (CRL-182); None records nothing. `uploaded_by`: the signed-in user (CRL-319),
    who also stated what is stated with the upload."""
    provenance = dict(source.provenance)
    if notices is not None:
        provenance[NOTICES_KEY] = [n.model_dump(mode="json") for n in notices]
    row = SourceRow(
        id=source_id or uuid.uuid4(),
        project_id=project_id,
        kind=source.kind.value,
        name=source.name,
        format=source.format,
        sha256=source.sha256,
        storage_key=storage_key,
        provenance=provenance,
        stated=(stated := stated_json(source.stated)),
        uploaded_by=uploaded_by,
        stated_by=uploaded_by if stated else None,
    )
    s.add(row)
    await s.flush()
    await _insert_many(
        s,
        SourceUnitRow.__table__,
        [
            {
                "source_id": row.id,
                "ordinal": i,
                "unit_id": u.id,
                "text": u.text,
                "locator": u.locator,
                "kind": u.kind.value,
                "meta": u.meta,
            }
            for i, u in enumerate(source.units, start=1)
        ],
    )
    return row


async def find_source(
    s: AsyncSession, project_id: uuid.UUID, sha256: str, kind: SourceKind
) -> list[uuid.UUID]:
    """The ids of the project's earliest source of this kind made from a file with this
    sha256, with the rows that share its stored file (a Coglossa export's guide), in list
    order; empty when the project has none (CRL-126). A project from before CRL-126 may hold
    the file twice: the first one answers."""
    key = await s.scalar(
        select(SourceRow.storage_key)
        .where(
            SourceRow.project_id == project_id,
            SourceRow.sha256 == sha256,
            SourceRow.kind == kind.value,
        )
        .order_by(SourceRow.created_at, SourceRow.id)
        .limit(1)
    )
    if key is None:
        return []
    return list(
        await s.scalars(
            select(SourceRow.id)
            .where(SourceRow.project_id == project_id, SourceRow.storage_key == key)
            .order_by(SourceRow.created_at, SourceRow.id)
        )
    )


async def lock_project(s: AsyncSession, project_id: uuid.UUID) -> None:
    """Hold the project row until the transaction ends, so two uploads of one file cannot both
    find nothing and both insert (CRL-126). FOR NO KEY UPDATE: inserting runs and sources,
    which takes KEY SHARE on the project, is not held up."""
    await s.execute(
        select(Project.id).where(Project.id == project_id).with_for_update(key_share=True)
    )


async def get_source(s: AsyncSession, source_id: uuid.UUID, *, lock: bool = False) -> SourceRow:
    """`lock`: hold the row until the transaction ends (FOR NO KEY UPDATE), so two edits of what
    the analyst states about it cannot both read the old statement and the second drop the
    first's fields (CRL-138); queueing a run over the source, which takes KEY SHARE, is not held
    up."""
    if lock:
        row = await s.scalar(
            select(SourceRow)
            .where(SourceRow.id == source_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    else:
        row = await s.get(SourceRow, source_id)
    if row is None:
        raise NotFoundError(f"source {source_id} not found")
    return row


async def source_unit_counts(
    s: AsyncSession, source_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, int]]:
    """Each source's units and how many of them are hidden (CRL-182), counted in the database
    without reading a unit's text, as `records.unit_counts` counts a run's; (0, 0) for a source
    or id with none. Hidden units are among the units."""
    if not source_ids:
        return {}
    hidden = func.count().filter(SourceUnitRow.meta["hidden"].astext == "true")
    rows = await s.execute(
        select(SourceUnitRow.source_id, func.count(), hidden)
        .where(SourceUnitRow.source_id.in_(sorted(source_ids)))
        .group_by(SourceUnitRow.source_id)
    )
    counts = {source_id: (units, n_hidden) for source_id, units, n_hidden in rows}
    return {i: counts.get(i, (0, 0)) for i in source_ids}


async def list_sources(s: AsyncSession, project_id: uuid.UUID) -> list[SourceRow]:
    return list(
        await s.scalars(
            select(SourceRow)
            .where(SourceRow.project_id == project_id)
            .order_by(SourceRow.created_at, SourceRow.id)
        )
    )


def stated_json(stated: SourceStatement) -> dict[str, str] | None:
    """A statement as its column holds it: NULL when nothing is stated (CRL-138)."""
    return stated.values() or None


async def set_source_statement(
    s: AsyncSession, source_id: uuid.UUID, stated: SourceStatement, *, by: str | None = None
) -> SourceRow:
    """Replace what the analyst states about a source (CRL-138); a run already queued keeps the
    statement it was queued with (`RunSource.stated`). `by`, the signed-in user, is who stated it
    from now on (CRL-319), unknown (None) included; a save that changes nothing leaves the name
    there is, and a source with nothing stated has none."""
    row = await get_source(s, source_id)
    new = stated_json(stated)
    if new != row.stated:
        row.stated, row.stated_by = new, by if new else None
        await s.flush()
    return row


async def load_source(
    s: AsyncSession,
    row: SourceRow,
    *,
    as_id: str,
    unit_ids: Collection[str] | None = None,
    stated: dict[str, Any] | None = None,
    stated_by: str | None = None,
) -> Source:
    """`unit_ids`: only the units with those ids, and none (nor a query) when it is empty
    (CRL-124). `stated`: what the analyst stated about the source as a run snapshot it
    (`RunSource.stated`, CRL-138); nothing stated when None; `stated_by`: who had (CRL-319). The
    units are read as plain rows, their `meta` as JSON text, and parsed and validated off the
    event loop, which a source of tens of thousands of units would otherwise hold for most of a
    second."""
    rows: Sequence[Row[Any]] = ()
    if unit_ids is None or unit_ids:
        query = select(
            SourceUnitRow.unit_id,
            SourceUnitRow.text,
            SourceUnitRow.locator,
            SourceUnitRow.kind,
            cast(SourceUnitRow.meta, Text),
        ).where(SourceUnitRow.source_id == row.id)
        if unit_ids is not None:
            query = query.where(SourceUnitRow.unit_id.in_(sorted(unit_ids)))
        rows = (await s.execute(query.order_by(SourceUnitRow.ordinal))).all()
    head = {
        "id": as_id,
        "kind": SourceKind(row.kind),
        "name": row.name,
        "format": row.format,
        "sha256": row.sha256,
        "provenance": stored_notices(row.provenance)[0],  # the upload's record is not the source's
        "stated": SourceStatement.model_validate(stated or {}),
        "uploaded_by": row.uploaded_by,
        "stated_by": stated_by,
    }
    return await asyncio.to_thread(_source, head, rows)


def _source(head: dict[str, Any], rows: Sequence[Row[Any]]) -> Source:
    units = [
        SourceUnit(
            id=unit_id, text=body, locator=locator, kind=BlockKind(kind), meta=json.loads(meta)
        )
        for unit_id, body, locator, kind, meta in rows
    ]
    return Source(**head, units=units)


# ---------------------------------------------------------------- runs


async def db_now(s: AsyncSession) -> datetime:
    """The database's `now()`, the start of `s`'s transaction. Every time written on a run or a
    discovery is the database's (CRL-53, CRL-87), so hosts whose clocks disagree agree on ages."""
    now = await s.scalar(select(func.now()))
    assert now is not None
    return now


async def create_run(
    s: AsyncSession,
    *,
    project_id: uuid.UUID,
    value_statement: str,
    profile: str | None,
    max_iterations: int,
    extra_guidance: str,
    config_hash: str,
    config_snapshot: dict[str, Any],
    pack_name: str,
    pack_hash: str,
    pack_snapshot: dict[str, Any],
    prompt_versions: dict[str, int],
    corelata_version: str,
    docx_reference_key: str | None,
    parent_run_id: uuid.UUID | None,
    source_ids: list[uuid.UUID],
    run_id: uuid.UUID | None = None,
    created_at: datetime | None = None,
    kind: str = "report",
    report_source_id: uuid.UUID | None = None,
    reviewer_findings: list[Finding] | None = None,
    derived_from_run_id: uuid.UUID | None = None,
    change_check: ChangeCheck | None = None,
    started_by: str | None = None,
) -> Run:
    """A run row plus its ordered sources; every source, and a check run's report (CRL-94),
    must belong to the project. Each source's statement is copied as it stands now (CRL-138),
    so a later edit does not change the run. A check of an edited report copies those the
    delivered run was queued with (CRL-278): the report it checks was rendered from them. Who
    stated each is copied with it (CRL-319)."""
    rows = {r.id: r for r in await list_sources(s, project_id)}
    for sid in [*source_ids, *([report_source_id] if report_source_id else [])]:
        if sid not in rows:
            raise NotFoundError(f"source {sid} not in project {project_id}")
    run = Run(
        id=run_id or uuid.uuid4(),
        project_id=project_id,
        kind=kind,
        report_source_id=report_source_id,
        derived_from_run_id=derived_from_run_id,
        parent_run_id=parent_run_id,
        value_statement=value_statement,
        extra_guidance=extra_guidance,
        profile=profile,
        max_iterations=max_iterations,
        config_hash=config_hash,
        config_snapshot=config_snapshot,
        pack_name=pack_name,
        pack_hash=pack_hash,
        pack_snapshot=pack_snapshot,
        prompt_versions=prompt_versions,
        corelata_version=corelata_version,
        docx_reference_key=docx_reference_key,
        digests=[],
        reviewer_findings=(
            [f.model_dump(mode="json") for f in reviewer_findings] if reviewer_findings else None
        ),
        change_check=change_check.model_dump(mode="json") if change_check else None,
        started_by=started_by,
    )
    if created_at is not None:
        run.created_at = created_at
    # any other check run audits a report as its author wrote it: nothing is stated over it
    stated: dict[uuid.UUID, QueuedStatement] = {}
    if kind == "report":
        stated = {sid: QueuedStatement(rows[sid].stated, rows[sid].stated_by) for sid in source_ids}
    elif derived_from_run_id is not None:
        stated = dict(await run_sources(s, derived_from_run_id))
    nothing = QueuedStatement(None, None)
    s.add(run)
    await s.flush()
    s.add_all(
        RunSource(
            run_id=run.id,
            ordinal=i,
            source_id=sid,
            **stated.get(sid, nothing)._asdict(),
        )
        for i, sid in enumerate(source_ids, start=1)
    )
    await s.flush()
    return run


async def get_run(s: AsyncSession, run_id: uuid.UUID, *, lock: bool = False) -> Run:
    query = select(Run).where(Run.id == run_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    run = await s.scalar(query)
    if run is None:
        raise NotFoundError(f"run {run_id} not found")
    return run


HEAVY_RUN_COLUMNS = (
    Run.report,
    Run.pack_snapshot,
    Run.config_snapshot,
    Run.digests,
    Run.gate,
    Run.prior_reports,
    Run.reviewer_findings,
    Run.change_check,
)


async def get_run_brief(s: AsyncSession, run_id: uuid.UUID) -> Run:
    """The run row without its large JSON columns, for progress views (CRL-8, R-M9-3). The
    deferred attributes must not be read: in an async session a lazy load raises."""
    query = select(Run).where(Run.id == run_id).options(*(defer(c) for c in HEAVY_RUN_COLUMNS))
    run = await s.scalar(query)
    if run is None:
        raise NotFoundError(f"run {run_id} not found")
    return run


async def list_runs(
    s: AsyncSession,
    project_id: uuid.UUID,
    *,
    limit: int,
    before: tuple[datetime, uuid.UUID] | None = None,
    started_by: str | None = None,
) -> list[Run]:
    """A project's runs, newest first: `(created_at, id)` descending, so runs created in the same
    microsecond keep one order. `before` is the `(created_at, id)` of the last run of the previous
    page; the page holds the runs after it in that order (keyset paging, CRL-24). `started_by`:
    only the runs that user started (CRL-319). The large JSON columns are deferred, as in
    `get_run_brief`: a summary never reads them (CRL-51)."""
    query = (
        select(Run)
        .where(Run.project_id == project_id)
        .options(*(defer(c) for c in HEAVY_RUN_COLUMNS))
    )
    if started_by is not None:
        query = query.where(Run.started_by == started_by)
    if before is not None:
        query = query.where(tuple_(Run.created_at, Run.id) < tuple_(*before))
    return list(await s.scalars(query.order_by(Run.created_at.desc(), Run.id.desc()).limit(limit)))


def _accepted() -> Any:
    """A run whose delivered report is accepted: completed, its stored review decision an accept
    (`ReviewState`; a live return wins over an accept, R-M9-1)."""
    return and_(
        Run.state == RunState.COMPLETED.value,
        _review_field("decision") == ReviewDecision.ACCEPTED.value,
    )


def _accepted_query(
    *columns: Any, project_id: uuid.UUID, limit: int, exclude: uuid.UUID | None = None
) -> Any:
    """`columns` of the project's newest accepted reports, with each one's `id`, `title` and
    accept time `at`: newest accept first (ties by id), at most `limit`, never `exclude`. The one
    order and filter of everything that reads accepted reports (CRL-97, CRL-317)."""
    at = _review_field("at")
    query = (
        select(
            Run.id,
            func.jsonb_extract_path_text(Run.report, "title").label("title"),
            at.label("at"),
            *columns,
        )
        .where(Run.project_id == project_id, _accepted())
        .order_by(cast(at, TIMESTAMP(timezone=True)).desc(), Run.id.desc())
        .limit(limit)
    )
    return query if exclude is None else query.where(Run.id != exclude)


def _report_part(name: str) -> Any:
    """A part of the delivered report as JSON; NULL when the report has none."""
    return func.jsonb_extract_path(Run.report, name, type_=JSONB).label(name)


def _judgments(found: list[dict[str, Any]] | None) -> list[PriorJudgment]:
    return [PriorJudgment(text=kj["text"], confidence=kj["confidence"]) for kj in found or []]


async def accepted_reports(
    s: AsyncSession, project_id: uuid.UUID, *, limit: int, exclude: uuid.UUID | None = None
) -> list[PriorReport]:
    """The project's newest accepted reports (CRL-97, `_accepted_query`), never `exclude` (the
    run that reads them). Only each report's title, key judgments and handling marking (CRL-169)
    are read, not the report."""
    query = _accepted_query(
        _report_part("key_judgments"),
        func.jsonb_extract_path_text(Run.report, "handling_marking").label("marking"),
        project_id=project_id,
        limit=limit,
        exclude=exclude,
    )
    return [
        PriorReport(
            run_id=str(row.id),
            title=row.title or "",
            accepted_at=row.at,
            key_judgments=_judgments(row.key_judgments),
            handling_marking=row.marking,
        )
        for row in await s.execute(query)
    ]


async def checked_reports(
    s: AsyncSession, project_id: uuid.UUID, *, limit: int
) -> list[CheckedReport]:
    """The same reports in the same order as a check of new sources reads them (CRL-317): their
    key judgments, stated assumptions and indicators."""
    parts = ("key_judgments", "claims", "assumptions", "indicators", "gaps_and_indicators")
    query = _accepted_query(*map(_report_part, parts), project_id=project_id, limit=limit)
    return [
        CheckedReport(
            run_id=str(row.id),
            title=row.title or "",
            accepted_at=row.at,
            key_judgments=_judgments(row.key_judgments),
            assumptions=_checked_assumptions(row.claims, row.assumptions),
            indicators=_checked_indicators(
                row.indicators, row.gaps_and_indicators, len(row.key_judgments or [])
            ),
        )
        for row in await s.execute(query)
    ]


def _checked_assumptions(
    claims: list[dict[str, Any]] | None, entries: list[dict[str, Any]] | None
) -> list[CheckedAssumption]:
    """The report's assumption claims, each with what its `assumptions` entry (CRL-147, only
    with that section in the template) says changes if it is wrong."""
    if_wrong = {e["claim_id"]: e["if_wrong"] for e in entries or []}
    return [
        CheckedAssumption(text=c["text"], if_wrong=if_wrong.get(c["id"]) or None)
        for c in claims or []
        if c["kind"] == ClaimKind.ASSUMPTION.value
    ]


def _checked_indicators(
    entries: list[dict[str, Any]] | None, lines: list[str] | None, judgments: int
) -> list[CheckedIndicator]:
    """The report's `indicators` (CRL-147, only with that section in the template), each with
    the key judgment it would move, else its gaps and indicators lines, which name none. An old
    record's number that is no key judgment is left out."""
    if not entries:
        return [CheckedIndicator(text=line) for line in lines or [] if line.strip()]
    return [
        CheckedIndicator(
            text=e["text"],
            judgment=e["ref"]
            if e["moves"] == IndicatorMoves.JUDGMENT.value and 1 <= e["ref"] <= judgments
            else None,
        )
        for e in entries
    ]


async def report_marking(s: AsyncSession, run_id: uuid.UUID) -> str | None:
    """The handling marking of a run's delivered report (CRL-169), read alone; None when the run
    has no report or its report records none."""
    return await s.scalar(
        select(func.jsonb_extract_path_text(Run.report, "handling_marking")).where(Run.id == run_id)
    )


class QueuedStatement(NamedTuple):
    """What was stated about a run's source when the run was queued (CRL-138), and by whom
    (CRL-319); the names are `RunSource`'s columns."""

    stated: dict[str, Any] | None
    stated_by: str | None


async def run_sources(
    s: AsyncSession, run_id: uuid.UUID
) -> list[tuple[uuid.UUID, QueuedStatement]]:
    """The run's sources in order, each with the statement it was queued with."""
    rows = await s.execute(
        select(RunSource.source_id, RunSource.stated, RunSource.stated_by)
        .where(RunSource.run_id == run_id)
        .order_by(RunSource.ordinal)
    )
    return [(sid, QueuedStatement(stated, by)) for sid, stated, by in rows]


async def run_source_ids(s: AsyncSession, run_id: uuid.UUID) -> list[uuid.UUID]:
    return list(
        await s.scalars(
            select(RunSource.source_id)
            .where(RunSource.run_id == run_id)
            .order_by(RunSource.ordinal)
        )
    )


async def require_run(s: AsyncSession, run_id: uuid.UUID) -> None:
    """NotFoundError unless the run exists; reads its id alone."""
    if await s.scalar(select(Run.id).where(Run.id == run_id)) is None:
        raise NotFoundError(f"run {run_id} not found")


async def cancel_flag(s: AsyncSession, run_id: uuid.UUID) -> bool:
    flag = await s.scalar(select(Run.cancel_requested).where(Run.id == run_id))
    if flag is None:
        raise NotFoundError(f"run {run_id} not found")
    return bool(flag)


# The run's job that a worker took ('doing') and whose worker is gone: its row deleted
# (worker_id NULL) or its heartbeat older than `stalled_after_s`. That is procrastinate's own
# stalled-job test, the one the requeue uses (R-M17-2). A run has at most one 'doing' job: every
# job carries the lock run:<id>, and procrastinate never starts a job whose lock a 'doing' job
# holds. FOR UPDATE OF j: the requeue cannot move the job while this transaction closes it.
_ABANDONED = (
    "SELECT j.id FROM procrastinate_jobs j "
    "LEFT JOIN procrastinate_workers w ON w.id = j.worker_id "
    "WHERE j.args->>'run_id' = :run_id AND j.status = 'doing' "
    "AND (w.id IS NULL OR w.last_heartbeat < now() - make_interval(secs => :stalled_after_s))"
)
_ABANDONED_JOB = text(_ABANDONED + " FOR UPDATE OF j")
_HAS_ABANDONED_JOB = text(f"SELECT EXISTS ({_ABANDONED})")
_ABORT_JOB = text(
    "SELECT procrastinate_finish_job_v1(:job_id, CAST('aborted' AS procrastinate_job_status), "
    "false)"
)


async def close_abandoned_job(
    s: AsyncSession, run_id: uuid.UUID, *, stalled_after_s: float
) -> bool:
    """Close the run's job as `aborted` if the worker that took it is gone; True if it was.
    Call it with the run's row lock held."""
    job_id = await s.scalar(
        _ABANDONED_JOB, {"run_id": str(run_id), "stalled_after_s": stalled_after_s}
    )
    if job_id is None:
        return False
    await s.execute(_ABORT_JOB, {"job_id": job_id})
    return True


async def has_abandoned_job(s: AsyncSession, run_id: uuid.UUID, *, stalled_after_s: float) -> bool:
    """Whether the run's job was taken by a worker that is gone: what `close_abandoned_job` would
    close now (CRL-49). It locks nothing."""
    return bool(
        await s.scalar(
            _HAS_ABANDONED_JOB, {"run_id": str(run_id), "stalled_after_s": stalled_after_s}
        )
    )


# ---------------------------------------------------------------- what a run produces


async def add_stage(s: AsyncSession, run_id: uuid.UUID, ordinal: int, result: StageResult) -> None:
    s.add(
        StageResultRow(
            run_id=run_id,
            ordinal=ordinal,
            stage=result.stage,
            iteration=result.iteration,
            ok=result.ok,
            output=result.model_dump(mode="json")["output"],  # JSONB: JSON-native values only
            error=result.error,
            started_at=result.started_at,
            finished_at=result.finished_at,
        )
    )
    await s.flush()


async def load_stages(
    s: AsyncSession, run_id: uuid.UUID, *, with_coverage: bool = True
) -> list[StageResult]:
    """`with_coverage=False`: each output without its `coverage` key (CRL-219), which the
    database drops: a report run's `rendering` output lists every passage of every source there
    (CRL-213), up to `ingest.max_units_per_source` entries a source, which the progress page and
    the trace never show (the trace summary's counts come from `records.coverage_counts`)."""
    output = StageResultRow.output
    if not with_coverage:  # a failed stage's output is JSON `null`, which `-` refuses
        output = case(
            (
                func.jsonb_typeof(output) == "object",
                output.op("-")(bindparam("drop", COVERAGE, type_=Text)),
            ),
            else_=output,
        )
    rows = await s.execute(
        select(
            StageResultRow.stage,
            StageResultRow.iteration,
            StageResultRow.ok,
            output.label("output"),
            StageResultRow.error,
            StageResultRow.started_at,
            StageResultRow.finished_at,
        )
        .where(StageResultRow.run_id == run_id)
        .order_by(StageResultRow.ordinal)
    )
    return [StageResult(**r._mapping) for r in rows]


async def last_stage_output(
    s: AsyncSession, run_id: uuid.UUID, stage: str
) -> dict[str, Any] | None:
    """The output of the run's last completed stage named `stage`, alone; None when it has none
    (CRL-277: a check of an edited report reads the delivered run's `overlap`)."""
    return (
        await s.execute(
            select(StageResultRow.output)
            .where(
                StageResultRow.run_id == run_id,
                StageResultRow.stage == stage,
                StageResultRow.ok.is_(True),
            )
            .order_by(StageResultRow.ordinal.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def add_drafts(
    s: AsyncSession, run_id: uuid.UUID, start: int, drafts: Iterable[DraftRecord]
) -> None:
    s.add_all(
        DraftRow(
            run_id=run_id,
            ordinal=start + i,
            role=d.role,
            iteration=d.iteration,
            report=d.report.model_dump(mode="json"),
        )
        for i, d in enumerate(drafts)
    )
    await s.flush()


async def load_drafts(s: AsyncSession, run_id: uuid.UUID) -> list[DraftRecord]:
    rows = await s.scalars(
        select(DraftRow).where(DraftRow.run_id == run_id).order_by(DraftRow.ordinal)
    )
    return [DraftRecord(role=r.role, iteration=r.iteration, report=r.report) for r in rows]


async def add_findings(
    s: AsyncSession, run_id: uuid.UUID, start: int, findings: Iterable[Finding]
) -> None:
    s.add_all(
        AuditFindingRow(
            run_id=run_id,
            ordinal=start + i,
            iteration=f.iteration,
            rule_id=f.rule_id,
            verdict=f.verdict.value,
            severity=f.severity,
            route_to=f.route_to,
            evidence=f.evidence,
            cited_units=list(f.cited_units),
            claim_ids=list(f.claim_ids),
            recommendation=f.recommendation,
        )
        for i, f in enumerate(findings)
    )
    await s.flush()


async def load_findings(s: AsyncSession, run_id: uuid.UUID) -> list[Finding]:
    rows = await s.scalars(
        select(AuditFindingRow)
        .where(AuditFindingRow.run_id == run_id)
        .order_by(AuditFindingRow.ordinal)
    )
    return [
        Finding(
            rule_id=r.rule_id,
            verdict=Verdict(r.verdict),
            evidence=r.evidence,
            cited_units=list(r.cited_units),
            claim_ids=list(r.claim_ids),
            recommendation=r.recommendation,
            severity=r.severity,
            route_to=r.route_to,
            iteration=r.iteration,
        )
        for r in rows
    ]


async def add_llm_calls(
    s: AsyncSession,
    run_id: uuid.UUID,
    start: int,
    records: Iterable[LLMCallRecord],
    *,
    stage: str,
) -> None:
    s.add_all(
        LLMCall(run_id=run_id, ordinal=start + i, stage=stage, **_call_row(r))
        for i, r in enumerate(records)
    )
    await s.flush()


# CRL-140: a call's reasoning is kept in its request column, under these keys beside `messages`,
# so it needs no column of its own and, like the request, is left unread by the trace view.
_REASONING_KEYS = ("reasoning", "reasoning_chars")


def _call_row(record: LLMCallRecord) -> dict[str, Any]:
    row = record.model_dump(mode="json", exclude=set(_REASONING_KEYS))
    if record.reasoning is not None:
        row["request"] = {
            **(row["request"] or {}),
            "reasoning": record.reasoning,
            "reasoning_chars": record.reasoning_chars,
        }
    return row


def _io(request: dict[str, Any] | None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """A stored request without the call's reasoning, and the reasoning fields."""
    if request is None or "reasoning" not in request:
        return request, {}
    rest = {k: v for k, v in request.items() if k not in _REASONING_KEYS}
    return rest or None, {k: request.get(k) for k in _REASONING_KEYS}


async def load_llm_calls(
    s: AsyncSession, run_id: uuid.UUID, *, with_io: bool = True
) -> list[LLMCallRecord]:
    """The run's model calls in order. `with_io=False` leaves each call's stored request and
    response unread, and None (CRL-103): with `audit.store_llm_io` they are most of the run's
    bytes, and the trace view shows neither."""
    query = select(LLMCall).where(LLMCall.run_id == run_id).order_by(LLMCall.ordinal)
    if not with_io:
        query = query.options(defer(LLMCall.request), defer(LLMCall.response))
    rows = await s.scalars(query)
    return [_call_record(r, with_io=with_io) for r in rows]


def _call_record(r: LLMCall, *, with_io: bool) -> LLMCallRecord:
    request, reasoning = _io(r.request) if with_io else (None, {})
    return LLMCallRecord(
        role=r.role,
        backend=r.backend,
        model=r.model,
        prompt_id=r.prompt_id,
        prompt_version=r.prompt_version,
        attempt=r.attempt,
        ok=r.ok,
        latency_ms=r.latency_ms,
        tokens_in=r.tokens_in,
        tokens_out=r.tokens_out,
        error=r.error,
        request=request,
        response=r.response if with_io else None,
        **reasoning,
    )


async def replace_claims(
    s: AsyncSession, run_id: uuid.UUID, report: Report, source_ids: list[uuid.UUID]
) -> None:
    """Index the delivered report's claims and evidence (spec §8.3 `claim`, `claim_evidence`).
    `source_ids` is the run's sources in order, so "src<n>" resolves to source_ids[n-1]; a ref
    that does not resolve keeps its text and no source id."""
    await s.execute(delete(ClaimRow).where(ClaimRow.run_id == run_id))
    for claim in report.claims:
        row = ClaimRow(
            run_id=run_id,
            claim_id=claim.id,
            text=claim.text,
            kind=claim.kind.value,
            likelihood_term=claim.likelihood_term,
        )
        s.add(row)
        await s.flush()
        for i, ref in enumerate(claim.evidence):
            src, unit = split_ref(ref)
            resolved: uuid.UUID | None = None
            if src.startswith("src") and src[3:].isdigit():
                n = int(src[3:])
                if 1 <= n <= len(source_ids):
                    resolved = source_ids[n - 1]
            s.add(
                ClaimEvidenceRow(
                    claim_pk=row.id, ordinal=i, unit_ref=ref, source_id=resolved, unit_id=unit
                )
            )
    await s.flush()


async def add_export(
    s: AsyncSession, run_id: uuid.UUID, name: str, storage_key: str, data: bytes
) -> ExportRow:
    row = ExportRow(
        run_id=run_id,
        name=name,
        storage_key=storage_key,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
    )
    s.add(row)
    await s.flush()
    return row


async def list_exports(s: AsyncSession, run_id: uuid.UUID) -> list[ExportRow]:
    return list(
        await s.scalars(
            select(ExportRow).where(ExportRow.run_id == run_id).order_by(ExportRow.name)
        )
    )


async def add_review_event(
    s: AsyncSession,
    run_id: uuid.UUID,
    action: str,
    note: str,
    actor: str | None,
    child_run_id: uuid.UUID | None,
) -> ReviewEvent:
    """Stamped with the database's clock (CRL-118): events are ordered by `at`, and the order
    decides accept versus return, so two API hosts whose clocks disagree must not reorder them."""
    event = ReviewEvent(
        run_id=run_id,
        action=action,
        note=note,
        actor=actor,
        child_run_id=child_run_id,
        at=await db_now(s),
    )
    s.add(event)
    await s.flush()
    return event


async def load_review_events(s: AsyncSession, run_id: uuid.UUID) -> list[ReviewEvent]:
    """Every review action on the run, oldest first."""
    return list(
        await s.scalars(
            select(ReviewEvent)
            .where(ReviewEvent.run_id == run_id)
            .order_by(ReviewEvent.at, ReviewEvent.id)
        )
    )


async def add_review_mark(
    s: AsyncSession,
    run_id: uuid.UUID,
    claim_id: str,
    mark: str,
    comment: str,
    actor: str | None,
) -> None:
    """Record one review mark (CRL-139); rows are only ever added."""
    s.add(ReviewMarkRow(run_id=run_id, claim_id=claim_id, mark=mark, comment=comment, actor=actor))
    await s.flush()


async def carry_review_marks(s: AsyncSession, run_id: uuid.UUID, marks: list[ReviewMark]) -> None:
    """Copy marks made on another run's claims onto `run_id`, each with its actor and time, in
    the order given (CRL-168: a check of an edited report keeps the delivered claims' marks)."""
    for m in marks:
        s.add(
            ReviewMarkRow(
                run_id=run_id,
                claim_id=m.claim_id,
                mark=m.mark.value,
                comment=m.comment,
                actor=m.actor,
                at=m.at,
            )
        )
        await s.flush()  # one at a time: their row ids keep the order they were made in


async def load_review_marks(s: AsyncSession, run_id: uuid.UUID) -> list[ReviewMark]:
    """Every review mark on the run in the order it was made (CRL-139): by row id, since marks
    are added one at a time under the run's row lock, not by `at`, which is the clock of the API
    process that took the mark and may lag another's."""
    rows = await s.scalars(
        select(ReviewMarkRow).where(ReviewMarkRow.run_id == run_id).order_by(ReviewMarkRow.id)
    )
    return [
        ReviewMark(claim_id=r.claim_id, mark=r.mark, comment=r.comment, actor=r.actor, at=r.at)
        for r in rows
    ]


async def production_marks(s: AsyncSession, run_id: uuid.UUID) -> int:
    """How many review marks the run has when its pack has `format.production_statement` on,
    else 0 (CRL-139): what decides whether its stored renders are still current. Two small reads;
    the snapshot is not loaded."""
    flag = Run.pack_snapshot["format"]["production_statement"].astext
    on = await s.scalar(select(flag).where(Run.id == run_id))
    if on != "true":
        return 0
    count = select(func.count()).select_from(ReviewMarkRow).where(ReviewMarkRow.run_id == run_id)
    return await s.scalar(count) or 0


async def rerun_states(
    s: AsyncSession, run_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, tuple[RunState, str | None]]:
    """The state and error of each run in `run_ids` (the reruns returns created), by id: what
    decides whether a return is spent (R-M15-1). A run that no longer exists is left out."""
    ids = list(run_ids)
    if not ids:
        return {}
    rows = await s.execute(select(Run.id, Run.state, Run.error).where(Run.id.in_(ids)))
    return {row.id: (RunState(row.state), row.error) for row in rows}


async def parent_ids(s: AsyncSession, run_ids: Iterable[uuid.UUID]) -> list[uuid.UUID]:
    """The distinct parents of the runs in `run_ids`, sorted: the order every transaction that
    locks several parents takes their row locks in (R-M15-2)."""
    found = await s.scalars(
        select(Run.parent_run_id)
        .where(Run.id.in_(list(run_ids)), Run.parent_run_id.is_not(None))
        .distinct()
    )
    return sorted(pid for pid in found if pid is not None)


async def lock_run(s: AsyncSession, run_id: uuid.UUID) -> None:
    """Take the run row's lock for the rest of the transaction without loading the row."""
    await s.execute(select(Run.id).where(Run.id == run_id).with_for_update())


async def set_review_state(
    s: AsyncSession, run_id: uuid.UUID, state: dict[str, Any] | None
) -> None:
    """The run's review decision as `ReviewState` JSON (CRL-17, R-M10-1); None is SQL NULL."""
    await s.execute(
        update(Run).where(Run.id == run_id).values(review_state=state if state else null())
    )


async def clear_trace(s: AsyncSession, run_id: uuid.UUID) -> None:
    """Remove everything an earlier execution of the run produced (a worker that died mid-run);
    the run row itself stays."""
    for table in (StageResultRow, DraftRow, ClaimRow, AuditFindingRow, LLMCall, ExportRow):
        await s.execute(delete(table).where(table.run_id == run_id))
