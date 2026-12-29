"""Whether work grows in line with its input, without a limit in seconds (CRL-311)."""

import time
from collections.abc import Callable

# The larger input is this many times the smaller: linear work takes 8 times as long, quadratic 64.
GROWTH = 8
LINEAR = 20  # at most this many times as long, about halfway on a log scale
NOISE = 0.05  # seconds on top, for a smaller input that is read in next to no time
TRIES = 3


def grows_linearly(small: Callable[[], object], large: Callable[[], object]) -> bool:
    """Whether `large`, the same work as `small` on an input `GROWTH` times the size, takes at
    most `LINEAR` times as long, in one of `TRIES` tries, in this thread's own CPU time. Time
    spent waiting for a busy machine is not counted, and what slows the CPU itself, such as a
    slow runner or coverage tracing, slows both alike."""
    return any(_took(large) <= LINEAR * _took(small) + NOISE for _ in range(TRIES))


def _took(work: Callable[[], object]) -> float:
    started = time.thread_time()
    work()
    return time.thread_time() - started
