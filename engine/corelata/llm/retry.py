"""Exponential backoff with jitter for transient backend failures, and the wait for a model
server that is down (`retry.outage_wait_s`, CRL-314)."""

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from corelata.config import RetryConfig
from corelata.llm.types import BackendError, TransientBackendError
from corelata.schema.progress import ModelWait

log = logging.getLogger("corelata.llm")

# Past `max_attempts` a call never waits less than this, whatever the backoff's settings or the
# server's `Retry-After` say, so a server that is down is not asked in a tight loop.
MIN_OUTAGE_DELAY_S = 1.0
# The backoff doubles at most this often: by then any `max_delay_s` has long capped it.
_MAX_DOUBLINGS = 30


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 4
    base_delay_s: float = 2.0
    max_delay_s: float = 60.0

    @classmethod
    def from_config(cls, cfg: RetryConfig) -> "RetryPolicy":
        return cls(cfg.max_attempts, cfg.base_delay_s, cfg.max_delay_s)

    def delay(self, attempt: int, rng: random.Random) -> float:
        """Delay before retry number `attempt` (1-based): capped exponential, 50–100% jitter."""
        doublings = min(attempt - 1, _MAX_DOUBLINGS)
        return min(self.max_delay_s, self.base_delay_s * 2**doublings) * rng.uniform(0.5, 1.0)


@dataclass(frozen=True)
class _Outage:
    since: datetime
    started: float  # `OutageBoard.clock` when the server first failed


class OutageBoard:
    """Which model servers one run waits for, and since when (CRL-314). Every call of the run
    shares it, so `outage_wait_s` counts from the server's first failure: a stage's retry, a
    parallel call or a later stage does not start the wait over. Any reply from the server ends
    its outage. Used on one event loop only."""

    def __init__(
        self,
        wait_s: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.wait_s = wait_s
        self.clock = clock
        self._now = now
        self._down: dict[str, _Outage] = {}
        self._waits: list[_Wait] = []  # calls that failed and neither succeeded nor gave up yet

    @classmethod
    def from_config(cls, cfg: RetryConfig) -> "OutageBoard | None":
        """None with `outage_wait_s` unset: a call is retried `max_attempts` times and no more."""
        return None if cfg.outage_wait_s is None else cls(cfg.outage_wait_s)

    def failed(self, server: str) -> _Outage:
        """A call to `server` just failed: the outage it belongs to, a new one if it was up."""
        outage = self._down.get(server)
        if outage is None:
            outage = self._down[server] = _Outage(self._now(), self.clock())
            log.warning(
                "model server %s is not answering; waiting up to %g s for it", server, self.wait_s
            )
        return outage

    def answered(self, server: str) -> None:
        outage = self._down.pop(server, None)
        if outage is not None:
            log.info(
                "model server %s answered again after %.0f s",
                server,
                self.clock() - outage.started,
            )

    def current(self) -> ModelWait | None:
        """The server the run waits for now, the longest down when there are several. A call that
        still sleeps counts although the server answered another one since: a busy server's
        `Retry-After` can hold it for minutes, and a cancel must end that too."""
        waits = [(w.outage.started, w.server, w.outage.since) for w in self._waits if w.outage]
        if not waits:
            return None
        _, server, since = min(waits)
        return ModelWait(server=server, since=since)

    def begin(self, wait: "_Wait") -> None:
        self._waits.append(wait)

    def end(self, wait: "_Wait") -> None:
        self._waits.remove(wait)


class _Wait:
    """One call's part in an outage: its deadline is fixed when it first fails."""

    def __init__(self, board: OutageBoard, server: str) -> None:
        self.board = board
        self.server = server
        self.deadline: float | None = None
        self.outage: _Outage | None = None

    def failed(self) -> float:
        """Record a failure; the seconds this call may still wait, 0 or less when none."""
        if self.outage is None:
            self.board.begin(self)
        self.outage = self.board.failed(self.server)  # a new one if it was back in between
        if self.deadline is None:
            self.deadline = self.outage.started + self.board.wait_s
        return self.deadline - self.board.clock()

    def end(self) -> None:
        if self.outage is not None:
            self.board.end(self)
            self.outage = None


def _pause(
    policy: RetryPolicy, attempt: int, rng: random.Random, asked: float | None, left: float
) -> float:
    """The wait before the next attempt during an outage: what the server asked for, else the
    backoff, cut to the time left. With none left (attempts `max_attempts` still allows) it is
    the plain backoff."""
    delay = policy.delay(attempt, rng)
    if left <= 0:
        return delay
    if asked is not None:
        delay = asked
    if attempt >= policy.max_attempts:
        delay = max(delay, MIN_OUTAGE_DELAY_S)
    return min(delay, left)


async def call_with_retry[T](
    fn: Callable[[], Awaitable[T]],
    policy: RetryPolicy,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rng: random.Random | None = None,
    server: str = "",
    outages: OutageBoard | None = None,
) -> T:
    """`fn()`, tried again after a transient failure up to `policy.max_attempts` times. With
    `outages` (CRL-314) a call whose server is down or busy goes on until `outage_wait_s` has
    passed since `server` first failed, with a last attempt then; any other transient failure (a
    reply that broke off) came from a server that is there, and is counted on its own."""
    rng = rng or random.Random()
    if outages is None:
        return await _retry(fn, policy, sleep, rng)
    wait = _Wait(outages, server)
    tried = broken = 0
    try:
        while True:
            try:
                result = await fn()
            except TransientBackendError as e:
                tried += 1
                if e.outage:
                    left = wait.failed()
                    if tried >= policy.max_attempts and left <= 0:
                        raise
                    pause = _pause(policy, tried, rng, e.retry_after_s, left)
                else:
                    outages.answered(server)
                    wait.end()
                    broken += 1
                    if broken >= policy.max_attempts:
                        raise
                    pause = policy.delay(broken, rng)
                await sleep(pause)
            except BackendError:  # refused for good: the server is there
                outages.answered(server)
                raise
            else:
                outages.answered(server)
                return result
    finally:
        wait.end()


async def _retry[T](
    fn: Callable[[], Awaitable[T]],
    policy: RetryPolicy,
    sleep: Callable[[float], Awaitable[None]],
    rng: random.Random,
) -> T:
    attempt = 1
    while True:
        try:
            return await fn()
        except TransientBackendError:
            if attempt >= policy.max_attempts:
                raise
            await sleep(policy.delay(attempt, rng))
            attempt += 1
