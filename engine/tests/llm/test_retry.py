import random
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from corelata.config import RetryConfig
from corelata.llm.retry import OutageBoard, RetryPolicy, call_with_retry
from corelata.llm.types import PermanentBackendError, TransientBackendError
from corelata.schema import ModelWait


def test_delay_grows_exponentially_with_jitter_and_cap():
    policy = RetryPolicy(max_attempts=5, base_delay_s=2, max_delay_s=5)
    rng = random.Random(0)
    delays = [policy.delay(a, rng) for a in (1, 2, 3, 4)]
    assert 1.0 <= delays[0] <= 2.0
    assert 2.0 <= delays[1] <= 4.0
    assert 2.5 <= delays[2] <= 5.0
    assert delays[3] <= 5.0


def test_from_config():
    p = RetryPolicy.from_config(RetryConfig(max_attempts=2, base_delay_s=1, max_delay_s=3))
    assert (p.max_attempts, p.base_delay_s, p.max_delay_s) == (2, 1, 3)


async def test_retries_transient_then_succeeds():
    calls, slept = [], []

    async def fn():
        calls.append(1)
        if len(calls) < 3:
            raise TransientBackendError("busy")
        return "ok"

    async def sleep(d):
        slept.append(d)

    result = await call_with_retry(
        fn, RetryPolicy(max_attempts=3), sleep=sleep, rng=random.Random(1)
    )
    assert result == "ok"
    assert len(calls) == 3
    assert len(slept) == 2


async def test_gives_up_after_max_attempts():
    async def fn():
        raise TransientBackendError("down")

    async def sleep(d):
        pass

    with pytest.raises(TransientBackendError):
        await call_with_retry(fn, RetryPolicy(max_attempts=2), sleep=sleep)


async def test_permanent_errors_are_not_retried():
    calls = []

    async def fn():
        calls.append(1)
        raise PermanentBackendError("bad request")

    with pytest.raises(PermanentBackendError):
        await call_with_retry(fn, RetryPolicy(max_attempts=5))
    assert calls == [1]


# --- retry.outage_wait_s (CRL-314) ----------------------------------------------------------


class _Clock:
    """A clock that only `sleep` moves, so an outage is waited out without waiting."""

    def __init__(self) -> None:
        self.t = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds

    def now(self) -> datetime:
        return START + timedelta(seconds=self.t - 1000.0)


START = datetime(2026, 12, 25, 11, tzinfo=UTC)


def _board(clock: _Clock, wait_s: float) -> OutageBoard:
    return OutageBoard(wait_s, clock=clock, now=clock.now)


def _down(message: str = "refused", **kw) -> TransientBackendError:
    return TransientBackendError(message, outage=True, **kw)


def _retry(fn, clock, board, policy=None, server="local"):
    return call_with_retry(
        fn,
        policy or RetryPolicy(),
        sleep=clock.sleep,
        rng=random.Random(3),
        server=server,
        outages=board,
    )


def test_no_board_with_the_setting_unset():
    assert RetryConfig().outage_wait_s is None
    assert OutageBoard.from_config(RetryConfig()) is None
    board = OutageBoard.from_config(RetryConfig(outage_wait_s=900))
    assert board is not None and board.wait_s == 900 and board.current() is None


@pytest.mark.parametrize("bad", [0, -1])
def test_a_wait_of_nothing_is_a_configuration_error(bad):
    with pytest.raises(ValidationError):
        RetryConfig(outage_wait_s=bad)


async def test_an_outage_is_waited_out_with_a_capped_backoff():
    clock = _Clock()
    board = _board(clock, 900)

    async def fn():
        if clock.t < 1000 + 400:
            raise _down()
        return "ok"

    assert await _retry(fn, clock, board) == "ok"
    assert len(clock.slept) > 4 and max(clock.slept) <= 60
    assert all(s >= 30 for s in clock.slept[6:])  # half of max_delay_s at least
    assert board.current() is None


async def test_the_wait_ends_when_its_time_is_spent():
    clock = _Clock()
    board = _board(clock, 300)
    at = []

    async def fn():
        at.append(clock.t - 1000)
        raise _down(f"refused {len(at)}")

    with pytest.raises(TransientBackendError) as failed:
        await _retry(fn, clock, board)
    assert at[-1] == pytest.approx(300)  # one last attempt when the time is up, none after
    assert str(failed.value) == f"refused {len(at)}"
    assert board.current() is None  # the call gave up, so nothing waits


async def test_a_wait_shorter_than_the_attempts_keeps_all_of_them():
    clock = _Clock()
    calls = []

    async def fn():
        calls.append(1)
        raise _down()

    with pytest.raises(TransientBackendError):
        await _retry(fn, clock, _board(clock, 0.5))
    assert len(calls) == 4


async def test_retry_after_sets_the_next_wait_capped_by_the_setting():
    clock = _Clock()
    asked = iter([45.0, 0.0, 86400.0])

    async def fn():
        if (seconds := next(asked, None)) is None:
            return "ok"
        raise _down(retry_after_s=seconds)

    assert await _retry(fn, clock, _board(clock, 100)) == "ok"
    assert clock.slept == [45.0, 0.0, 55.0]  # the day it asked for is cut to the time left


async def test_a_server_that_always_says_now_is_not_asked_in_a_tight_loop():
    clock = _Clock()

    async def fn():
        raise _down(retry_after_s=0.0)

    policy = RetryPolicy(max_attempts=2, base_delay_s=0, max_delay_s=0)
    with pytest.raises(TransientBackendError):
        await _retry(fn, clock, _board(clock, 10), policy)
    assert clock.slept == [0.0, *[1.0] * 10]


async def test_without_the_setting_retry_after_changes_nothing():
    clock = _Clock()

    async def fn():
        raise _down(retry_after_s=45.0)

    with pytest.raises(TransientBackendError):
        await _retry(fn, clock, None)
    assert len(clock.slept) == 3 and sum(clock.slept) <= 14


async def test_a_permanent_error_during_an_outage_ends_it_at_once():
    clock = _Clock()
    board = _board(clock, 900)
    errors = iter([_down(), PermanentBackendError("401")])

    async def fn():
        raise next(errors)

    with pytest.raises(PermanentBackendError):
        await _retry(fn, clock, board)
    assert len(clock.slept) == 1 and board.current() is None


async def test_a_reply_that_breaks_off_is_not_an_outage():
    """Its server is there: `max_attempts` counts those alone, whatever came before."""
    clock = _Clock()
    board = _board(clock, 900)
    errors = [_down() for _ in range(6)] + [TransientBackendError("cut") for _ in range(9)]
    seen = []

    async def fn():
        seen.append(board.current())
        raise errors[len(seen) - 1]

    with pytest.raises(TransientBackendError, match="cut"):
        await _retry(fn, clock, board)
    assert len(seen) == 6 + 4
    assert seen[1] is not None and seen[7] is None  # the wait was over with the first cut reply


async def test_the_board_names_the_server_and_when_it_first_failed():
    clock = _Clock()
    board = _board(clock, 900)
    seen = []

    async def fn():
        seen.append(board.current())
        if len(seen) < 4:
            raise _down()
        return "ok"

    await _retry(fn, clock, board)
    assert seen[0] is None
    assert seen[1:] == [ModelWait(server="local", since=START)] * 3


async def test_a_second_call_does_not_start_the_wait_over():
    """A stage's own retry, or the next stage: the time since the server first failed counts."""
    clock = _Clock()
    board = _board(clock, 120)

    async def fn():
        raise _down()

    for _ in range(2):
        with pytest.raises(TransientBackendError):
            await _retry(fn, clock, board)
    assert clock.t - 1000 <= 120 + 14


async def test_a_reply_to_another_call_does_not_stretch_this_ones_wait():
    """A request the server always fails, among others it answers, ends when its own time is up."""
    clock = _Clock()
    board = _board(clock, 200)

    async def fine():
        return "ok"

    async def fn():
        await _retry(fine, clock, board)  # clears the outage each time
        raise _down("HTTP 500")

    with pytest.raises(TransientBackendError):
        await _retry(fn, clock, board)
    assert clock.t - 1000 == pytest.approx(200)
    assert board.current() is None


async def test_a_call_still_waiting_is_shown_after_another_one_was_answered():
    """A busy server's Retry-After can hold one call for minutes while it answers the others: the
    run still waits for it, and only a wait that is shown is ended by a cancel."""
    clock = _Clock()
    board = _board(clock, 900)
    calls, seen = [], []

    async def fine():
        return "ok"

    async def sleep(seconds: float) -> None:
        await _retry(fine, clock, board)
        seen.append(board.current())
        await clock.sleep(seconds)

    async def fn():
        calls.append(1)
        if len(calls) == 1:
            raise _down("HTTP 429", retry_after_s=600)
        return "ok"

    await call_with_retry(fn, RetryPolicy(), sleep=sleep, server="local", outages=board)
    assert seen == [ModelWait(server="local", since=START)]
    assert clock.slept == [600] and board.current() is None


async def test_the_longest_outage_is_the_one_shown():
    clock = _Clock()
    board = _board(clock, 900)
    board.failed("idle")  # down, but no call waits for it
    seen = []

    async def inner():
        seen.append(board.current())
        if len(seen) < 3:
            raise _down()
        return "ok"

    async def outer():
        if not seen:
            seen.append(None)
            raise _down()
        await _retry(inner, clock, board, server="second")
        return "ok"

    await _retry(outer, clock, board, server="first")
    assert [w and w.server for w in seen] == [None, "first", "first"]
    assert board.current() is None
