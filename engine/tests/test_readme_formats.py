"""The README names every format Corelata reads and writes (CRL-234): its marked lists must equal
the ingestor registry's extensions and the export formats, so a new format cannot ship unlisted."""

import re
from pathlib import Path

from corelata.exports import REPORT_FORMATS
from corelata.ingest.registry import available_ingestors

README = Path(__file__).parents[2] / "README.md"


def _marked(name: str) -> str:
    text = README.read_text(encoding="utf-8")
    match = re.search(rf"<!-- {name} -->(.*?)<!-- /{name} -->", text, re.S)
    assert match, f"README.md has no <!-- {name} --> ... <!-- /{name} --> list"
    return match.group(1)


def _listed(name: str) -> list[str]:
    return re.findall(r"`([^`]+)`", _marked(name))


def test_readme_lists_exactly_the_extensions_the_registry_reads():
    listed = _listed("source-formats")
    assert len(listed) == len(set(listed)), "a source format is listed twice"
    registry = {e for i in available_ingestors() for e in i.extensions}
    assert set(listed) == registry


def test_readme_lists_exactly_the_export_formats():
    listed = _listed("export-formats")
    assert len(listed) == len(set(listed)), "an export format is listed twice"
    assert set(listed) == set(REPORT_FORMATS)
