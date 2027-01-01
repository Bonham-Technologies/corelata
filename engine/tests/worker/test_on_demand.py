"""M19 (spec §12.1, §13.5): what the hosted demo's on-demand worker, cron and purge read and do,
on a real Postgres. queue_status and needs_worker are copied from Coglossa with their tests;
cron_pass and purge_pass are Corelata's."""

import asyncio
import contextlib
import dataclasses
from datetime import timedelta

import psycopg
import psycopg_pool
import pytest
from procrastinate.exceptions import ConnectorException
from psycopg.errors import ConnectionTimeout
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from corelata import service
from corelata.schema import DiscoveryState, RunState
from corelata.store import runs
from corelata.store.db import Database
from corelata.store.models import utcnow
from corelata.worker import app as worker_app
from corelata.worker.app import (
    ORPHAN_GRACE_S,
    ProcrastinateQueue,
    QueueStatus,
    cron_pass,
    cron_queue_status,
    needs_worker,
    open_app,
    purge_pass,
    queue_status,
    run_worker,
)
from corelata.worker.connect_retry import ConnectRetry
from corelata.worker.sweep import ORPHAN_ERROR
from tests.conftest import build_config
from tests.worker.conftest import make_services, submit


async def _register_worker(db, *, heartbeat_age_s=0):
    async with db.engine.begin() as conn:
        worker_id = (
            await conn.execute(text("SELECT worker_id FROM procrastinate_register_worker_v1()"))
        ).scalar_one()
        await conn.execute(
            text(
                "UPDATE procrastinate_workers"
                " SET last_heartbeat = now() - make_interval(secs => :a) WHERE id = :w"
            ),
            {"a": heartbeat_age_s, "w": worker_id},
        )
    return worker_id


async def _defer_run(pg_url, run_id="1"):
    async with open_app(pg_url) as opened:
        await ProcrastinateQueue(opened).defer(
            service.TASK_RUN, lock=f"run:{run_id}", run_id=run_id
        )


async def test_an_empty_queue_needs_no_worker(db, pg_url):
    assert await queue_status(pg_url, 60) == QueueStatus(
        due=False, stalled=False, live_worker=False
    )
    assert not await needs_worker(pg_url, 60)


async def test_a_due_job_without_a_live_worker_needs_one(db, pg_url):
    await _defer_run(pg_url)
    await _register_worker(db, heartbeat_age_s=600)  # a dead worker's row is not a live one
    status = await queue_status(pg_url, 60)
    assert (status.due, status.live_worker, status.has_work) == (True, False, True)
    assert await needs_worker(pg_url, 60)


async def test_a_live_worker_fetches_due_jobs_itself(db, pg_url):
    await _defer_run(pg_url)
    await _register_worker(db)
    status = await queue_status(pg_url, 60)
    assert (status.due, status.live_worker, status.has_work) == (True, True, True)
    assert not await needs_worker(pg_url, 60)


async def test_a_stalled_job_needs_a_worker(db, pg_url):
    await _defer_run(pg_url)
    dead = await _register_worker(db, heartbeat_age_s=600)
    await _register_worker(db)  # even with another worker alive: someone must re-queue it
    async with db.engine.begin() as conn:
        await conn.execute(
            text("UPDATE procrastinate_jobs SET status = 'doing', worker_id = :w"), {"w": dead}
        )
    status = await queue_status(pg_url, 60)
    assert (status.due, status.stalled, status.has_work) == (False, True, True)
    assert await needs_worker(pg_url, 60)


async def test_a_job_running_on_a_live_worker_needs_none(db, pg_url):
    await _defer_run(pg_url)
    live = await _register_worker(db)
    async with db.engine.begin() as conn:
        await conn.execute(
            text("UPDATE procrastinate_jobs SET status = 'doing', worker_id = :w"), {"w": live}
        )
    status = await queue_status(pg_url, 60)
    assert not status.has_work and not status.needs_worker


def _cfg(monkeypatch, pg_url, **worker):
    monkeypatch.setenv("CORELATA_DATABASE_URL", pg_url)
    return build_config(worker={"stalled_after_s": 120, **worker})


async def test_cron_pass_starts_a_worker_for_a_run_whose_kick_was_lost(
    db, pg_url, fake_backend, tmp_path, monkeypatch
):
    """Review Focus 1: a run queued while its kick failed (the placeholder URL of the first
    deploy, a 5xx, a timeout) still gets a worker from the next cron tick."""
    cfg = _cfg(monkeypatch, pg_url)
    assert not (await cron_pass(cfg)).needs_worker  # nothing queued: no worker, no Modal bill
    svc = make_services(db, fake_backend, tmp_path)
    async with open_app(pg_url) as opened:
        run_id = await submit(dataclasses.replace(svc, queue=ProcrastinateQueue(opened)))
    assert (await cron_pass(cfg)).needs_worker
    assert (await service.run_progress(db, run_id)).state is RunState.CREATED  # left alone


async def test_cron_pass_ends_orphaned_runs_and_expired_discoveries(
    db, pg_url, fake_backend, tmp_path, monkeypatch
):
    cfg = _cfg(monkeypatch, pg_url, discovery_start_deadline_s=600)
    svc = make_services(db, fake_backend, tmp_path)
    orphan = await submit(svc)  # an in-memory queue: the run has no job in Postgres
    pid = (await service.run_progress(db, orphan)).project_id
    sources = [s.id for s in await service.list_sources(db, pid)]
    async with open_app(pg_url) as opened:
        waiting = await service.start_discovery(db, ProcrastinateQueue(opened), pid, sources)
    long_ago = utcnow() - timedelta(seconds=max(ORPHAN_GRACE_S, 600) + 60)
    async with db.engine.begin() as conn:
        await conn.execute(text("UPDATE run SET created_at = :t"), {"t": long_ago})
        await conn.execute(text("UPDATE discovery SET created_at = :t"), {"t": long_ago})
    # the discovery's job is still due, so a worker is wanted
    assert (await cron_pass(cfg)).needs_worker
    progress = await service.run_progress(db, orphan)
    assert progress.state is RunState.FAILED and progress.error == ORPHAN_ERROR.format(what="run")
    view = await service.get_discovery(db, waiting)
    assert view.state is DiscoveryState.FAILED
    assert view.error == service.discovery_start_error(600)


async def test_cron_pass_closes_its_database(db, pg_url, monkeypatch):
    disposed = []
    real = Database.dispose

    async def dispose(self):
        disposed.append(self.url)
        await real(self)

    monkeypatch.setattr(Database, "dispose", dispose)
    await cron_pass(_cfg(monkeypatch, pg_url))
    await purge_pass(_cfg(monkeypatch, pg_url))
    assert disposed == [pg_url] * 3  # one for each sweep and one for the purge


def _at_once():
    return ConnectRetry(delay=lambda: 0.0)


class _Phases:
    """Records the phases `cron_pass` enters and how each ended."""

    def __init__(self):
        self.seen = []

    @contextlib.contextmanager
    def __call__(self, name):
        try:
            yield
        except BaseException as e:
            self.seen.append((name, type(e).__name__))
            raise
        self.seen.append((name, "ok"))


async def test_cron_pass_runs_each_step_once_inside_its_phase(db, pg_url, monkeypatch):
    """CRL-312: three phases in order, and the status it answers with is the one it read."""
    await _defer_run(pg_url)
    await _register_worker(db)
    reads = []

    async def counted(*args, **kwargs):
        reads.append(args)
        return await queue_status(*args, **kwargs)

    monkeypatch.setattr(worker_app, "queue_status", counted)
    phases = _Phases()
    status = await cron_pass(_cfg(monkeypatch, pg_url), phases)
    assert phases.seen == [
        ("orphan_sweep", "ok"),
        ("discovery_expiry", "ok"),
        ("queue_check", "ok"),
    ]
    assert status == QueueStatus(due=True, stalled=False, live_worker=True)
    assert len(reads) == 1


async def _discovery(db, discovery_id):
    async with db.engine.connect() as conn:
        row = await conn.execute(text("SELECT * FROM discovery WHERE id = :i"), {"i": discovery_id})
        return dict(row.mappings().one())


async def _overdue(db, pg_url, svc):
    """A run without a job and a discovery past its deadline: one row for each sweep."""
    orphan = await submit(svc)
    pid = (await service.run_progress(db, orphan)).project_id
    sources = [s.id for s in await service.list_sources(db, pid)]
    async with open_app(pg_url) as opened:
        waiting = await service.start_discovery(db, ProcrastinateQueue(opened), pid, sources)
    long_ago = {"t": utcnow() - timedelta(seconds=max(ORPHAN_GRACE_S, 600) + 60)}
    async with db.engine.begin() as conn:
        await conn.execute(text("UPDATE run SET created_at = :t"), long_ago)
        await conn.execute(text("UPDATE discovery SET created_at = :t"), long_ago)
    return orphan, waiting


@pytest.mark.parametrize(
    ("phase", "step"),
    [
        ("orphan_sweep", "sweep_orphans"),
        ("discovery_expiry", "expire_discoveries"),
        ("queue_check", "queue_status"),
    ],
)
async def test_a_step_that_loses_the_database_ends_the_pass(
    db, pg_url, fake_backend, tmp_path, monkeypatch, phase, step
):
    """CRL-312: a wrapped timeout right after a step's own work, as on 2026-12-22. The error
    passes through, the database is closed, no later step runs, and the next pass changes and
    notifies nothing a second time. Only the queue, which is just read, is read again
    (CRL-313)."""
    cfg = _cfg(monkeypatch, pg_url, discovery_start_deadline_s=600)
    orphan, waiting = await _overdue(db, pg_url, make_services(db, fake_backend, tmp_path))
    disposed, notified = [], []
    real_step, dispose = getattr(worker_app, step), Database.dispose
    notify = runs.notify_run

    async def fails(*args, **kwargs):
        await real_step(*args, **kwargs)
        raise OperationalError("SELECT 1", {}, ConnectionTimeout("timed out"))

    async def counted_dispose(self):
        disposed.append(self.url)
        await dispose(self)

    async def counted_notify(s, run_id):
        notified.append(run_id)
        await notify(s, run_id)

    monkeypatch.setattr(Database, "dispose", counted_dispose)
    monkeypatch.setattr(runs, "notify_run", counted_notify)
    phases = _Phases()
    with monkeypatch.context() as m:
        m.setattr(worker_app, step, fails)
        with pytest.raises(OperationalError) as caught:
            await cron_pass(cfg, phases, _at_once())
    assert isinstance(caught.value.orig, ConnectionTimeout)
    order = ["orphan_sweep", "discovery_expiry", "queue_check"]
    ended = order[: order.index(phase) + 1]
    tries = 2 if phase == "queue_check" else 1
    assert phases.seen == [*((p, "ok") for p in ended[:-1]), *[(phase, "OperationalError")] * tries]
    assert disposed == [pg_url] * min(len(ended), 2)
    failed = await service.run_progress(db, orphan)
    assert failed.state is RunState.FAILED
    expired = await _discovery(db, waiting)
    # the sweep that failed came before the expiry, so the next pass is the first to expire it
    assert (expired["state"] == "failed") == (phase != "orphan_sweep")

    await cron_pass(cfg)
    first = await _discovery(db, waiting)
    assert first["state"] == "failed" and first["finished_at"] is not None
    if phase != "orphan_sweep":
        assert first == expired
    assert (await cron_pass(cfg)).due  # the discovery's job still waits
    assert await _discovery(db, waiting) == first
    assert await service.run_progress(db, orphan) == failed
    assert notified == [orphan]


class _Connects:
    """Every new connection to Postgres, SQLAlchemy's and then the pool's four: those whose
    number is in `ends` end that way instead of connecting, the others are real."""

    def __init__(self, monkeypatch, ends=()):
        self.ends, self.made, self.release = dict(ends), 0, asyncio.Event()
        real = psycopg.AsyncConnection.connect.__func__

        async def connect(cls, *args, **kwargs):
            self.made += 1
            end = self.ends.get(self.made)
            if end == "hang":
                await self.release.wait()
                raise ConnectionTimeout("timed out")
            if end is not None:
                raise end
            return await real(cls, *args, **kwargs)

        monkeypatch.setattr(psycopg.AsyncConnection, "connect", classmethod(connect))


def _first_pool_waits(monkeypatch, seconds):
    """The first pool opened gives up filling after `seconds`; later ones keep the usual 30, so
    a slow host can't fail the second try."""
    real, waits = psycopg_pool.AsyncConnectionPool.open, [seconds]

    async def opens(self, wait=False, timeout=30.0):
        await real(self, wait, waits.pop() if waits else timeout)

    monkeypatch.setattr(psycopg_pool.AsyncConnectionPool, "open", opens)


def _tasks():
    return {t for t in asyncio.all_tasks() if not t.done()}


@pytest.fixture
def notified(monkeypatch):
    sent, notify = [], runs.notify_run

    async def counted(s, run_id):
        sent.append(run_id)
        await notify(s, run_id)

    monkeypatch.setattr(runs, "notify_run", counted)
    return sent


@pytest.mark.parametrize(
    ("number", "phase"), [(1, "orphan_sweep"), (2, "discovery_expiry"), (3, "queue_check")]
)
async def test_a_connection_that_timed_out_is_made_again(
    db, pg_url, fake_backend, tmp_path, monkeypatch, notified, number, phase
):
    """CRL-313: before each step's first statement, the step is tried once more on a fresh
    connection; the steps before it are not repeated and each row changes once."""
    cfg = _cfg(monkeypatch, pg_url, discovery_start_deadline_s=600)
    orphan, waiting = await _overdue(db, pg_url, make_services(db, fake_backend, tmp_path))
    connects = _Connects(monkeypatch, {number: ConnectionTimeout("timed out")})
    # the pool would connect again by itself a second later, so it is made to give up sooner
    _first_pool_waits(monkeypatch, 0.4)
    before, phases = _tasks(), _Phases()
    status = await cron_pass(cfg, phases, _at_once())
    order = ["orphan_sweep", "discovery_expiry", "queue_check"]
    failed = "PoolTimeout" if phase == "queue_check" else "OperationalError"
    expected = [(p, "ok") for p in order]
    expected.insert(order.index(phase), (phase, failed))
    assert phases.seen == expected
    pool = 4
    assert connects.made == 2 + pool + (pool if phase == "queue_check" else 1)
    assert status.needs_worker and notified == [orphan]
    assert (await service.run_progress(db, orphan)).state is RunState.FAILED
    assert (await _discovery(db, waiting))["state"] == "failed"
    assert _tasks() == before


async def test_a_commit_that_may_have_happened_is_not_replayed(
    db, pg_url, fake_backend, tmp_path, monkeypatch, notified
):
    """The answer to the first sweep's commit is lost: that is a failure of this run, and the
    next one finds the work done."""
    cfg = _cfg(monkeypatch, pg_url)
    orphan, _ = await _overdue(db, pg_url, make_services(db, fake_backend, tmp_path))
    commit = psycopg.AsyncConnection.commit

    async def lost(self):
        await commit(self)
        raise ConnectionTimeout("timed out")

    phases = _Phases()
    with monkeypatch.context() as m:
        m.setattr(psycopg.AsyncConnection, "commit", lost)
        with pytest.raises(OperationalError):
            await cron_pass(cfg, phases, _at_once())
    assert phases.seen == [("orphan_sweep", "OperationalError")]
    assert (await service.run_progress(db, orphan)).state is RunState.FAILED
    await cron_pass(cfg)
    assert notified == [orphan]


@pytest.mark.parametrize("number", [1, 3])
async def test_a_connection_that_hangs_ends_at_the_deadline(db, pg_url, monkeypatch, number):
    connects = _Connects(monkeypatch, {number: "hang"})
    before, phases = _tasks(), _Phases()
    with pytest.raises(TimeoutError):
        await cron_pass(_cfg(monkeypatch, pg_url), phases, ConnectRetry(deadline_s=0.5))
    phase = "orphan_sweep" if number == 1 else "queue_check"
    assert phases.seen[-1] == (phase, "TimeoutError")
    assert len(phases.seen) == number
    # the pool is closed, and all that can outlive it is a connection being made, which the
    # driver's own 10-second timeout ends
    connects.release.set()
    if left := _tasks() - before:
        await asyncio.wait(left, timeout=5)
    assert _tasks() == before


async def test_a_queue_that_cannot_be_reached_for_good_says_why(db, pg_url, monkeypatch):
    """The pool says only that it did not fill in time. The reason that lasts is named instead,
    even when a later try of the pool timed out, and nothing is tried again."""
    _first_pool_waits(monkeypatch, 0.4)
    refused = psycopg.OperationalError("connection refused")
    late = {n: ConnectionTimeout("timed out") for n in range(3, 9)}
    connects = _Connects(monkeypatch, {1: late[3], 2: refused, **late})
    phases = _Phases()
    with pytest.raises(psycopg.OperationalError) as caught:
        await _at_once().run(
            phases, "queue_check", lambda opened: cron_queue_status(pg_url, 60, opened)
        )
    assert caught.value is refused
    assert connects.made == 4
    assert phases.seen == [("queue_check", "OperationalError")]


async def test_a_connector_error_after_the_start_is_not_replaced(db, pg_url, monkeypatch):
    """A refused connection the pool got over is not the reason a later statement failed."""
    _Connects(monkeypatch, {1: psycopg.OperationalError("connection refused")})
    monkeypatch.setattr(worker_app, "_PENDING_SQL", "SELECT 1/0 AS due")
    with pytest.raises(ConnectorException) as caught:
        await cron_queue_status(pg_url, 60, lambda: None)
    assert isinstance(caught.value.__cause__, psycopg.errors.DivisionByZero)


async def test_purge_pass_deletes_closed_jobs_older_than_the_retention(db, pg_url, monkeypatch):
    await _defer_run(pg_url, "old")
    await _defer_run(pg_url, "new")
    async with db.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE procrastinate_jobs SET status = 'failed', scheduled_at = now() - "
                "make_interval(days => CASE WHEN lock = 'run:old' THEN 40 ELSE 1 END)"
            )
        )
    assert await purge_pass(_cfg(monkeypatch, pg_url, job_retention_days=30)) == 1
    async with db.engine.connect() as conn:
        left = (await conn.execute(text("SELECT lock FROM procrastinate_jobs"))).scalars().all()
    assert left == ["run:new"]


async def test_an_idle_burst_worker_leaves_nothing_for_the_cron(
    db, pg_url, fake_backend, tmp_path, monkeypatch
):
    """A burst worker started on an empty queue (a late kick) defers procrastinate's periodic
    jobs, runs them and exits; it leaves no due job, so the cron does not start another one
    every five minutes (spec §10.2: nobody using it, Modal bills nothing)."""
    cfg = _cfg(monkeypatch, pg_url)
    svc = make_services(db, fake_backend, tmp_path)

    async def factory(cfg, queue):
        return dataclasses.replace(svc, db=Database(pg_url), queue=queue)

    await run_worker(cfg, burst=True, install_signal_handlers=False, services_factory=factory)
    assert not await needs_worker(pg_url, cfg.worker.stalled_after_s)
    assert not (await cron_pass(cfg)).needs_worker
    assert worker_app.QUEUE == "corelata"
