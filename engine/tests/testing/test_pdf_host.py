"""The `pdf` tests skip on a host without the PDF libraries and stop the run under CI (CRL-224)."""

import pytest

from corelata.render import pdf
from corelata.render.docx import RenderError
from corelata.testing import pdf_host

TESTS = """
import pytest

@pytest.mark.pdf
def test_renders_a_pdf():
    pass

def test_renders_nothing():
    pass
"""

CONFTEST = 'pytest_plugins = ["corelata.testing.pdf_host"]\n'
INI = "[pytest]\nasyncio_default_fixture_loop_scope = function\nfilterwarnings = error\n"


@pytest.fixture
def suite(pytester: pytest.Pytester) -> pytest.Pytester:
    pytester.makeini(INI)
    pytester.makeconftest(CONFTEST)
    pytester.makepyfile(TESTS)
    return pytester


@pytest.fixture
def no_subsetter(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing():  # noqa: ANN202 - stands in for pdf._weasy
        raise RenderError("the PDF export needs HarfBuzz's font subsetter (libharfbuzz-subset0)")

    monkeypatch.setattr(pdf, "_weasy", missing)


def test_pdf_libraries_problem_names_what_is_missing(no_subsetter: None) -> None:
    assert "libharfbuzz-subset0" in (pdf_host.pdf_libraries_problem() or "")


def test_a_host_with_the_libraries_runs_the_pdf_tests(
    suite: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(pdf, "_weasy", lambda: object())
    suite.runpytest_inprocess().assert_outcomes(passed=2)


@pytest.mark.usefixtures("no_subsetter")
@pytest.mark.parametrize("ci", [None, "", "false", "0"])
def test_without_the_libraries_the_pdf_tests_skip_naming_what_is_missing(
    suite: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, ci: str | None
) -> None:
    if ci is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", ci)
    result = suite.runpytest_inprocess("-rs")
    result.assert_outcomes(passed=1, skipped=1)
    skips = [line for line in result.outlines if line.startswith("SKIPPED")]
    assert len(skips) == 1
    assert "libharfbuzz-subset0" in skips[0]
    assert "CONTRIBUTING.md" in skips[0]
    assert "brew install pango harfbuzz" in skips[0]


@pytest.mark.usefixtures("no_subsetter")
@pytest.mark.parametrize("ci", ["true", "1", "TRUE"])
def test_under_ci_the_pdf_tests_never_skip(
    suite: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, ci: str
) -> None:
    monkeypatch.setenv("CI", ci)
    result = suite.runpytest_inprocess()
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["*CI must run the PDF tests*libharfbuzz-subset0*"])
    assert not [line for line in result.outlines if "SKIPPED" in line or " skipped" in line]


# The workers are subprocesses, so their conftest takes the libraries away itself.
XDIST_CONFTEST = (
    CONFTEST
    + """
from corelata.render import pdf
from corelata.render.docx import RenderError


def pytest_configure(config):
    if hasattr(config, "workerinput"):

        def missing():
            raise RenderError("the PDF export needs libharfbuzz-subset0")

        pdf._weasy = missing
"""
)


@pytest.mark.usefixtures("no_subsetter")
def test_under_ci_xdist_workers_stop_the_run_naming_what_is_missing(
    suite: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under pytest-xdist (CRL-238) pytest.exit in a worker is an INTERNALERROR that drops the
    reason; the run still stops before any test, with the reason."""
    monkeypatch.setenv("CI", "true")
    suite.makeconftest(XDIST_CONFTEST)
    result = suite.runpytest_inprocess("-n", "2")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*CI must run the PDF tests*libharfbuzz-subset0*"])
    assert "INTERNALERROR" not in result.stdout.str() + result.stderr.str()
    assert " passed" not in result.stdout.str()


@pytest.mark.usefixtures("no_subsetter")
def test_under_ci_a_worker_raises_a_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker branch, in this process so coverage sees it."""
    monkeypatch.setenv("CI", "true")

    class Worker:
        workerinput: dict = {}

    class Item:
        def get_closest_marker(self, name: str) -> object:
            return name == pdf_host.MARKER or None

    with pytest.raises(pytest.UsageError, match="CI must run the PDF tests.*libharfbuzz-subset0"):
        pdf_host.pytest_collection_modifyitems(Worker(), [Item()])  # type: ignore[arg-type]


@pytest.mark.usefixtures("no_subsetter")
def test_a_run_without_pdf_tests_never_checks_the_libraries(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytester.makeini(INI)
    pytester.makeconftest(CONFTEST)
    pytester.makepyfile("def test_plain():\n    pass\n")
    monkeypatch.setenv("CI", "true")
    pytester.runpytest_inprocess().assert_outcomes(passed=1)


@pytest.mark.usefixtures("no_subsetter")
@pytest.mark.parametrize("deselect", [["-m", "not pdf"], ["-k", "nothing"]])
def test_under_ci_a_run_that_deselects_the_pdf_tests_still_runs(
    suite: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, deselect: list[str]
) -> None:
    monkeypatch.setenv("CI", "true")
    suite.runpytest_inprocess(*deselect).assert_outcomes(passed=1, deselected=1)
