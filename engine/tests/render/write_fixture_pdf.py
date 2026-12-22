"""Write the PDF fixture veraPDF validates (`make pdf-validate`, CRL-172): a report of several
pages with source references, an open finding, a production statement, the counter-cases
annex (CRL-280) and claim ids, and the symbols the two subset fonts draw in regular and bold
text, with a Word bullet (CRL-209).

    cd engine && uv run python -m tests.render.write_fixture_pdf OUT.pdf"""

import sys
from pathlib import Path

from corelata.render.pdf import render_pdf
from corelata.schema import Quote
from corelata.schema.challenge import Challenge, JudgmentChallenge
from tests.render.fixtures import PACK, SOURCES, make_finding
from tests.render.test_pdf import long_report, symbol_section

CHALLENGE = Challenge(
    model="synthetic",
    judgments=[
        JudgmentChallenge(
            key_judgment=1,
            judgment="Capacity grew.",
            counter_case="The growth is one source's figure.",
            quotes=[Quote(ref="src1/u1", text="Grew 40 percent.")],
        ),
        JudgmentChallenge(key_judgment=2, judgment="Growth goes on.", counter_case=""),
    ],
)


def main(out: str) -> None:
    fmt = PACK.format.model_copy(update={"author": "Corelata CI", "subject": "PDF fixture"})
    report = long_report()
    report = report.model_copy(update={"analysis": [*report.analysis, symbol_section()]})
    data = render_pdf(
        report,
        PACK.model_copy(update={"format": fmt}),
        SOURCES,
        with_claim_ids=True,
        open_findings=[make_finding()],
        production=["Models: writer synthetic.", "Review: 0 of 1 claim checked."],
        challenge=CHALLENGE,
    )
    Path(out).write_bytes(data)


if __name__ == "__main__":
    main(sys.argv[1])
