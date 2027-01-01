import asyncio
import json

import pytest

from corelata.ingest.units import UnitIndex
from corelata.llm.agent import AgentRunner, CallLog, StructuredOutputError
from corelata.llm.openai_compat import OpenAICompatBackend
from corelata.llm.payload import parse_input
from corelata.llm.types import ChatResponse
from corelata.prompts.library import PromptLibrary
from corelata.stages.context import StageContext, StageError
from corelata.stages.digest import (
    check_unit_sizes,
    chunk_units,
    gate_overflow,
    needs_digest,
    run_digests,
    source_tokens,
    writer_overflow,
)
from corelata.standards.loader import load_pack
from corelata.testing.fake_backend import FakeBackend
from corelata.testing.fake_openai import FakeOpenAIServer
from corelata.testing.sources import text_source
from tests.stages.conftest import PORT


def big_source(n=40):
    return text_source(
        "src1", *[f"Paragraph {i} about Varna port traffic and finance." for i in range(n)]
    )


async def test_small_sources_need_no_digest(make_ctx):
    ctx = make_ctx()
    assert not needs_digest(ctx, ctx.sources[0])
    assert await run_digests(ctx) == {}


async def test_oversized_source_is_digested(make_ctx, make_config):
    cfg = make_config(pipeline={"digest_threshold_tokens": 500})
    ctx = make_ctx(big_source(), cfg=cfg)
    assert needs_digest(ctx, ctx.sources[0])
    digests = await run_digests(ctx)
    d = digests["src1"]
    assert d.source_id == "src1" and len(d.sections) == 8
    covered = [r for s in d.sections for r in s.unit_refs]
    assert covered == ctx.sources[0].refs()
    assert ctx.runner.log.records[0].role == "writer"


async def test_digest_validator_rejects_gaps_and_foreign_refs(make_ctx, make_config, fake_backend):
    cfg = make_config(pipeline={"digest_threshold_tokens": 500})
    ctx = make_ctx(big_source(), cfg=cfg)
    bad = json.dumps({"sections": [{"summary": "s", "unit_refs": ["src1/u1", "src9/u1"]}]})
    fake_backend.script("digest", bad, bad)
    with pytest.raises(StructuredOutputError, match="not covered|unknown"):
        await run_digests(ctx)


def test_chunk_units_packs_greedily_in_document_order():
    src = text_source("src1", "a" * 10, "b" * 10, "c" * 10, "d" * 25, "e" * 10)
    # bytes_per_token 1.0 → tokens == characters
    assert chunk_units(src, 25, 1.0) == [[0, 1], [2], [3], [4]]
    assert chunk_units(src, 1000, 1.0) == [[0, 1, 2, 3, 4]]
    assert chunk_units(text_source("src1", "x"), 1, 1.0) == [[0]]


async def test_oversized_source_is_digested_in_several_calls(make_ctx, make_config, fake_backend):
    cfg = make_config(pipeline={"digest_threshold_tokens": 500, "digest_chunk_tokens": 500})
    ctx = make_ctx(big_source(), cfg=cfg)
    digests = await run_digests(ctx)
    digest_calls = [r for r in fake_backend.requests if '"task": "digest"' in r.messages[1].content]
    assert len(digest_calls) == 2
    d = digests["src1"]
    covered = [r for s in d.sections for r in s.unit_refs]
    assert covered == ctx.sources[0].refs()
    assert all(rec.role == "writer" for rec in ctx.runner.log.records)


async def test_unit_larger_than_chunk_budget_fails_fast(make_ctx, make_config, fake_backend):
    cfg = make_config(pipeline={"digest_threshold_tokens": 500, "digest_chunk_tokens": 500})
    huge = text_source("src1", *[f"Paragraph {i} on Varna." for i in range(30)], "Z" * 5000)
    ctx = make_ctx(huge, cfg=cfg)
    with pytest.raises(
        StageError, match=r"ingesting: unit src1/u31 \(para 31\) in source 'src1.txt'"
    ) as e:
        check_unit_sizes(ctx)
    assert "exceeds pipeline.digest_chunk_tokens (500)" in str(e.value)
    with pytest.raises(StageError):
        await run_digests(ctx)
    assert fake_backend.requests == []
    small = make_ctx(text_source("src1", "Z" * 5000), cfg=make_config())  # below the threshold
    check_unit_sizes(small)  # not digested, so not checked here


def test_writer_overflow_takes_the_largest_first_and_may_take_every_source(make_ctx, make_config):
    cfg = make_config(pipeline={"digest_threshold_tokens": 2000, "writer_unit_budget_tokens": 500})
    a = text_source("src1", *["a" * 500] * 2)  # 400 tokens at 2.5 bytes/token
    b = text_source("src2", *["b" * 500] * 3)  # 600
    c = text_source("src3", *["c" * 500] * 2)  # 400, ties src1: document order breaks the tie
    ctx = make_ctx(a, b, c, cfg=cfg)
    assert source_tokens(b, ctx.bytes_per_token("writer")) == 600
    assert writer_overflow(ctx) == ["src2", "src1"]
    alone = make_ctx(b, cfg=cfg)  # one source over the budget but under the threshold
    assert writer_overflow(alone) == ["src2"]
    assert writer_overflow(make_ctx()) == []  # the default budget holds the port note


async def test_forced_sources_are_digested_and_size_checked(make_ctx, make_config, fake_backend):
    cfg = make_config(pipeline={"digest_threshold_tokens": 6000, "digest_chunk_tokens": 500})
    ctx = make_ctx(text_source("src1", *PORT), text_source("src2", "Z" * 5000), cfg=cfg)
    check_unit_sizes(ctx)  # src2 is under the threshold, so not checked unless forced
    with pytest.raises(StageError, match=r"unit src2/u1 .* exceeds pipeline.digest_chunk_tokens"):
        await run_digests(ctx, force=["src2"])
    assert fake_backend.requests == []
    digests = await run_digests(ctx, force=["src1"])
    assert list(digests) == ["src1"]
    assert [r for s in digests["src1"].sections for r in s.unit_refs] == ctx.sources[0].refs()


def test_writer_overflow_skips_undigestible_sources(make_ctx, make_config):
    cfg = make_config(
        pipeline={
            "digest_threshold_tokens": 2000,
            "digest_chunk_tokens": 500,
            "writer_unit_budget_tokens": 500,
        }
    )
    a = text_source("src1", *["a" * 500] * 2)  # 400 tokens, two units of 200
    b = text_source("src2", "b" * 1500)  # 600 tokens in ONE unit: no chunk can hold it
    c = text_source("src3", *["c" * 500] * 2)  # 400
    ctx = make_ctx(a, b, c, cfg=cfg)
    forced = writer_overflow(ctx)
    assert "src2" not in forced  # the largest, but undigestible: the writer's cut covers it
    assert forced == ["src1", "src3"]  # ties: document order
    check_unit_sizes(ctx, forced)  # and what is forced can be digested


async def test_gate_overflow_leaves_nothing_unread_or_names_the_unit(make_ctx, make_config):
    """CRL-317: a check of new sources digests until the rest fit the gate's budget; what no
    digest request can hold is refused, not cut."""
    pipeline = {"digest_threshold_tokens": 2000, "digest_chunk_tokens": 500}
    cfg = make_config(pipeline=pipeline | {"gate_unit_budget_tokens": 700})
    small = text_source("src1", *["a" * 500] * 2)
    one_unit = text_source("src2", "b" * 1500)
    assert gate_overflow(make_ctx(small, cfg=cfg)) == []
    assert gate_overflow(make_ctx(small, one_unit, cfg=cfg)) == ["src1"]
    cfg = make_config(pipeline=pipeline | {"gate_unit_budget_tokens": 500})
    ctx = make_ctx(small, one_unit, cfg=cfg)
    assert gate_overflow(ctx) == ["src1", "src2"]
    with pytest.raises(StageError, match=r"unit src2/u1 .* split the source"):
        await run_digests(ctx, force=gate_overflow(ctx))


# CRL-170: digest chunks are requested concurrently, within the writer backend's max_concurrency


class _Timed(FakeBackend):
    """A backend that answers each digest request after a delay set by its part, and counts the
    requests it holds at once. `bad` names the (source, part) chunks whose first reply never
    parses; `hang` the parts that never answer; `cancelled` counts requests cancelled mid-call,
    each of which takes `cleanup_s` to wind down."""

    def __init__(self, delay=lambda part: 0.0, bad=(), always_bad=(), hang=(), cleanup_s=0.0):
        super().__init__(name="fake")
        self.delay, self.bad, self.always_bad, self.hang = delay, set(bad), set(always_bad), hang
        self.cleanup_s = cleanup_s
        self.in_flight = self.peak = self.cancelled = 0

    async def chat(self, request):
        payload = parse_input([m.model_dump() for m in request.messages])
        if payload["task"] != "digest":
            return await super().chat(request)
        key = (payload["source"]["id"], payload["part"]["index"])
        first_turn = not any(m.role == "assistant" for m in request.messages)
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            if key[1] in self.hang:
                await asyncio.Event().wait()
            await asyncio.sleep(self.delay(key[1]))
            if key in self.always_bad or (key in self.bad and first_turn):
                self.requests.append(request)
                return ChatResponse(content="{}", tokens_in=3, tokens_out=1)
            return await super().chat(request)
        except asyncio.CancelledError:
            self.cancelled += 1
            if self.cleanup_s:
                await asyncio.sleep(self.cleanup_s)
            raise
        finally:
            self.in_flight -= 1


def _concurrent_ctx(make_config, backend, *, max_concurrency, sources=None):
    cfg = make_config(
        backends={
            "fake": {"base_url": "http://127.0.0.1:9/v1", "max_concurrency": max_concurrency}
        },
        pipeline={"digest_threshold_tokens": 500, "digest_chunk_tokens": 500},
    )
    # five chunks of src1 and four of src2
    sources = sources or [big_source(120), text_source("src2", *PORT * 30)]
    runner = AgentRunner(
        cfg, {"fake": backend}, PromptLibrary(), CallLog(), sleep=lambda _: asyncio.sleep(0)
    )
    return StageContext(
        cfg=cfg,
        runner=runner,
        pack=load_pack("icd203-base"),
        sources=sources,
        index=UnitIndex.from_sources(sources),
        value_statement="Varna port capacity expansion matters to shippers",
    )


def _trace(ctx):
    """The call records as the trace keeps them, without the timing a run cannot repeat."""
    return [r.model_dump(exclude={"latency_ms"}) for r in ctx.runner.log.records]


async def test_digest_chunks_are_requested_concurrently_within_max_concurrency(make_config):
    """A real OpenAI-compatible server counts the requests it holds at once."""
    with FakeOpenAIServer(models=("model-a",), delay_s=0.05) as server:
        backend = OpenAICompatBackend("fake", server.base_url, max_concurrency=3)
        try:
            ctx = _concurrent_ctx(make_config, backend, max_concurrency=3)
            digests = await run_digests(ctx)
        finally:
            await backend.aclose()
        assert len(server.requests) > 3  # more chunks than slots
        assert 1 < server.max_in_flight <= 3
    assert list(digests) == ["src1", "src2"]


async def test_the_digest_stage_itself_holds_to_max_concurrency(make_config):
    """A backend kind that does not limit itself (a plugin) is still sent at most
    `max_concurrency` digest requests at once."""
    backend = _Timed(delay=lambda part: 0.01)
    ctx = _concurrent_ctx(make_config, backend, max_concurrency=2)
    await run_digests(ctx)
    assert len(backend.requests) > 2 and backend.peak == 2


async def test_digests_match_the_sequential_run_whatever_order_replies_arrive(make_config):
    """Later parts answer first, and one part needs a repair turn: the digests, the trace (its
    entries and their order), the usage and the validator's errors are those of one request at a
    time in document order."""
    seen = []
    for slots, delay in ((1, lambda part: 0.0), (4, lambda part: 0.05 / part)):
        backend = _Timed(delay=delay, bad={("src1", 2), ("src2", 1)})
        ctx = _concurrent_ctx(make_config, backend, max_concurrency=slots)
        digests = await run_digests(ctx)
        seen.append((digests, _trace(ctx), ctx.runner.log.usage(), backend.peak))
    (sequential, trace, usage, one), (concurrent, ctrace, cusage, peak) = seen
    assert one == 1 and peak > 1
    assert concurrent == sequential and list(concurrent) == ["src1", "src2"]
    for d, source in zip(concurrent.values(), ctx.sources, strict=True):
        assert [r for s in d.sections for r in s.unit_refs] == source.refs()  # document order
    assert ctrace == trace and cusage == usage
    rejected = [r for r in ctrace if not r["ok"]]
    assert len(rejected) == 2 and all(r["error"].startswith("invalid output") for r in rejected)


async def test_a_failed_chunk_fails_the_stage_and_cancels_the_others(make_config):
    backend = _Timed(always_bad={("src1", 2)}, hang={3, 4})
    ctx = _concurrent_ctx(make_config, backend, max_concurrency=4)
    with pytest.raises(StructuredOutputError, match="writer: invalid output after repair") as e:
        await asyncio.wait_for(run_digests(ctx), timeout=5)
    sequential = _Timed(always_bad={("src1", 2)})
    with pytest.raises(StructuredOutputError) as s:
        await run_digests(_concurrent_ctx(make_config, sequential, max_concurrency=1))
    assert str(e.value) == str(s.value)  # the same validator errors
    assert backend.cancelled >= 1 and backend.in_flight == 0  # nothing left running
    assert asyncio.current_task().cancelling() == 0  # the failure leaves no cancel behind
    failed = [r for r in ctx.runner.log.records if not r.ok]
    assert len(failed) == 2  # the chunk's first reply and its repair are in the trace
    # CRL-239: every answered call's prompt size reaches the run's log, the failed chunk's too
    answered = [r for r in ctx.runner.log.records if r.ok or r.error.startswith("invalid output")]
    assert len(ctx.runner.log.sizes) == len(answered) >= 2


async def test_the_run_log_holds_a_prompt_size_per_digest_call_in_document_order(make_config):
    """CRL-239: each chunk's forked log merges its prompt sizes into the run's, in document
    order whatever order the replies arrive in, a repair turn included."""
    seen = []
    for slots, delay in ((1, lambda part: 0.0), (4, lambda part: 0.05 / part)):
        backend = _Timed(delay=delay, bad={("src1", 2)})
        ctx = _concurrent_ctx(make_config, backend, max_concurrency=slots)
        await run_digests(ctx)
        log = ctx.runner.log
        assert len(log.sizes) == len(log.records) == 10  # nine chunks and one repair
        assert {(s.role, s.model) for s in log.sizes} == {("writer", "model-a")}
        assert [s.tokens_in for s in log.sizes] == [r.tokens_in for r in log.records]
        seen.append(log.sizes)
    assert seen[0] == seen[1]


async def test_a_cancelled_run_cancels_its_outstanding_digest_calls(make_config):
    backend = _Timed(hang={1, 2, 3, 4, 5, 6, 7, 8})
    ctx = _concurrent_ctx(make_config, backend, max_concurrency=3)
    task = asyncio.create_task(run_digests(ctx))
    for _ in range(1000):
        if backend.in_flight == 3 or task.done():
            break
        await asyncio.sleep(0.001)
    assert backend.in_flight == 3  # three requests outstanding at once
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert backend.cancelled == 3 and backend.in_flight == 0
    await asyncio.sleep(0.01)
    assert backend.peak == 3 and backend.in_flight == 0  # no request was started after


async def test_a_cancel_while_a_failed_chunk_ends_the_stage_stays_a_cancel(make_config):
    """A cancel that arrives while the stage is cancelling the siblings of a failed chunk still
    cancels the run: it is not turned into the chunk's error, which the stage would retry."""
    backend = _Timed(always_bad={("src1", 1)}, hang={2, 3, 4, 5}, cleanup_s=0.05)
    ctx = _concurrent_ctx(make_config, backend, max_concurrency=4)
    task = asyncio.create_task(run_digests(ctx))
    for _ in range(1000):
        if backend.cancelled or task.done():
            break
        await asyncio.sleep(0.001)
    assert backend.cancelled and not task.done()  # the siblings are winding down
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert backend.in_flight == 0
