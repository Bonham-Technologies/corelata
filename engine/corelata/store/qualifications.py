"""Qualification rows (CRL-318): `corelata qualify` adds them, `corelata doctor` reads the newest
of each role."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from corelata.qualification import QualificationRecord
from corelata.store.models import Qualification


async def add(s: AsyncSession, records: list[QualificationRecord]) -> None:
    s.add_all(
        Qualification(
            **r.model_dump(mode="python", exclude={"detail"}),
            detail=r.detail.model_dump(mode="json"),
        )
        for r in records
    )
    await s.flush()


async def latest(s: AsyncSession) -> dict[str, QualificationRecord]:
    """Role -> its newest record; a role never tested is absent."""
    newest = select(func.max(Qualification.id)).group_by(Qualification.role)
    rows = (await s.scalars(select(Qualification).where(Qualification.id.in_(newest)))).all()
    return {row.role: QualificationRecord.model_validate(row, from_attributes=True) for row in rows}
