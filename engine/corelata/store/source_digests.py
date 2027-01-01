"""Rows of `source_digest` (CRL-338): a source's summaries, one per digest request."""

import uuid
from collections.abc import Collection
from dataclasses import asdict

from sqlalchemy import ColumnElement, delete, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from corelata.llm.agent import PromptSize
from corelata.schema import DigestMaker
from corelata.stages.digest_store import MadeBy, StoredSummary
from corelata.store.models import SourceDigest

type RowKey = tuple[uuid.UUID, str]  # source, request
type Maker = tuple[DigestMaker, uuid.UUID]


def _among(keys: Collection[RowKey]) -> ColumnElement[bool]:
    return tuple_(SourceDigest.source_id, SourceDigest.key).in_(list(keys))


def _summary(row: SourceDigest) -> StoredSummary | None:
    """None for a row this version cannot read: its request is sent again and replaces it."""
    try:
        return StoredSummary(
            label=row.label,
            sections=row.sections,
            sizes=[PromptSize(**size) for size in row.sizes],
            backend=row.backend,
            model=row.model,
            made_by=MadeBy(DigestMaker(row.made_by), str(row.made_by_id), row.made_at),
        )
    except (TypeError, ValueError):
        return None


async def find(s: AsyncSession, keys: Collection[RowKey]) -> dict[RowKey, StoredSummary]:
    """The stored summaries among `keys`."""
    rows = await s.scalars(select(SourceDigest).where(_among(keys)))
    found = {(row.source_id, row.key): _summary(row) for row in rows}
    return {key: summary for key, summary in found.items() if summary is not None}


async def keep(s: AsyncSession, at: RowKey, summary: StoredSummary, *, maker: Maker) -> None:
    """Store a summary, in place of the one the same request had."""
    kind, maker_id = maker
    values = {
        "label": summary.label,
        "sections": summary.sections,
        "sizes": [asdict(size) for size in summary.sizes],
        "backend": summary.backend,
        "model": summary.model,
        "made_by": kind.value,
        "made_by_id": maker_id,
        "made_at": func.now(),  # the database's clock, like every time written there
    }
    source_id, key = at
    row = insert(SourceDigest).values(source_id=source_id, key=key, **values)
    await s.execute(
        row.on_conflict_do_update(
            index_elements=[SourceDigest.source_id, SourceDigest.key], set_=values
        )
    )


async def drop(s: AsyncSession, keys: Collection[RowKey], *, but: Maker | None = None) -> None:
    """Delete the stored summaries among `keys`; with `but`, except those it made."""
    gone = delete(SourceDigest).where(_among(keys))
    if but is not None:
        kind, maker_id = but
        gone = gone.where(
            or_(SourceDigest.made_by != kind.value, SourceDigest.made_by_id != maker_id)
        )
    await s.execute(gone)
