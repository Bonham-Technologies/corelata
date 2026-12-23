"""CRL-295: the bounded threads the API parses uploads in."""

import asyncio
import contextlib
import contextvars
import threading

import pytest

from corelata.ingest.pool import ParsePool, ParsersBusyError

BUSY = "the server is busy reading other files; try again in a minute"


@contextlib.contextmanager
def _pool(slots: int | None = 1, wait_s: float = 30.0):
    pool = ParsePool(slots, wait_s)
    try:
        yield pool
    finally:
        pool.close()


async def _started(event: threading.Event) -> None:
    assert await asyncio.to_thread(event.wait, 5)


async def test_a_parse_gives_its_result_or_its_error_and_sees_the_callers_context():
    who = contextvars.ContextVar("who", default="nobody")
    who.set("analyst")

    def fail() -> None:
        raise ValueError("unreadable")

    with _pool() as pool:
        assert await pool.run(lambda a, b: (a + b, who.get()), 1, 2) == (3, "analyst")
        with pytest.raises(ValueError, match="unreadable"):
            await pool.run(fail)


def test_without_a_number_there_is_a_slot_per_cpu(monkeypatch):
    monkeypatch.setattr("os.process_cpu_count", lambda: 3)
    with _pool(None) as pool:
        assert pool.slots == 3
    monkeypatch.setattr("os.process_cpu_count", lambda: None)
    with _pool(None) as pool:
        assert pool.slots == 1


async def test_a_parse_that_gets_no_slot_in_time_never_starts(caplog):
    begun, release, ran = threading.Event(), threading.Event(), []

    def slow() -> str:
        begun.set()
        release.wait(5)
        return "read"

    with _pool(wait_s=0.05) as pool:
        first = asyncio.create_task(pool.run(slow))
        await _started(begun)
        with pytest.raises(ParsersBusyError) as refused:
            await pool.run(ran.append, "second")
        assert str(refused.value) == BUSY
        assert refused.value.retry_after_s == 1
        assert "all 1 parse slots stayed busy" in caplog.text
        release.set()
        # the wait is for a slot, not for the parse: one that has started is never cut short
        assert await first == "read"
        await pool.run(ran.append, "third")
    assert ran == ["third"]


async def test_the_next_parse_takes_the_slot_when_it_comes_free():
    begun, release = threading.Event(), threading.Event()

    def slow() -> None:
        begun.set()
        release.wait(5)

    with _pool() as pool:
        first = asyncio.create_task(pool.run(slow))
        await _started(begun)
        second = asyncio.create_task(pool.run(lambda: "second"))
        await asyncio.sleep(0.02)
        assert not second.done()
        release.set()
        assert await second == "second"
        await first


async def test_a_cancelled_caller_gives_up_its_place_but_a_running_parse_keeps_its_slot():
    begun, release, ran = threading.Event(), threading.Event(), []

    def slow() -> None:
        begun.set()
        release.wait(5)
        ran.append("slow")
        raise ValueError("nobody is waiting for this")

    with _pool() as pool:
        first = asyncio.create_task(pool.run(slow))
        await _started(begun)
        waiting = asyncio.create_task(pool.run(ran.append, "waiting"))
        await asyncio.sleep(0)
        for task in (waiting, first):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        third = asyncio.create_task(pool.run(ran.append, "third"))
        await asyncio.sleep(0.02)
        assert ran == []  # the slot is still the first one's
        release.set()
        await third
    assert ran == ["slow", "third"]
