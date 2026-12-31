"""Whether work grows in line with its input, without a limit in seconds (CRL-311)."""

import gc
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
    slow runner or coverage tracing, slows both alike. Garbage collection is off while the work
    runs: a full pass costs as much as everything the test process holds, and mostly the larger
    input makes enough objects to start one (CRL-337). A try that misses prints its times, which
    pytest shows when the test fails."""
    for _ in range(TRIES):
        took, limit = _took(large), LINEAR * _took(small) + NOISE
        if took <= limit:
            return True
        print(f"the larger input took {took:.3f} s, over the limit of {limit:.3f} s")
    return False


def _took(work: Callable[[], object]) -> float:
    collecting = gc.isenabled()
    gc.disable()
    try:
        started = time.thread_time()
        work()
        return time.thread_time() - started
    finally:
        if collecting:
            gc.enable()
