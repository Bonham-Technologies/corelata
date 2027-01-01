"""CRL-313: when the hosted cron tries a step's connection again, on a clock that the tests move."""

import asyncio
import contextlib

import psycopg
import pytest
from psycopg import errors
from psycopg_pool import PoolTimeout
from sqlalchemy.exc import OperationalError

from corelata.worker.connect_retry import DEADLINE_S, ConnectRetry, timed_out


class _Clock:
    """Time that passes only while something sleeps on it."""

    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class _Step:
    """A step whose tries end as `ends` says; `opens` is whether they got their connection first."""

    def __init__(self, *ends, opens=False, clock=None, takes=0.0):
        self.ends, self.opens, self.clock, self.takes = list(ends), opens, clock, takes
        self.tries = self.closed = 0

    async def __call__(self, opened):
        self.tries += 1
        try:
            if self.clock:
                self.clock.now += self.takes
            if self.opens:
                opened()
            end = self.ends.pop(0)
            if isinstance(end, BaseException):
                raise end
            return end
        finally:
            self.closed += 1


def _wrapped(cause, *, linked=True):
    """What SQLAlchemy raises for `cause`; psycopg's own error is always its `orig`."""
    error = OperationalError("SELECT 1", {}, cause)
    error.__cause__ = cause if linked else None
    return error


def _from(error, cause):
    error.__cause__ = cause
    return error


def _while(error, handled):
    error.__context__ = handled
    return error


@pytest.fixture
def clock():
    return _Clock()


@pytest.fixture
def phases():
    seen = []

    @contextlib.contextmanager
    def phase(name):
        try:
            yield
        except BaseException as e:
            seen.append((name, type(e).__name__))
            raise
        seen.append((name, "ok"))

    phase.seen = seen
    return phase


def _retry(clock, delay=2.5, **kw):
    return ConnectRetry(delay=lambda: delay, clock=clock, sleep=clock.sleep, **kw)


TIMEOUTS = [
    errors.ConnectionTimeout("late"),
    _wrapped(errors.ConnectionTimeout("late")),
    _wrapped(errors.ConnectionTimeout("late"), linked=False),
    PoolTimeout("late"),
    _from(RuntimeError(), PoolTimeout("late")),
    _from(PoolTimeout("late"), errors.ConnectionTimeout("late")),
]


@pytest.mark.parametrize("error", TIMEOUTS, ids=range(len(TIMEOUTS)))
async def test_a_connection_that_timed_out_is_tried_once_more(clock, phases, error):
    step = _Step(error, "answer")
    assert await _retry(clock).run(phases, "queue_check", step) == "answer"
    assert (step.tries, step.closed, clock.slept) == (2, 2, [2.5])
    assert phases.seen == [("queue_check", type(error).__name__), ("queue_check", "ok")]


async def test_a_second_timeout_is_the_answer(clock, phases):
    last = errors.ConnectionTimeout("second")
    step = _Step(errors.ConnectionTimeout("first"), last, "never")
    with pytest.raises(errors.ConnectionTimeout) as caught:
        await _retry(clock).run(phases, "p", step, read_only=True)
    assert caught.value is last
    assert (step.tries, clock.slept) == (2, [2.5])


PERMANENT = [
    psycopg.OperationalError("connection refused"),
    _wrapped(psycopg.OperationalError("connection refused")),
    errors.InvalidPassword("no"),
    errors.InvalidCatalogName("no"),
    errors.UndefinedTable("no"),
    errors.TooManyConnections("no"),
    _from(PoolTimeout("late"), errors.InvalidPassword("no")),
    _from(errors.ConnectionTimeout("late"), psycopg.OperationalError("refused")),
    _while(errors.ConnectionTimeout("late"), errors.InvalidPassword("no")),
    _while(TimeoutError(), errors.ConnectionTimeout("late")),
    _while(ValueError("a bug"), errors.ConnectionTimeout("late")),
    ValueError("wrong database"),
]


@pytest.mark.parametrize("error", PERMANENT, ids=range(len(PERMANENT)))
@pytest.mark.parametrize("read_only", [False, True])
async def test_nothing_else_is_tried_again(clock, phases, error, read_only):
    step = _Step(error)
    with pytest.raises(type(error)) as caught:
        await _retry(clock).run(phases, "p", step, read_only=read_only)
    assert caught.value is error
    assert (step.tries, clock.slept) == (1, [])


async def test_a_step_that_got_its_connection_is_not_repeated(clock, phases):
    """Its statements may have run, and a commit whose answer was lost may have happened."""
    step = _Step(_wrapped(errors.ConnectionTimeout("late")), opens=True)
    with pytest.raises(OperationalError):
        await _retry(clock).run(phases, "p", step)
    assert (step.tries, clock.slept) == (1, [])


async def test_a_read_only_step_is_repeated_but_not_for_a_busy_pool(clock, phases):
    again = _Step(errors.ConnectionTimeout("late"), "answer", opens=True)
    assert await _retry(clock).run(phases, "p", again, read_only=True) == "answer"
    busy = _Step(PoolTimeout("late"), opens=True)
    with pytest.raises(PoolTimeout):
        await _retry(clock).run(phases, "p", busy, read_only=True)
    assert (again.tries, busy.tries) == (2, 1)


async def test_the_second_try_needs_time_left(clock, phases):
    """A wait that would reach the deadline isn't started, and the first error is the answer."""
    step = _Step(errors.ConnectionTimeout("late"), clock=clock, takes=DEADLINE_S - 2.5)
    with pytest.raises(errors.ConnectionTimeout):
        await _retry(clock).run(phases, "p", step)
    assert (step.tries, clock.slept) == (1, [])


async def test_a_wait_that_outlasts_the_deadline_ends_the_step(clock, phases):
    async def oversleeps(_):
        clock.now += DEADLINE_S

    first = errors.ConnectionTimeout("late")
    step = _Step(first)
    retry = ConnectRetry(delay=lambda: 1.0, clock=clock, sleep=oversleeps)
    with pytest.raises(errors.ConnectionTimeout) as caught:
        await retry.run(phases, "p", step)
    assert caught.value is first and step.tries == 1


async def test_the_deadline_cancels_a_try_that_hangs(phases):
    """On the real clock: the hanging try is cancelled, cleaned up and not repeated."""
    closed = []

    async def hangs(opened):
        try:
            await asyncio.Event().wait()
        finally:
            closed.append(True)

    with pytest.raises(TimeoutError):
        await ConnectRetry(deadline_s=0.05).run(phases, "p", hangs)
    assert closed == [True]
    assert phases.seen == [("p", "TimeoutError")]


async def test_the_second_try_gets_only_the_time_that_is_left(clock, phases, monkeypatch):
    budgets = []
    real = asyncio.timeout
    monkeypatch.setattr(asyncio, "timeout", lambda s: budgets.append(s) or real(s))
    step = _Step(errors.ConnectionTimeout("late"), "answer", clock=clock, takes=30.0)
    await _retry(clock, delay=4.0).run(phases, "p", step)
    assert budgets == [75.0, 41.0]


@pytest.mark.parametrize("during", ["try", "wait"])
async def test_a_cancel_from_outside_is_never_retried(phases, during):
    tries, reached = [], asyncio.Event()

    async def step(opened):
        tries.append(True)
        if during == "wait":
            raise errors.ConnectionTimeout("late")
        reached.set()
        await asyncio.Event().wait()

    async def sleep(_):
        reached.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(ConnectRetry(sleep=sleep).run(phases, "p", step))
    await asyncio.wait_for(reached.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert tries == [True]


def test_the_usual_wait_is_one_to_four_seconds():
    waits = [ConnectRetry().delay() for _ in range(200)]
    assert min(waits) >= 1 and max(waits) <= 4 and len(set(waits)) > 1


def test_a_chain_that_loops_ends():
    a, b = errors.ConnectionTimeout(), RuntimeError()
    a.__cause__, b.__cause__ = b, a
    assert timed_out(a) and not timed_out(RuntimeError())
