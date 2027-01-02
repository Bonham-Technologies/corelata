"""Summaries kept from one execution to the next (CRL-338, spec §5.4). A source never changes
after upload and a digest request holds nothing of the run that sends it, so an answer stands for
every later request that is the same. `run_digests` asks the host's store before it sends and
hands it each answer as it arrives; the worker's store is the database (`corelata.worker.digests`).
Without one (`corelata run` outside a project, the bench, `pipeline.reuse_digests: false`) every
request is sent."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from corelata.llm.agent import PromptSize
from corelata.schema import DigestMaker


@dataclass(frozen=True)
class SummaryKey:
    """One digest request: the source, by its id in this run, and the hash of everything that
    shapes the answer (`stages.digest.summary_key`)."""

    source_id: str
    key: str


@dataclass(frozen=True)
class MadeBy:
    """Which run, suggestion or check of new sources a stored summary was made for, and when."""

    kind: DigestMaker
    id: str
    at: datetime


@dataclass(frozen=True)
class StoredSummary:
    """One request's validated answer. `sections` are `DigestSection`s whose `unit_refs` are unit
    ids, without the source's label: a source is `src1` in one run and `src2` in the next. `label`
    is the one it was made under, since a summary's text may name it. `sizes` are those of the
    calls that made it (CRL-239)."""

    label: str
    sections: list[dict[str, Any]]
    sizes: list[PromptSize]
    backend: str
    model: str
    made_by: MadeBy | None = None  # None: made by this very execution


class DigestStore(Protocol):
    """Never raises for a store that is unreachable: what cannot be read is sent again, and what
    cannot be kept is only not reused."""

    async def find(self, keys: Collection[SummaryKey]) -> dict[SummaryKey, StoredSummary]: ...

    async def keep(self, key: SummaryKey, summary: StoredSummary) -> None: ...
