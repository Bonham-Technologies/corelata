"""CRL-311: the check the linear-time tests share tells linear work from quadratic."""

import gc
import re

import pytest

from tests.timing import GROWTH, TRIES, grows_linearly


def _steps(count: int) -> int:
    return sum(range(count))  # in C, so coverage tracing doesn't slow it


def test_linear_work_passes():
    assert grows_linearly(lambda: _steps(500_000), lambda: _steps(GROWTH * 500_000))


def test_quadratic_work_fails_and_says_by_how_much(capsys):
    assert not grows_linearly(lambda: _steps(700**2), lambda: _steps((GROWTH * 700) ** 2))
    missed = capsys.readouterr().out.splitlines()
    assert len(missed) == TRIES
    for line in missed:
        assert re.fullmatch(r"the larger input took [\d.]+ s, over the limit of [\d.]+ s", line)


def test_no_garbage_is_collected_while_the_work_runs():
    """CRL-337: a full pass over a large test process went on the larger input's time alone."""
    collecting: list[bool] = []

    def work() -> None:
        collecting.append(gc.isenabled())

    assert gc.isenabled()
    assert grows_linearly(work, work)
    assert collecting == [False, False]
    assert gc.isenabled()


def test_collection_is_back_on_after_work_that_raises():
    def work() -> None:
        raise RuntimeError("stopped")

    with pytest.raises(RuntimeError, match="stopped"):
        grows_linearly(work, work)
    assert gc.isenabled()


def test_collection_that_was_off_stays_off():
    gc.disable()
    try:
        assert grows_linearly(lambda: None, lambda: None)
        assert not gc.isenabled()
    finally:
        gc.enable()
