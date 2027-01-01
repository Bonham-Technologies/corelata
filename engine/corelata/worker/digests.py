"""The worker's store of source summaries (CRL-338): one per execution of a run or a discovery,
over the `source_digest` table."""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator, Collection, Mapping, Sequence

from sqlalchemy.exc import SQLAlchemyError

from corelata.llm.agent import CallLog
from corelata.llm.prompt_cut import cut_servers
from corelata.schema import Source
from corelata.stages.digest_store import DigestStore, StoredSummary, SummaryKey
from corelata.store import source_digests
from corelata.store.db import Database, error_reason

log = logging.getLogger("corelata.worker")


class StoredDigests:
    """`sources`: the database id of each source, by its id in this execution. `again`: the
    analyst asked for the sources to be summarised again, so what is stored is deleted before it
    is asked for, except what an earlier attempt of this very run made. The table being out of
    reach never fails the execution: every method logs it and goes on."""

    def __init__(
        self,
        db: Database,
        sources: Mapping[str, uuid.UUID],
        maker: source_digests.Maker,
        *,
        again: bool = False,
    ) -> None:
        self._db = db
        self._sources = sources
        self._maker = maker
        self._again = again
        # every summary this execution made or was given: a stage's second try reads its own
        # answers here, and `close` knows what it may have to drop
        self._made: dict[SummaryKey, StoredSummary] = {}
        self._given: dict[SummaryKey, StoredSummary] = {}
        self._lock = asyncio.Lock()  # one connection of the pool, however many parts end at once
        self._writes: set[asyncio.Task[None]] = set()

    def _row(self, key: SummaryKey) -> source_digests.RowKey:
        return self._sources[key.source_id], key.key

    async def find(self, keys: Collection[SummaryKey]) -> dict[SummaryKey, StoredSummary]:
        found = {key: self._made[key] for key in keys if key in self._made}
        rest = {self._row(key): key for key in keys if key not in found}
        if not rest:
            return found
        try:
            async with self._db.session() as s, s.begin():
                if self._again:
                    await source_digests.drop(s, rest, but=self._maker)
                rows = await source_digests.find(s, rest)
        except SQLAlchemyError as e:
            self._warn("stored summaries could not be read, so the sources are summarised again", e)
            return found
        given = {rest[row]: summary for row, summary in rows.items()}
        self._given |= given
        return found | given

    async def keep(self, key: SummaryKey, summary: StoredSummary) -> None:
        """Kept at once and through a cancel: a part that was answered is there for the next run
        whatever becomes of this one."""
        self._made[key] = summary
        write = asyncio.create_task(self._write(key, summary))
        self._writes.add(write)
        write.add_done_callback(self._writes.discard)
        await asyncio.shield(write)

    async def _write(self, key: SummaryKey, summary: StoredSummary) -> None:
        try:
            async with self._lock, self._db.session() as s, s.begin():
                await source_digests.keep(s, self._row(key), summary, maker=self._maker)
        except SQLAlchemyError as e:
            self._warn("a summary was not kept for later", e)

    async def close(self, calls: CallLog) -> None:
        """Once the execution is over, however it ended: wait for the writes a cancel left
        running, then drop what a server that cut its prompts answered (CRL-239), now or for an
        earlier run: it summarised only the start of each part. A database lost here is lost to
        the outcome's transaction too, which retries the job."""
        while self._writes:
            await asyncio.wait(set(self._writes))
        cut = cut_servers(calls.sizes, calls.stored_sizes)
        rows = [
            self._row(key)
            for key, summary in (self._given | self._made).items()
            if (summary.model, summary.backend) in cut
        ]
        if not rows:
            return
        try:
            async with self._db.session() as s, s.begin():
                await source_digests.drop(s, rows)
        except SQLAlchemyError as e:
            self._warn("the summaries of a server that cut its prompts are still stored", e)

    def _warn(self, what: str, e: SQLAlchemyError) -> None:
        kind, maker_id = self._maker
        log.warning("%s %s: %s: %s", kind.value, maker_id, what, error_reason(e))


@contextlib.asynccontextmanager
async def stored_digests(
    db: Database,
    sources: Sequence[Source],
    source_ids: Sequence[uuid.UUID],
    calls: CallLog,
    *,
    maker: source_digests.Maker,
    enabled: bool,
    again: bool = False,
) -> AsyncIterator[DigestStore | None]:
    """The store for one execution over `sources`, whose database ids are `source_ids` in the same
    order; None when `pipeline.reuse_digests` is off."""
    if not enabled:
        yield None
        return
    ids = {source.id: source_id for source, source_id in zip(sources, source_ids, strict=True)}
    store = StoredDigests(db, ids, maker, again=again)
    try:
        yield store
    finally:
        await store.close(calls)
