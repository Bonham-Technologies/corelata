"""CRL-338: the worker keeps a long source's summaries in the database, so a later report, a
suggestion, a return or a second attempt never pays for the same request twice."""

import asyncio
import logging
import uuid

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError

from corelata import service
from corelata.llm.prompt_cut import PROMPT_CUT
from corelata.llm.types import ContextOverflowError, PermanentBackendError
from corelata.render.production import production_lines
from corelata.schema import DiscoveryState, RunState
from corelata.schema.progress import ReviewAction
from corelata.standards.loader import load_pack
from corelata.store import source_digests
from corelata.store.models import SourceDigest
from corelata.trace import format_summary, summarize
from corelata.worker.execute import run_job
from tests.worker.conftest import STATEMENT, drain, make_services, state, tasks_sent

PIPELINE = {"digest_threshold_tokens": 500, "digest_chunk_tokens": 500}
ONE_MODEL = {role: {"model": "model-a"} for role in ("gate", "writer", "conveyor", "auditor")}


def long_text(topic: str, n: int = 60) -> str:
    """Three parts at 500 tokens each."""
    return "\n\n".join(f"Paragraph {i}: {topic} port capacity and shippers." for i in range(n))


@pytest.fixture
def svc(db, fake_backend, tmp_path):
    return make_services(db, fake_backend, tmp_path, pipeline=PIPELINE, roles=ONE_MODEL)


async def project(svc, *topics: str) -> tuple[uuid.UUID, list[uuid.UUID]]:
    pid = await service.create_project(svc.db, "p")
    return pid, [await add(svc, pid, topic) for topic in topics or ("Varna",)]


async def add(svc, pid, topic: str) -> uuid.UUID:
    [sid] = await service.add_source(
        svc.db, svc.storage, pid, f"{topic}.txt", long_text(topic).encode()
    )
    return sid


async def suggest(svc, pid, ids) -> uuid.UUID:
    return await service.start_discovery(svc.db, svc.queue, pid, ids)


async def report(svc, pid, ids, **kw) -> uuid.UUID:
    req = service.RunRequest(project_id=pid, source_ids=ids, value_statement=STATEMENT, **kw)
    return await service.start_run(svc.db, svc.storage, svc.queue, svc.cfg, svc.prompts, req)


async def record(svc, run_id):
    return await service.get_run_record(svc.db, run_id)


async def rows(db) -> list[SourceDigest]:
    async with db.session() as s:
        return list(await s.scalars(select(SourceDigest).order_by(SourceDigest.made_at)))


def digests_sent(backend) -> int:
    return tasks_sent(backend).count("digest")


def reused(rec) -> list[tuple[int, str, str]]:
    return [(r.part, r.made_by.value, r.made_by_id) for d in rec.digests for r in d.reused]


async def test_a_report_after_a_suggestion_sends_no_digest(svc, fake_backend):
    pid, ids = await project(svc)
    did = await suggest(svc, pid, ids)
    await drain(svc)
    assert digests_sent(fake_backend) == 3
    run_id = await report(svc, pid, ids)
    await drain(svc)
    assert digests_sent(fake_backend) == 3
    rec = await record(svc, run_id)
    assert rec.state is RunState.COMPLETED
    assert reused(rec) == [(n, "suggestion", str(did)) for n in (1, 2, 3)]
    # the trace says what was reused; the usage and the call list hold this run's calls only
    [source] = summarize(rec).sources
    assert source.reused == rec.digests[0].reused
    lines = format_summary(summarize(rec)).splitlines()
    made = rec.digests[0].reused[0].made_at
    assert (
        f"    summary part 1 of 3: reused from suggestion {did}, made {made:%Y-%m-%d %H:%M} by "
        "model-a (fake)"
    ) in lines
    assert rec.usage.calls == len(rec.llm_calls) == len(fake_backend.requests) - 4
    assert not any("digest" in (c.prompt_id or "") for c in rec.llm_calls)


async def test_the_report_reads_the_same_with_and_without_reuse(svc):
    """Source coverage and "How this report was produced" (CRL-278) name the same facts."""
    pid, ids = await project(svc)
    first = await record(svc, await _done(svc, report(svc, pid, ids)))
    second = await record(svc, await _done(svc, report(svc, pid, ids)))
    assert reused(first) == [] and len(reused(second)) == 3
    assert summarize(first).coverage == summarize(second).coverage
    base = load_pack("icd203-base")
    shown = base.model_copy(
        update={"format": base.format.model_copy(update={"production_statement": True})}
    )
    lines = production_lines(first, shown)
    assert lines[0].startswith("Models: ") and "writer model-a" in lines[0]
    assert production_lines(second, shown) == lines


async def _done(svc, started) -> uuid.UUID:
    run_id = await started
    await drain(svc)
    return run_id


async def test_a_return_sends_only_what_is_new(svc, fake_backend):
    pid, ids = await project(svc)
    run_id = await _done(svc, report(svc, pid, ids))
    assert digests_sent(fake_backend) == 3
    child = await service.review_run(
        svc.db,
        svc.storage,
        svc.queue,
        svc.cfg,
        svc.prompts,
        run_id,
        ReviewAction.RETURN,
        note="Say more.",
    )
    await drain(svc)
    assert await state(svc.db, child) is RunState.COMPLETED
    assert digests_sent(fake_backend) == 3
    # with one more long source: only its parts
    both = await _done(svc, report(svc, pid, [await add(svc, pid, "Burgas"), *ids]))
    assert digests_sent(fake_backend) == 6
    rec = await record(svc, both)
    assert [bool(d.reused) for d in rec.digests] == [False, True]
    assert {r.split("/")[0] for s in rec.digests[1].sections for r in s.unit_refs} == {"src2"}


class Stalls:
    """Digest requests past the first `answered` never answer."""

    def __init__(self, backend, answered: int) -> None:
        self.backend, self.left, self.stalled = backend, answered, asyncio.Event()

    def __getattr__(self, name):
        return getattr(self.backend, name)

    async def chat(self, request):
        if '"task": "digest"' in request.messages[1].content:
            if self.left == 0:
                self.stalled.set()
                await asyncio.Event().wait()
            self.left -= 1
        return await self.backend.chat(request)


async def test_a_suggestion_stopped_at_its_limit_leaves_what_was_answered(
    db, fake_backend, tmp_path
):
    svc = make_services(db, fake_backend, tmp_path, pipeline=PIPELINE)
    svc.cfg.worker = svc.cfg.worker.model_copy(update={"discovery_deadline_s": 1.5})
    svc.backends = {"fake": Stalls(fake_backend, 2)}
    pid, ids = await project(svc)
    did = await suggest(svc, pid, ids)
    await drain(svc)
    assert (await service.get_discovery(db, did)).state is DiscoveryState.FAILED
    assert len(await rows(db)) == 2
    svc.backends = {"fake": fake_backend}
    rec = await record(svc, await _done(svc, report(svc, pid, ids)))
    assert digests_sent(fake_backend) == 3 and len(reused(rec)) == 2


async def test_a_second_try_sends_only_the_parts_with_no_answer(svc, fake_backend):
    """The stage is tried once more after a failure; its first try's answers are this run's own."""
    svc.cfg.backends["fake"].max_concurrency = 1
    sent = []
    chat = fake_backend.chat

    async def fails_third(request):
        if '"task": "digest"' in request.messages[1].content:
            sent.append(request)
            if len(sent) == 3:
                raise PermanentBackendError("down")
        return await chat(request)

    fake_backend.chat = fails_third
    pid, ids = await project(svc)
    rec = await record(svc, await _done(svc, report(svc, pid, ids)))
    assert rec.state is RunState.COMPLETED
    assert len(sent) == 4 and reused(rec) == []


async def test_a_run_started_over_reads_its_earlier_attempts_answers(svc, fake_backend):
    svc.backends = {"fake": (stalls := Stalls(fake_backend, 2))}
    pid, ids = await project(svc)
    run_id = await report(svc, pid, ids)
    job = svc.queue.pop()
    attempt = asyncio.create_task(run_job(svc, job.task, job.kwargs))
    await asyncio.wait_for(stalls.stalled.wait(), 10)
    attempt.cancel()  # the worker is stopped
    with pytest.raises(asyncio.CancelledError):
        await attempt
    svc.backends = {"fake": fake_backend}
    await run_job(svc, job.task, job.kwargs)
    rec = await record(svc, run_id)
    assert rec.state is RunState.COMPLETED and digests_sent(fake_backend) == 3
    assert [(maker, by) for _, maker, by in reused(rec)] == [("run", str(run_id))] * 2
    assert "reused from an earlier attempt of this run" in format_summary(summarize(rec))


async def test_an_answer_being_stored_when_the_worker_stops_is_kept(svc, fake_backend, monkeypatch):
    """The cancel comes inside the write: the write ends, and the execution waits for it."""
    writing = asyncio.Event()
    keep = source_digests.keep

    async def slow(s, *args, **kw):
        writing.set()
        await asyncio.sleep(0.2)
        await keep(s, *args, **kw)

    monkeypatch.setattr(source_digests, "keep", slow)
    svc.cfg.backends["fake"].max_concurrency = 1
    pid, ids = await project(svc)
    await report(svc, pid, ids)
    job = svc.queue.pop()
    attempt = asyncio.create_task(run_job(svc, job.task, job.kwargs))
    await asyncio.wait_for(writing.wait(), 10)
    attempt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attempt
    assert digests_sent(fake_backend) == 1 and len(await rows(svc.db)) == 1


async def test_the_switch_turns_it_off(db, fake_backend, tmp_path):
    on = make_services(db, fake_backend, tmp_path, pipeline=PIPELINE)
    off = make_services(db, fake_backend, tmp_path, pipeline=PIPELINE | {"reuse_digests": False})
    pid, ids = await project(off)
    await suggest(off, pid, ids)
    rec = await record(off, await _done(off, report(off, pid, ids)))
    assert digests_sent(fake_backend) == 6 and await rows(db) == []
    assert "reused" not in rec.model_dump_json()
    # nor is what an earlier run kept read
    await _done(on, report(on, pid, ids))
    assert len(await rows(db)) == 3
    assert reused(await record(off, await _done(off, report(off, pid, ids)))) == []


async def test_summarise_again_replaces_what_is_stored(svc, fake_backend, caplog):
    pid, ids = await project(svc)
    await _done(svc, suggest(svc, pid, ids))
    plain = await report(svc, pid, ids)
    assert svc.queue.jobs[-1].kwargs == {"run_id": str(plain)}
    await drain(svc)
    assert digests_sent(fake_backend) == 3
    again = await report(svc, pid, ids, summarise_again=True)
    assert svc.queue.jobs[-1].kwargs == {"run_id": str(again), "summarise_again": "true"}
    with caplog.at_level(logging.INFO, "corelata.worker"):
        await drain(svc)
    assert f"run {again} summarises its sources again" in caplog.text
    assert digests_sent(fake_backend) == 6 and reused(await record(svc, again)) == []
    assert {row.made_by_id for row in await rows(svc.db)} == {again}
    after = await record(svc, await _done(svc, report(svc, pid, ids)))
    assert {by for _, _, by in reused(after)} == {str(again)}


async def test_summarise_again_keeps_an_earlier_attempts_answers(svc, fake_backend):
    pid, ids = await project(svc)
    await _done(svc, suggest(svc, pid, ids))
    svc.backends = {"fake": (stalls := Stalls(fake_backend, 2))}
    await report(svc, pid, ids, summarise_again=True)
    job = svc.queue.pop()
    attempt = asyncio.create_task(run_job(svc, job.task, job.kwargs))
    await asyncio.wait_for(stalls.stalled.wait(), 10)
    attempt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attempt
    svc.backends = {"fake": fake_backend}
    await run_job(svc, job.task, job.kwargs)
    assert digests_sent(fake_backend) == 6  # three for the suggestion, three for the report


# ------------------------------------------------------------------ a server that cuts prompts


def cut(rec) -> list[str]:
    return [d for d in rec.report.metadata.degradations if d.startswith(PROMPT_CUT)]


async def _flagged(svc, pid, ids) -> None:
    rec = await record(svc, await _done(svc, report(svc, pid, ids)))
    assert len(cut(rec)) >= 1, rec.report.metadata.degradations


async def test_a_run_flagged_as_cut_leaves_none_of_its_summaries(svc, fake_backend):
    pid, ids = await project(svc)
    fake_backend.cap_prompt_tokens = 300
    await _flagged(svc, pid, ids)
    assert digests_sent(fake_backend) == 3 and await rows(svc.db) == []


async def test_summaries_from_before_the_context_was_lowered_do_not_hide_the_cut(svc, fake_backend):
    """The stored counts are larger than the server's new limit; the run's own calls are judged
    without them, and what it read goes too."""
    pid, ids = await project(svc)
    await _done(svc, suggest(svc, pid, ids))
    assert len(await rows(svc.db)) == 3
    fake_backend.cap_prompt_tokens = 300
    await _flagged(svc, pid, ids)
    assert digests_sent(fake_backend) == 3 and await rows(svc.db) == []


async def test_an_uncut_run_keeps_its_summaries(svc):
    pid, ids = await project(svc)
    for _ in range(2):
        assert cut(await record(svc, await _done(svc, report(svc, pid, ids)))) == []
    assert len(await rows(svc.db)) == 3


async def test_a_run_that_fails_on_a_server_that_cuts_leaves_none_either(
    svc, fake_backend, monkeypatch
):
    pid, ids = await project(svc)
    fake_backend.cap_prompt_tokens = 300
    down = PermanentBackendError("down")
    fake_backend.script("writer", down, down)
    monkeypatch.setattr("corelata.llm.prompt_cut.FLOOR_TOKENS", 700)
    run_id = await _done(svc, report(svc, pid, ids))
    assert await state(svc.db, run_id) is RunState.FAILED
    assert await rows(svc.db) == []


async def test_a_suggestion_on_a_server_that_cuts_leaves_none_either(
    svc, fake_backend, monkeypatch
):
    monkeypatch.setattr("corelata.llm.prompt_cut.FLOOR_TOKENS", 700)
    fake_backend.cap_prompt_tokens = 300
    pid, ids = await project(svc)
    did = await _done(svc, suggest(svc, pid, ids))
    assert (await service.get_discovery(svc.db, did)).state is DiscoveryState.COMPLETED
    assert await rows(svc.db) == []


# ------------------------------------------------------------------------ the table, out of reach


def _lost(*_a, **_k):
    raise OperationalError("SELECT", {}, Exception("server closed the connection"))


@pytest.mark.parametrize("call", ["find", "keep"])
async def test_an_unreachable_table_costs_only_the_reuse(
    svc, fake_backend, monkeypatch, caplog, call
):
    pid, ids = await project(svc)
    monkeypatch.setattr(source_digests, call, _lost)
    run_id = await _done(svc, report(svc, pid, ids))
    assert await state(svc.db, run_id) is RunState.COMPLETED
    assert digests_sent(fake_backend) == 3
    assert "server closed the connection" in caplog.text


async def test_a_failed_delete_does_not_start_the_run_over(svc, fake_backend, monkeypatch, caplog):
    pid, ids = await project(svc)
    fake_backend.cap_prompt_tokens = 300
    monkeypatch.setattr(source_digests, "drop", _lost)
    await _flagged(svc, pid, ids)
    assert "the summaries of a server that cut its prompts are still stored" in caplog.text


async def test_a_row_this_version_cannot_read_is_replaced(svc, fake_backend):
    pid, ids = await project(svc)
    await _done(svc, suggest(svc, pid, ids))
    async with svc.db.session() as s, s.begin():
        await s.execute(update(SourceDigest).values(sizes=[{"unknown": 1}]))
    rec = await record(svc, await _done(svc, report(svc, pid, ids)))
    assert reused(rec) == [] and digests_sent(fake_backend) == 6
    assert len(reused(await record(svc, await _done(svc, report(svc, pid, ids))))) == 3


async def test_a_source_deleted_meanwhile_keeps_nothing(svc, fake_backend, caplog):
    pid, ids = await project(svc)
    chat = fake_backend.chat

    async def gone(request):
        if '"task": "digest"' in request.messages[1].content:
            async with svc.db.session() as s, s.begin():
                await s.execute(text("DELETE FROM discovery_source"))
                await s.execute(text("DELETE FROM source"))
        return await chat(request)

    fake_backend.chat = gone
    await _done(svc, suggest(svc, pid, ids))
    assert await rows(svc.db) == [] and "a summary was not kept for later" in caplog.text


async def test_a_halved_digest_keeps_its_own_parts(svc, fake_backend):
    """After a context overflow the sources are cut smaller: other requests, kept beside the
    first ones."""
    svc.cfg.pipeline = svc.cfg.pipeline.model_copy(update={"digest_chunk_tokens": 1000})
    pid, ids = await project(svc)
    await _done(svc, suggest(svc, pid, ids))
    whole = digests_sent(fake_backend)
    fake_backend.script("gate", ContextOverflowError("too long"))
    rec = await record(svc, await _done(svc, report(svc, pid, ids)))
    assert rec.state is RunState.COMPLETED and reused(rec) == []
    halved = digests_sent(fake_backend) - whole
    assert halved > whole and len(await rows(svc.db)) == whole + halved
