import re
from pathlib import Path

import pytest

from corelata.ingest import registry
from corelata.ingest.base import IngestError, UnsupportedFormatError
from corelata.schema import SourceDocument


def test_dispatches_by_extension_case_insensitively(tmp_path):
    path = tmp_path / "A.TXT"
    path.write_text("Hello.", encoding="utf-8")
    assert registry.ingest_file(path).format == "txt"


def test_unsupported_extension(tmp_path):
    path = tmp_path / "scan.odt"
    path.write_bytes(b"x")
    with pytest.raises(UnsupportedFormatError, match=r"unsupported file type '\.odt'"):
        registry.ingest_file(path)


def test_missing_file(tmp_path):
    with pytest.raises(IngestError, match="not found"):
        registry.ingest_file(tmp_path / "nope.txt")


def test_document_without_text_is_rejected(tmp_path):
    path = tmp_path / "breaks.txt"
    path.write_text("* * *\n\n---\n", encoding="utf-8")
    with pytest.raises(IngestError, match="no usable text"):
        registry.ingest_file(path)


def test_plugin_ingestors(tmp_path, monkeypatch):
    class OdtIngestor:
        format = "odt"
        extensions = (".odt",)

        def ingest(self, path):
            return SourceDocument(source_path=str(path), format="odt", sha256="0", blocks=[])

    class EP:
        name = "odt"

        def load(self):
            return OdtIngestor

    monkeypatch.setattr(registry, "entry_points", lambda group: [EP()])
    path = tmp_path / "x.odt"
    path.write_bytes(b"")
    with pytest.raises(IngestError, match="no usable text"):
        registry.ingest_file(path)


def test_unreadable_file_is_ingest_error(tmp_path, monkeypatch):
    path = tmp_path / "locked.txt"
    path.write_text("Hello.", encoding="utf-8")

    def deny(self):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "read_bytes", deny)
    with pytest.raises(IngestError, match="cannot be read: Permission denied") as exc_info:
        registry.ingest_file(path)
    assert isinstance(exc_info.value.__cause__, PermissionError)


def test_nul_characters_are_removed_from_text_files(tmp_path):
    path = tmp_path / "nul.txt"
    path.write_text("Le chat\x00 dort.\n\n\x00\n\nIl pleut.", encoding="utf-8")
    doc = registry.ingest_file(path)
    assert [b.text for b in doc.blocks] == ["Le chat dort.", "Il pleut."]


def test_control_characters_are_cleaned_from_every_block(tmp_path):
    path = tmp_path / "controls.txt"
    path.write_text("Le chat\x0cdort.\x01\n\nIl\x0bpleut.\x1f", encoding="utf-8")
    doc = registry.ingest_file(path)
    assert [b.text for b in doc.blocks] == ["Le chat\ndort.", "Il\npleut."]


def test_nul_characters_are_removed_from_plugin_ingestor_blocks(tmp_path, monkeypatch):
    from corelata.ingest.base import make_blocks
    from corelata.schema import BlockKind

    class OdtIngestor:
        format = "odt"
        extensions = (".odt",)

        def ingest(self, path):
            blocks = make_blocks(str(path), [(BlockKind.PARAGRAPH, "Bon\x00jour\x0c.", None)])
            return SourceDocument(source_path=str(path), format="odt", sha256="0", blocks=blocks)

    class EP:
        name = "odt"

        def load(self):
            return OdtIngestor

    monkeypatch.setattr(registry, "entry_points", lambda group: [EP()])
    path = tmp_path / "x.odt"
    path.write_bytes(b"")
    assert [b.text for b in registry.ingest_file(path).blocks] == ["Bonjour\n."]


def _broken_ingestor(monkeypatch, error):
    class Broken:
        format = "odt"
        extensions = (".odt",)

        def ingest(self, path):
            raise error(path) if callable(error) else error

    monkeypatch.setattr(registry, "available_ingestors", lambda ocr=None, **_: [Broken()])


def test_any_other_ingestor_exception_becomes_an_ingest_error(tmp_path, monkeypatch):
    _broken_ingestor(monkeypatch, ValueError("bad header"))
    path = tmp_path / "scan.odt"
    path.write_bytes(b"x")
    message = r"^scan\.odt could not be read \(ValueError: bad header\)$"
    with pytest.raises(IngestError, match=message):
        registry.ingest_file(path)


def test_an_ingestor_exception_without_a_message_names_its_type(tmp_path, monkeypatch):
    _broken_ingestor(monkeypatch, KeyError())
    path = tmp_path / "scan.odt"
    path.write_bytes(b"x")
    with pytest.raises(IngestError, match=r"^scan\.odt could not be read \(KeyError\)$"):
        registry.ingest_file(path)


def test_an_ingestor_exception_never_names_the_servers_path(tmp_path, monkeypatch):
    _broken_ingestor(monkeypatch, lambda path: ValueError(f"cannot identify file '{path}'"))
    path = tmp_path / "scan.odt"
    path.write_bytes(b"x")
    with pytest.raises(IngestError) as caught:
        registry.ingest_file(path)
    assert str(tmp_path) not in str(caught.value)
    assert "cannot identify file 'scan.odt'" in str(caught.value)


def test_memory_error_from_an_ingestor_is_not_blamed_on_the_file(tmp_path, monkeypatch):
    _broken_ingestor(monkeypatch, MemoryError())
    path = tmp_path / "scan.odt"
    path.write_bytes(b"x")
    with pytest.raises(MemoryError):
        registry.ingest_file(path)


def test_the_web_upload_picker_accepts_exactly_the_built_in_extensions(monkeypatch):
    """CRL-109: the browser's ACCEPTED list is pinned to the registry, so neither drifts."""
    monkeypatch.setattr(registry, "entry_points", lambda group: [])  # built-ins only
    built_in = {e for i in registry.available_ingestors() for e in i.extensions}
    page = Path(__file__).parents[3] / "web" / "src" / "pages" / "new" / "AddSources.tsx"
    found = re.search(r"export const ACCEPTED = \[([^\]]*)\];", page.read_text(encoding="utf-8"))
    assert found, f"ACCEPTED not found in {page}"
    accepted = re.findall(r'"([^"]+)"', found.group(1))
    assert len(accepted) == len(set(accepted))
    assert set(accepted) == built_in


def _source_formats_table_rows(guide: str) -> list[str]:
    """The data rows of the operator guide's "### Source formats" table: the first pipe table
    under that heading, before the next heading."""
    section = guide.split("\n### Source formats\n", 1)[1]
    section = re.split(r"^#{1,6} ", section, maxsplit=1, flags=re.MULTILINE)[0]
    rows: list[str] = []
    for line in section.splitlines():
        if line.startswith("|"):
            rows.append(line)
        elif rows:
            break  # the table has ended
    assert len(rows) > 2, "no table under ### Source formats"
    assert re.fullmatch(r"\|(?: -+ \|)+", rows[1]), f"not a table header: {rows[:2]}"
    return rows[2:]


def test_the_operator_guide_lists_every_built_in_extension(monkeypatch):
    """CRL-294: the guide's "Source formats" table names every extension the registry reads, so
    a new format is documented when it lands."""
    monkeypatch.setattr(registry, "entry_points", lambda group: [])  # built-ins only
    built_in = {e for i in registry.available_ingestors() for e in i.extensions}
    guide = Path(__file__).parents[3] / "docs" / "operator-guide.md"
    rows = _source_formats_table_rows(guide.read_text(encoding="utf-8"))
    listed = {ext for row in rows for ext in re.findall(r"`(\.[a-z0-9]+)`", row.split("|")[1])}
    assert sorted(built_in - listed) == []
    assert sorted(listed - built_in) == []


LEGACY_SAVE_AS = {
    ".xls": ".xlsx",
    ".xlsm": ".xlsx",
    ".doc": ".docx",
    ".rtf": ".docx",
    ".ppt": ".pptx",
    ".pptm": ".pptx",
}


@pytest.mark.parametrize(("ext", "target"), sorted(LEGACY_SAVE_AS.items()))
def test_a_legacy_office_extension_names_the_format_to_save_as(tmp_path, monkeypatch, ext, target):
    """CRL-185: a refused legacy Office file says what to save it as, in the engine (the API's
    422 and the CLI) and in the web upload picker, from one table both sides pin."""
    monkeypatch.setattr(registry, "entry_points", lambda group: [])  # built-ins only
    built_in = {e for i in registry.available_ingestors() for e in i.extensions}
    assert registry.SAVE_AS == LEGACY_SAVE_AS
    assert target in built_in and ext not in built_in
    path = tmp_path / f"Report{ext.upper()}"
    path.write_bytes(b"x")
    message = rf"^unsupported file type '\{ext}'; save it as \{target} and try again$"
    with pytest.raises(UnsupportedFormatError, match=message):
        registry.ingest_file(path)
    page = Path(__file__).parents[3] / "web" / "src" / "pages" / "new" / "AddSources.tsx"
    text = page.read_text(encoding="utf-8")
    found = re.search(r"^export const SAVE_AS[^=]*= \{([^}]*)\};", text, re.MULTILINE)
    assert found, f"SAVE_AS not found in {page}"
    # only plain pairs: a comment or another form of entry would go unread, so fail on it
    pair = r'"([^"]+)": "([^"]+)"'
    assert re.fullmatch(rf"(?:\s*{pair},?)*\s*", found.group(1)), f"SAVE_AS in {page} not pairs"
    pairs = re.findall(pair, found.group(1))
    assert len(pairs) == len(dict(pairs))
    assert dict(pairs) == LEGACY_SAVE_AS


def test_a_plugin_reader_for_a_legacy_extension_wins_over_the_hint(tmp_path, monkeypatch):
    class RtfIngestor:
        format = "rtf"
        extensions = (".rtf",)

        def ingest(self, path):  # pragma: no cover - never reached: only the check runs
            raise AssertionError

    class EP:
        name = "rtf"

        def load(self):
            return RtfIngestor

    monkeypatch.setattr(registry, "entry_points", lambda group: [EP()])
    registry.check_extension("memo.rtf")


def test_a_source_with_more_units_than_the_cap_is_refused(tmp_path):
    """CRL-177: every format is capped after it is read, a plugin's as well; a break is no unit."""
    path = tmp_path / "long.txt"
    path.write_text("One.\n\nTwo.\n\n* * *\n\nThree.\n", encoding="utf-8")
    assert len(registry.ingest_file(path, max_units=3).blocks) == 4
    path.write_text("One.\n\nTwo.\n\nThree.\n\nFour.\n", encoding="utf-8")
    message = r"long\.txt holds more than 3 units .*; split it into smaller files and retry"
    with pytest.raises(IngestError, match=message):
        registry.ingest_file(path, max_units=3)
    assert len(registry.ingest_file(path).blocks) == 4  # the default cap is far above it
