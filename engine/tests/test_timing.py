"""CRL-311: the check the linear-time tests share tells linear work from quadratic."""

from tests.timing import GROWTH, grows_linearly


def _steps(count: int) -> int:
    return sum(range(count))  # in C, so coverage tracing doesn't slow it


def test_linear_work_passes():
    assert grows_linearly(lambda: _steps(500_000), lambda: _steps(GROWTH * 500_000))


def test_quadratic_work_fails():
    assert not grows_linearly(lambda: _steps(700**2), lambda: _steps((GROWTH * 700) ** 2))
