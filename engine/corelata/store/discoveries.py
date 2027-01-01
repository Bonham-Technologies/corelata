"""Discovery rows (spec §7.1): a job that proposes value statements over chosen sources, or
checks them against the project's accepted reports (CRL-317)."""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from corelata.llm.agent import CallLog
from corelata.schema import (
    CandidateStatement,
    ChangeCheck,
    ChangeCheckResult,
    ChangeCheckSource,
    CheckedReport,
    DiscoveryKind,
    DiscoveryResult,
    DiscoveryState,
    DiscoveryView,
    JudgmentChangeFound,
    LLMCallRecord,
)
from corelata.store import runs
from corelata.store.models import Discovery, DiscoveryCandidate, DiscoverySource, Project, SourceRow


async def create(
    s: AsyncSession,
    *,
    project_id: uuid.UUID,
    source_ids: list[uuid.UUID],
    audience_hint: str,
    kind: DiscoveryKind = DiscoveryKind.STATEMENTS,
) -> Discovery:
    known = {r.id for r in await runs.list_sources(s, project_id)}
    for sid in source_ids:
        if sid not in known:
            raise runs.NotFoundError(f"source {sid} not in project {project_id}")
    # created_at on the database's clock, like the start limit it is compared with (CRL-53)
    now = await s.scalar(select(func.now()))
    row = Discovery(
        project_id=project_id,
        kind=kind.value,
        audience_hint=audience_hint,
        llm_calls=[],
        created_at=now,
    )
    s.add(row)
    await s.flush()
    s.add_all(
        DiscoverySource(discovery_id=row.id, ordinal=i, source_id=sid)
        for i, sid in enumerate(source_ids, start=1)
    )
    await s.flush()
    return row


async def get(s: AsyncSession, discovery_id: uuid.UUID, *, lock: bool = False) -> Discovery:
    query = select(Discovery).where(Discovery.id == discovery_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = await s.scalar(query)
    if row is None:
        raise runs.NotFoundError(f"discovery {discovery_id} not found")
    return row


async def access(s: AsyncSession, discovery_id: uuid.UUID) -> runs.ProjectAccess | None:
    """The discovery's project and its groups (CRL-214, one join); None for an unknown one."""
    query = (
        select(Project.id, Project.groups)
        .join(Discovery, Discovery.project_id == Project.id)
        .where(Discovery.id == discovery_id)
    )
    row = (await s.execute(query)).first()
    return None if row is None else runs.ProjectAccess(row.id, row.groups)


# A discovery has two limits, both on the database's clock (CRL-38, R-M17-1, R-M17-26): one no
# worker has claimed is failed `start_deadline_s` after it was created, and one a worker claimed
# is failed `deadline_s` after its claim. One conditional statement each: idempotent, and the row
# lock it takes serialises it with the worker's claim and finish, so whichever commits first
# decides. An ended discovery is never touched.
_FAIL = "UPDATE discovery SET state = 'failed', finished_at = now(), "
_NOT_STARTED = (
    _FAIL + "error = :start_error WHERE state = 'created' "
    "AND created_at <= now() - make_interval(secs => :start_deadline_s)"
)
_NOT_FINISHED = (
    _FAIL + "error = :error WHERE state = 'running' "
    "AND started_at <= now() - make_interval(secs => :deadline_s)"
)
_EXPIRE_ALL = [text(q + " RETURNING id") for q in (_NOT_STARTED, _NOT_FINISHED)]
_EXPIRE_ONE = [text(q + " AND id = :id RETURNING id") for q in (_NOT_STARTED, _NOT_FINISHED)]
_CLOCK = text(
    "SELECT now(), extract(epoch FROM now() - created_at), "
    "extract(epoch FROM now() - coalesce(started_at, now())) FROM discovery WHERE id = :id"
)


async def expire(
    s: AsyncSession,
    *,
    start_deadline_s: float,
    deadline_s: float,
    start_error: str,
    error: str,
    discovery_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """Fail every discovery past the limit that applies to it (only `discovery_id`, when given):
    `start_error` for one never claimed, `error` for one running. Returns the ids it failed."""
    params: dict[str, object] = {
        "start_deadline_s": start_deadline_s,
        "deadline_s": deadline_s,
        "start_error": start_error,
        "error": error,
    }
    statements = _EXPIRE_ALL
    if discovery_id is not None:
        statements, params = _EXPIRE_ONE, {**params, "id": discovery_id}
    return [i for statement in statements for i in await s.scalars(statement, params)]


@dataclass(frozen=True)
class Clock:
    """The database's `now()` (the transaction's start) and the discovery's ages by it;
    `since_started_s` is 0 for a discovery no worker has claimed."""

    now: datetime
    since_created_s: float
    since_started_s: float


async def clock(s: AsyncSession, discovery_id: uuid.UUID) -> Clock:
    now, created, started = (await s.execute(_CLOCK, {"id": discovery_id})).one()
    return Clock(now, float(created), float(started))


async def source_ids(s: AsyncSession, discovery_id: uuid.UUID) -> list[uuid.UUID]:
    return list(
        await s.scalars(
            select(DiscoverySource.source_id)
            .where(DiscoverySource.discovery_id == discovery_id)
            .order_by(DiscoverySource.ordinal)
        )
    )


async def set_candidates(s: AsyncSession, discovery_id: uuid.UUID, result: DiscoveryResult) -> None:
    await s.execute(
        delete(DiscoveryCandidate).where(DiscoveryCandidate.discovery_id == discovery_id)
    )
    s.add_all(
        DiscoveryCandidate(
            discovery_id=discovery_id,
            ordinal=i,
            text=c.text,
            audience=c.audience,
            evidence=list(c.evidence),
            confidence_note=c.confidence_note,
        )
        for i, c in enumerate(result.candidates, start=1)
    )
    await s.flush()


def set_changes(
    row: Discovery, reports: list[CheckedReport], changes: list[JudgmentChangeFound]
) -> None:
    """A check's result (CRL-317), on the row the caller locked."""
    row.reports = [r.model_dump(mode="json") for r in reports]
    row.changes = [c.model_dump(mode="json") for c in changes]


async def _check_sources(s: AsyncSession, discovery_id: uuid.UUID) -> list[ChangeCheckSource]:
    rows = await s.execute(
        select(DiscoverySource.ordinal, SourceRow.id, SourceRow.name)
        .join(SourceRow, SourceRow.id == DiscoverySource.source_id)
        .where(DiscoverySource.discovery_id == discovery_id)
        .order_by(DiscoverySource.ordinal)
    )
    return [ChangeCheckSource(id=f"src{n}", source_id=str(i), name=name) for n, i, name in rows]


def _completed_check(row: Discovery) -> bool:
    return (
        row.kind == DiscoveryKind.CHANGES.value
        and row.state == DiscoveryState.COMPLETED.value
        and row.finished_at is not None
    )


async def change_check(s: AsyncSession, discovery_id: uuid.UUID) -> ChangeCheck | None:
    """A completed check of new sources (CRL-317) as the update run it leads to keeps it, with
    its model calls; None for a discovery that is not one."""
    row = await get(s, discovery_id)
    if not _completed_check(row):
        return None
    assert row.finished_at is not None
    return ChangeCheck(
        check_id=str(row.id),
        checked_at=row.finished_at,
        sources=await _check_sources(s, row.id),
        reports=[CheckedReport.model_validate(r) for r in row.reports or []],
        findings=[JudgmentChangeFound.model_validate(c) for c in row.changes or []],
        llm_calls=[LLMCallRecord.model_validate(c) for c in row.llm_calls],
    )


async def latest_changes(
    s: AsyncSession, project_id: uuid.UUID, run_id: uuid.UUID
) -> ChangeCheckResult | None:
    """The newest completed check that read this run's accepted report (not `cut`), with that
    report and what was found for it alone (CRL-317); None when there is none."""
    row = await s.scalar(
        select(Discovery)
        .options(defer(Discovery.llm_calls))
        .where(
            Discovery.project_id == project_id,
            Discovery.kind == DiscoveryKind.CHANGES.value,
            Discovery.state == DiscoveryState.COMPLETED.value,
            Discovery.reports.contains([{"run_id": str(run_id), "cut": False}]),
        )
        .order_by(Discovery.finished_at.desc(), Discovery.id.desc())
        .limit(1)
    )
    if row is None or row.finished_at is None:
        return None
    mine = str(run_id)
    return ChangeCheckResult(
        check_id=str(row.id),
        checked_at=row.finished_at,
        sources=await _check_sources(s, row.id),
        reports=[CheckedReport.model_validate(r) for r in row.reports or [] if r["run_id"] == mine],
        findings=[
            JudgmentChangeFound.model_validate(c) for c in row.changes or [] if c["run_id"] == mine
        ],
    )


async def view(
    s: AsyncSession, discovery_id: uuid.UUID, *, deadline_s: float, start_deadline_s: float
) -> DiscoveryView:
    row = await get(s, discovery_id)
    # the limit that applies (R-M17-27): the work limit from the claim on, ended or not
    if row.started_at is not None:
        deadline_at = row.started_at + timedelta(seconds=deadline_s)
    else:
        deadline_at = row.created_at + timedelta(seconds=start_deadline_s)
    candidates = await s.scalars(
        select(DiscoveryCandidate)
        .where(DiscoveryCandidate.discovery_id == discovery_id)
        .order_by(DiscoveryCandidate.ordinal)
    )
    calls = [LLMCallRecord.model_validate(c) for c in row.llm_calls]
    return DiscoveryView(
        discovery_id=str(row.id),
        project_id=str(row.project_id),
        kind=DiscoveryKind(row.kind),
        state=DiscoveryState(row.state),
        audience_hint=row.audience_hint,
        source_ids=[str(sid) for sid in await source_ids(s, discovery_id)],
        candidates=[
            CandidateStatement(
                text=c.text,
                audience=c.audience,
                evidence=list(c.evidence),
                confidence_note=c.confidence_note,
            )
            for c in candidates
        ],
        reports=(
            None if row.reports is None else [CheckedReport.model_validate(r) for r in row.reports]
        ),
        changes=(
            None
            if row.changes is None
            else [JudgmentChangeFound.model_validate(c) for c in row.changes]
        ),
        usage=CallLog(records=calls).usage() if calls else None,
        error=row.error,
        created_at=row.created_at,
        deadline_at=deadline_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
    )
