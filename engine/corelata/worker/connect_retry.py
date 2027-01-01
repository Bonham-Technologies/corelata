"""One more try at a database connection that timed out (CRL-313), for the hosted demo's cron. A
step is tried again only while nothing of it can have happened yet; everything else is left to the
cron's next run, five minutes later."""

import asyncio
import random
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.errors import ConnectionTimeout
from psycopg_pool import PoolTimeout

ATTEMPTS = 2
DEADLINE_S = 75.0  # one step: its attempts, what they do and the wait between them

Phase = Callable[[str], AbstractContextManager[Any]]
Opened = Callable[[], None]


def _chain(error: BaseException, *links: str) -> Iterator[BaseException]:
    """`error` and every exception that these attributes lead to from it."""
    seen: set[int] = set()
    waiting: list[Any] = [error]
    while waiting:
        e = waiting.pop()
        if isinstance(e, BaseException) and id(e) not in seen:
            seen.add(id(e))
            yield e
            waiting += [getattr(e, link, None) for link in links]


def timed_out(error: BaseException, *, starting: bool = True) -> bool:
    """Whether `error` says only that no connection could be made in time: it is such a timeout,
    or was raised from one (SQLAlchemy keeps the driver's error as `orig`). A driver error of any
    other class in the chain, even one only being handled, may be a cause that lasts, such as a
    wrong password or a refused connection, and rules a second try out. The pool's own timeout
    counts only while the pool is `starting`."""
    transient = (ConnectionTimeout, PoolTimeout) if starting else (ConnectionTimeout,)
    if not any(isinstance(e, transient) for e in _chain(error, "orig", "__cause__")):
        return False
    chain = _chain(error, "orig", "__cause__", "__context__")
    return all(isinstance(e, transient) for e in chain if isinstance(e, psycopg.Error))


@dataclass(frozen=True)
class ConnectRetry:
    """At most `ATTEMPTS` tries at a step, `delay()` seconds apart, within `deadline_s` of its
    start by `clock`. The clock, the delay and the sleep are for the tests."""

    deadline_s: float = DEADLINE_S
    delay: Callable[[], float] = lambda: random.uniform(1, 4)
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep

    async def run[T](
        self,
        phase: Phase,
        name: str,
        step: Callable[[Opened], Awaitable[T]],
        *,
        read_only: bool = False,
    ) -> T:
        """`step`'s answer. It makes its own connection, says so by calling what it is given, and
        only then sends its first statement; it closes what it opened, however it ends. (SQLAlchemy
        reads three settings on a new connection before it hands it over; those can't raise a
        `ConnectionTimeout`.) Once it has said so it is not tried again, whatever went wrong,
        unless it is `read_only`. Each try runs inside `phase(name)` and is cancelled at the
        deadline, as a `TimeoutError`."""
        ends = self.clock() + self.deadline_s
        attempt = 1
        while True:
            opened = False

            def on_opened() -> None:
                nonlocal opened
                opened = True

            try:
                with phase(name):
                    async with asyncio.timeout(ends - self.clock()):
                        return await step(on_opened)
            except Exception as e:
                again = (
                    attempt < ATTEMPTS
                    and (read_only or not opened)
                    and timed_out(e, starting=not opened)
                )
                wait = self.delay() if again else 0.0
                if not again or ends - self.clock() <= wait:
                    raise
                failed = e
            await self.sleep(wait)
            if self.clock() >= ends:
                raise failed
            attempt += 1
