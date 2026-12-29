"""HTML render (spec §9): one self-contained file with inline CSS, nothing fetched from anywhere,
safe to open on an air-gapped network. Paragraphs and list items carry data-claim-ids so the
review screen can highlight provenance; the visible superscripts appear only on request.

The stylesheet is `templates/report.css`, and the document's one `<style>` element holds exactly
its text: the web build hashes the same file into the review frame's policy (`style-src
'sha256-…'`, CRL-23), so the report needs no `'unsafe-inline'`. The report has no `style`
attributes.

`lang` is the document language (`format.language`, CRL-172). `for_pdf` is the PDF render's
variant of the same page (`render.pdf`): each source reference number links to its entry in the
sources list, which carries an id; the visible text is the same."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

from corelata.ingest.base import printable
from corelata.render.outline import (
    APPENDIX_TITLE,
    CHALLENGE_TITLE,
    DEGRADATION_TITLE,
    PRODUCTION_TITLE,
    QUOTES_TITLE,
    Bullets,
    Item,
    build_outline,
)
from corelata.schema import Finding, Report, Source
from corelata.schema.challenge import Challenge
from corelata.standards.schema import ResolvedPack

_TEMPLATES = Path(__file__).parent / "templates"
_ENV = Environment(
    loader=FileSystemLoader(_TEMPLATES),
    autoescape=select_autoescape(default=True, default_for_string=True),
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)
# Read as bytes and decoded, not read_text(): newline translation would change the hashed text.
REPORT_CSS = (_TEMPLATES / "report.css").read_bytes().decode("utf-8")


def render_html(
    report: Report,
    pack: ResolvedPack,
    sources: list[Source],
    *,
    with_claim_ids: bool = False,
    open_findings: list[Finding] | None = None,
    production: list[str] | None = None,
    challenge: Challenge | None = None,
    lang: str = "en",
    for_pdf: bool = False,
    annex_items: Callable[[tuple[Item, ...]], tuple[Item, ...]] | None = None,
) -> str:
    """The report's page. `annex_items` rewrites the list of the counter-cases annex (CRL-280): the
    PDF's, whose fonts lack some characters."""
    blocks = build_outline(
        report,
        pack,
        sources,
        open_findings=open_findings,
        production=production,
        challenge=challenge,
    )
    if annex_items is not None:
        blocks = [
            replace(b, items=annex_items(b.items))
            if isinstance(b, Bullets) and b.role == "challenge"
            else b
            for b in blocks
        ]
    return _ENV.get_template("report.html.j2").render(
        title=printable(report.title),
        meta=report.metadata,
        blocks=blocks,
        with_claim_ids=with_claim_ids,
        appendix_titles=(
            QUOTES_TITLE,
            DEGRADATION_TITLE,
            APPENDIX_TITLE,
            PRODUCTION_TITLE,
            CHALLENGE_TITLE,
        ),
        lang=lang,
        pdf=for_pdf,
        css=Markup(REPORT_CSS),  # our own file: not escaped (its quotes must stay quotes)
    )
