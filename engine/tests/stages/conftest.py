import asyncio
from collections.abc import Callable, Collection, Hashable, Mapping
from typing import Any

import pytest

from corelata.config import CorelataConfig
from corelata.ingest.units import UnitIndex
from corelata.llm.agent import AgentRunner, CallLog
from corelata.llm.payload import parse_input
from corelata.llm.types import ChatRequest, ChatResponse, PermanentBackendError
from corelata.prompts.library import PromptLibrary
from corelata.schema import Source
from corelata.stages.context import StageContext
from corelata.standards.loader import load_pack
from corelata.testing.fake_backend import FakeBackend
from corelata.testing.sources import text_source

PORT = [
    "The port of Varna expanded its container capacity in 2025.",
    "Capacity expansion was financed by a state bank.",
    "Container traffic through Varna rose 40 percent.",
]


@pytest.fixture
def pack():
    return load_pack("icd203-base")


@pytest.fixture
def make_ctx(make_config, make_runner, pack):
    def _make(
        *sources, statement="Varna port capacity expansion matters to shippers", cfg=None, **kw
    ) -> StageContext:
        cfg = cfg or make_config()
        sources = list(sources) or [text_source("src1", *PORT)]
        return StageContext(
            cfg=cfg,
            runner=make_runner(cfg),
            pack=pack,
            sources=sources,
            index=UnitIndex.from_sources(sources),
            value_statement=statement,
            **kw,
        )

    return _make


class Gauged(FakeBackend):
    """CRL-228: a backend that answers `task` requests one call at a time as a model server
    would, and counts the requests it holds at once (`peak`). A call is `(key(payload), n)`,
    `n` counting the earlier requests with that key (a retry or a repair turn of the call, or the
    next sample of a judgment). Each answers `answer(call)` after `delay(call)` seconds, or, for a
    call in `after`, once the tasks asking about the keys it names there have ended, however long
    a busy machine takes over them. A call in `fail` raises a permanent error and one in `hang`
    never answers; `cancelled` counts requests cancelled mid-call, each of which takes `cleanup_s`
    to wind down. Other tasks get the fake backend's answers."""

    def __init__(
        self,
        task: str,
        key: Callable[[dict[str, Any]], Hashable],
        answer: Callable[[tuple[Hashable, int]], str],
        *,
        delay: Callable[[tuple[Hashable, int]], float] = lambda call: 0.0,
        after: Mapping[tuple[Hashable, int], Collection[Hashable]] | None = None,
        fail: Collection[tuple[Hashable, int]] = (),
        hang: Collection[tuple[Hashable, int]] = (),
        cleanup_s: float = 0.0,
    ) -> None:
        super().__init__(name="fake")
        self.task, self.key, self.answer, self.delay = task, key, answer, delay
        self.fail, self.hang, self.cleanup_s = set(fail), set(hang), cleanup_s
        self.after = after or {}
        self.seen: dict[Hashable, int] = {}
        self.asking: dict[Hashable, asyncio.Task[Any]] = {}
        self.in_flight = self.peak = self.cancelled = 0

    async def chat(self, request: ChatRequest) -> ChatResponse:
        payload = parse_input([m.model_dump() for m in request.messages])
        if payload["task"] != self.task:
            return await super().chat(request)
        self.requests.append(request)
        key = self.key(payload)
        call = (key, self.seen.get(key, 0))
        self.seen[key] = call[1] + 1
        self.asking[key] = asyncio.current_task()
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            if call in self.hang:
                await asyncio.Event().wait()
            for earlier in self.after.get(call, ()):
                while earlier not in self.asking:
                    await asyncio.sleep(0)
                await asyncio.wait([self.asking[earlier]])
            await asyncio.sleep(self.delay(call))
            if call in self.fail:
                raise PermanentBackendError(f"down at {call}")
            return ChatResponse(content=self.answer(call), tokens_in=10 + call[1], tokens_out=1)
        except asyncio.CancelledError:
            self.cancelled += 1
            if self.cleanup_s:
                await asyncio.sleep(self.cleanup_s)
            raise
        finally:
            self.in_flight -= 1


def gauged_ctx(cfg: CorelataConfig, backend: Gauged, *sources: Source) -> StageContext:
    """A stage context whose every model is served by `backend`, with no waits between
    retries."""
    found = list(sources) or [text_source("src1", *PORT)]
    runner = AgentRunner(
        cfg, {"fake": backend}, PromptLibrary(), CallLog(), sleep=lambda _: asyncio.sleep(0)
    )
    return StageContext(
        cfg=cfg,
        runner=runner,
        pack=load_pack("icd203-base"),
        sources=found,
        index=UnitIndex.from_sources(found),
        value_statement="Varna port capacity expansion matters to shippers",
    )


def call_trace(ctx: StageContext) -> list[dict[str, Any]]:
    """The call records as the trace keeps them, without the timing a run cannot repeat."""
    return [r.model_dump(exclude={"latency_ms"}) for r in ctx.runner.log.records]
