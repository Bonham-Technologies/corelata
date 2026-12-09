"""Write the PDF fixture veraPDF validates (`make pdf-validate`, CRL-172): a report of several
pages with source references, an open finding, a production statement and claim ids.

    cd engine && uv run python -m tests.render.write_fixture_pdf OUT.pdf"""

import sys
from pathlib import Path

from corelata.render.pdf import render_pdf
from tests.render.fixtures import PACK, SOURCES, make_finding
from tests.render.test_pdf import long_report


def main(out: str) -> None:
    fmt = PACK.format.model_copy(update={"author": "Corelata CI", "subject": "PDF fixture"})
    data = render_pdf(
        long_report(),
        PACK.model_copy(update={"format": fmt}),
        SOURCES,
        with_claim_ids=True,
        open_findings=[make_finding()],
        production=["Models: writer synthetic.", "Review: 0 of 1 claim checked."],
    )
    Path(out).write_bytes(data)


if __name__ == "__main__":
    main(sys.argv[1])
