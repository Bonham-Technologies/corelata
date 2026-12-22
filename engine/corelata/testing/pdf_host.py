"""A pytest plugin for the tests that render PDFs (CRL-224).

The PDF export loads WeasyPrint's system libraries (Pango and HarfBuzz's font subsetter) on the
first render. A test that renders a PDF carries the `pdf` marker. On a contributor's machine
without the libraries those tests skip, with one reason naming what is missing; under CI the run
stops before any test with that reason (a usage error under pytest-xdist), so the export is never
left untested. CONTRIBUTING.md lists the packages. Both test suites load this plugin from their
conftest.py."""

import contextlib
import io
import os
from collections.abc import Sequence

import pytest

from corelata.render import pdf
from corelata.render.docx import RenderError

MARKER = "pdf"
INSTALL = (
    "install them as CONTRIBUTING.md says (apt: libpango-1.0-0 libpangoft2-1.0-0 "
    "libharfbuzz-subset0; macOS: brew install pango harfbuzz, and on Apple Silicon "
    "DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib)"
)


def pdf_libraries_problem() -> str | None:
    """Why this host can't render a PDF, or None when it can."""
    try:
        # WeasyPrint prints a banner when Pango is missing; the skip reason says it in one line
        with contextlib.redirect_stdout(io.StringIO()):
            pdf._weasy()
    except RenderError as e:
        return str(e)
    return None


def in_ci() -> bool:
    """GitHub Actions and most CI services set CI=true."""
    return os.environ.get("CI", "").strip().lower() not in ("", "0", "false", "no")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", f"{MARKER}: the test renders a PDF (CRL-224)")


# After pytest's own -m and -k deselection, so a run that deselects the `pdf` tests never stops.
@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: Sequence[pytest.Item]) -> None:
    """Skip the `pdf` tests on a host without the libraries; under CI, stop the run instead."""
    marked = [item for item in items if item.get_closest_marker(MARKER)]
    if not marked:
        return
    problem = pdf_libraries_problem()
    if problem is None:
        return
    reason = f"{problem}; {INSTALL}"
    if in_ci():
        message = f"CI must run the PDF tests: {reason}"
        if hasattr(config, "workerinput"):
            # A pytest-xdist worker (CRL-238) can't stop the run with pytest.exit: the controller
            # reports an INTERNALERROR without the reason. A usage error reaches it, message intact.
            raise pytest.UsageError(message)
        pytest.exit(message, returncode=pytest.ExitCode.TESTS_FAILED)
    for item in marked:
        item.add_marker(pytest.mark.skip(reason=reason))
