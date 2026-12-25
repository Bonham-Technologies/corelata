"""Runs that wait out a model server's restart (`retry.outage_wait_s`, CRL-314), over HTTP
against the fake server's rehearsed outage."""

import asyncio
import socket
import time
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from corelata import pipeline, service
from corelata.cli_ops import _show_run
from corelata.llm.openai_compat import OpenAICompatBackend
from corelata.pipeline import NullObserver
from corelata.schema import ModelWait, RunState
from corelata.testing.fake_openai import FakeOpenAIServer
from corelata.worker.execute import run_job
from tests.conftest import build_config
from tests.worker.conftest import make_services, state, submit

RETRY = {"max_attempts": 2, "base_delay_s": 0.01, "max_delay_s": 0.02}
WAITS = {**RETRY, "outage_wait_s": 30}


class _Watcher(NullObserver):
    def __init__(self) -> None:
        self.waits: list[ModelWait | None] = []
        self.cancel = False
        self.shows = True

    async def cancel_requested(self) -> bool:
        return self.cancel

    async def waiting(self, wait: ModelWait | None) -> bool:
        self.waits.append(wait)
        return self.shows


@pytest.fixture(autouse=True)
def _poll_often(monkeypatch):
    monkeypatch.setattr(pipeline, "CANCEL_POLL_S", 0.05)


@pytest.fixture
def http_run(run, monkeypatch):
    """`run` against a real HTTP server: the fake backend's `chat` goes over the wire."""

    async def _run(fake_backend, url: str, *, retry: dict, stream: bool = False, observer=None):
        wire = OpenAICompatBackend("fake", url, stream=stream)
        monkeypatch.setattr(fake_backend, "chat", wire.chat)
        try:
            cfg = build_config(retry=retry, backends={"fake": {"base_url": url, "stream": stream}})
            return await run(cfg=cfg, observer=observer)
        finally:
            await wire.aclose()

    return _run


@pytest.mark.parametrize("stream", [False, True])
async def test_a_run_survives_a_restart_of_its_model_server(http_run, fake_backend, stream):
    """Acceptance 5: down for a while in the middle of the run, then up: the run completes."""
    watcher = _Watcher()
    with FakeOpenAIServer(outage_s=1.2, outage_after=1) as server:
        rec = await http_run(
            fake_backend, server.base_url, retry=WAITS, stream=stream, observer=watcher
        )
        assert server.refused >= 3  # more than max_attempts allows
    assert rec.state is RunState.COMPLETED and rec.report is not None and rec.error is None
    failed = [c for c in rec.llm_calls if not c.ok]
    assert len(failed) == server.refused and {c.role for c in failed} == {"writer"}
    # past max_attempts a failed attempt is recorded without repeating its request
    assert [c.request is not None for c in failed] == [True, True] + [False] * (len(failed) - 2)
    shown, cleared = watcher.waits
    assert shown is not None and shown.server == "fake" and cleared is None
    assert timedelta(0) <= datetime.now(UTC) - shown.since < timedelta(minutes=1)


async def test_without_the_setting_the_same_restart_fails_the_run(http_run, fake_backend):
    """Acceptance 1: unset is what a run did before, `max_attempts` a stage and no more."""
    watcher = _Watcher()
    with FakeOpenAIServer(outage_s=60, outage_after=1) as server:
        rec = await http_run(fake_backend, server.base_url, retry=RETRY, observer=watcher)
    assert rec.state is RunState.FAILED and rec.report is None
    assert watcher.waits == []


async def test_a_run_waits_for_a_server_that_is_not_listening_yet(http_run, fake_backend):
    """A refused connection, as while a container starts."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    task = asyncio.create_task(http_run(fake_backend, f"http://127.0.0.1:{port}/v1", retry=WAITS))
    await asyncio.sleep(0.5)
    with FakeOpenAIServer(port=port):
        rec = await task
    assert rec.state is RunState.COMPLETED


async def test_a_wait_that_is_spent_fails_the_run_with_the_servers_error(http_run, fake_backend):
    with FakeOpenAIServer(outage_s=60, outage_status=503) as server:
        started = time.monotonic()
        rec = await http_run(fake_backend, server.base_url, retry={**RETRY, "outage_wait_s": 3})
        # the stage's own retry does not start the wait over, which would take 6 s
        assert 3 <= time.monotonic() - started < 5.5
    assert rec.state is RunState.FAILED and "HTTP 503" in (rec.error or "")


@pytest.mark.parametrize("status", [401, 404])
async def test_a_refused_key_or_unknown_model_fails_at_once(http_run, fake_backend, status):
    """Acceptance 4, with the setting on."""
    watcher = _Watcher()
    with FakeOpenAIServer(fail_status=status) as server:
        started = time.monotonic()
        rec = await http_run(fake_backend, server.base_url, retry=WAITS, observer=watcher)
        assert time.monotonic() - started < 10  # WAITS allows 30
        assert len(server.requests) == 2  # the stage's one retry, as before
    assert rec.state is RunState.FAILED and f"HTTP {status}" in (rec.error or "")
    assert watcher.waits == []


async def test_a_cancel_ends_the_wait_without_a_streamed_backend(http_run, fake_backend):
    """Acceptance 3: as quickly as it ends a running stage of a streamed run."""
    watcher = _Watcher()
    with FakeOpenAIServer(outage_s=60) as server:
        task = asyncio.create_task(
            http_run(fake_backend, server.base_url, retry=WAITS, observer=watcher)
        )
        while not watcher.waits:
            await asyncio.sleep(0.02)
        watcher.cancel = True
        rec = await asyncio.wait_for(task, 10)  # the outage lasts 60
    assert rec.state is RunState.CANCELLED
    assert (rec.stages[-1].stage, rec.stages[-1].error) == ("gating", pipeline.CANCELLED_IN_STAGE)


async def test_a_wait_the_observer_could_not_show_is_told_again(http_run, fake_backend):
    watcher = _Watcher()
    watcher.shows = False
    with FakeOpenAIServer(outage_s=0.5) as server:
        rec = await http_run(fake_backend, server.base_url, retry=WAITS, observer=watcher)
    assert rec.state is RunState.COMPLETED
    assert len(watcher.waits) > 1 and None not in watcher.waits  # it never showed, so none to clear


# --- the stored run -------------------------------------------------------------------------


async def _until(condition, seconds: float = 5.0):
    deadline = time.monotonic() + seconds
    while (value := await condition()) is None:
        assert time.monotonic() < deadline, "it never happened"
        await asyncio.sleep(0.05)
    return value


async def test_a_waiting_run_says_so_until_the_server_is_back(db, tmp_path, monkeypatch):
    """Acceptance 3: the progress the page and `corelata status` read names the server and since
    when; a database blip while it is written costs nothing but time."""
    from corelata.worker.execute import DbObserver

    real, blips = DbObserver.locked, []

    async def locked(self, s):
        if self.waits_seen and len(blips) < 2:
            blips.append(1)
            if len(blips) == 1:
                raise OperationalError("select", {}, Exception("server closed the connection"))
            raise PoolTimeout("QueuePool limit reached")
        return await real(self, s)

    seen_wait = DbObserver.waiting

    async def waiting(self, wait):
        DbObserver.waits_seen = True
        try:
            return await seen_wait(self, wait)
        finally:
            DbObserver.waits_seen = False

    monkeypatch.setattr(DbObserver, "waits_seen", False, raising=False)
    monkeypatch.setattr(DbObserver, "locked", locked)
    monkeypatch.setattr(DbObserver, "waiting", waiting)
    with FakeOpenAIServer(outage_s=2.5) as server:
        backend = OpenAICompatBackend("fake", server.base_url)
        svc = make_services(
            db, backend, tmp_path, retry=WAITS, backends={"fake": {"base_url": server.base_url}}
        )
        run_id = await submit(svc)
        job = svc.queue.pop()
        assert job is not None
        worker = asyncio.create_task(run_job(svc, job.task, job.kwargs))

        async def shown():
            progress = await service.run_progress(db, run_id)
            return progress if progress.waiting else None

        progress = await _until(shown)
        assert len(blips) == 2  # the first writes failed, a later poll's did not
        assert progress.state is RunState.GATING and progress.waiting.server == "fake"
        now = datetime.now(UTC)
        assert timedelta(0) <= now - progress.waiting.since < timedelta(seconds=30)
        line = f"waiting for the model server fake, down or busy since {progress.waiting.since:%Y}"
        assert line in _show_run(progress)
        await worker
        await backend.aclose()
    done = await service.run_progress(db, run_id)
    assert done.state is RunState.COMPLETED and done.waiting is None
    assert "waiting for the model server" not in _show_run(done)


async def test_a_run_nothing_is_writing_waits_for_no_model_server(services, pg_url):
    """The wait a dead worker left behind is not shown, and the next attempt clears it."""
    run_id = await submit(services)
    wait = '{"server": "fake", "since": "2026-12-25T11:00:00Z"}'
    with psycopg.connect(pg_url) as conn:
        conn.execute(
            "UPDATE run SET state = 'failed', model_wait = %s::jsonb WHERE id = %s", (wait, run_id)
        )
    assert (await service.run_progress(services.db, run_id)).waiting is None
    with psycopg.connect(pg_url) as conn:
        conn.execute("UPDATE run SET state = 'drafting' WHERE id = %s", (run_id,))
    assert (await service.run_progress(services.db, run_id)).waiting is not None
    job = services.queue.pop()
    assert job is not None
    await run_job(services, job.task, job.kwargs)
    assert await state(services.db, run_id) is RunState.COMPLETED
    with psycopg.connect(pg_url) as conn:
        row = conn.execute("SELECT model_wait FROM run WHERE id = %s", (run_id,)).fetchone()
    assert row == (None,)


@pytest.fixture
def services(db, fake_backend, tmp_path):
    return make_services(db, fake_backend, tmp_path)
