"""Where the API parses uploads (CRL-295): a few threads of its own, not the event loop's default
executor, which every other `asyncio.to_thread` call shares (report renders, the pack list, an
upload's sha256). A parse can hold its thread for minutes while OCR reads a scan, so on the shared
threads a handful of uploads left the review screen waiting behind them with no error."""

import asyncio
import contextvars
import functools
import logging
import math
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

log = logging.getLogger("corelata.ingest")


class ParsersBusyError(Exception):
    """No thread came free for an upload within `api.parse_wait_s` (HTTP 503)."""

    def __init__(self, retry_after_s: int) -> None:
        super().__init__("the server is busy reading other files; try again in a minute")
        self.retry_after_s = retry_after_s


class ParsePool:
    """At most `slots` parses at once (None: one per CPU). The next ones wait their turn, first
    come first served, and one that has not started after `wait_s` is refused."""

    def __init__(self, slots: int | None, wait_s: float) -> None:
        self.slots = slots or os.process_cpu_count() or 1
        self._wait_s = wait_s
        self._threads = ThreadPoolExecutor(self.slots, thread_name_prefix="parse")

    async def run[T](self, fn: Callable[..., T], *args: Any) -> T:
        """`fn(*args)` in one of the pool's threads, as `asyncio.to_thread` would. A parse that
        has started runs to its end and keeps its slot until then, even when its caller is
        cancelled: a thread cannot be stopped."""
        call = functools.partial(contextvars.copy_context().run, fn, *args)
        job = self._threads.submit(call)
        result = asyncio.wrap_future(job)
        try:
            await asyncio.wait({result}, timeout=self._wait_s)
        except asyncio.CancelledError:
            job.cancel()  # still waiting: give up its place
            result.cancel()  # already reading: nobody will ask how it ended
            raise
        if job.cancel():  # false once it has started
            log.warning("an upload was refused: all %d parse slots stayed busy", self.slots)
            raise ParsersBusyError(math.ceil(self._wait_s))
        return await result

    def close(self) -> None:
        """Refuse what has not started; the parses running end by themselves."""
        self._threads.shutdown(wait=False, cancel_futures=True)
