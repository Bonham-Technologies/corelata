"""How each source was turned into text (CRL-278): OCR, a Coglossa translation or a transcript.
The engine reads it from what ingest recorded (`Source.provenance`) and from what the analyst
stated (`SourceStatement.processing`), never from a model, and shows it to no model."""

from typing import Any

from corelata.ingest.units import ocr_note, ocr_page_count, ocr_picture_count
from corelata.schema import Source, SourceKind
from corelata.text import short_line

TRANSCRIPT_FORMATS = ("vtt", "srt")
GUIDE_FORMAT = "coglossa-guide"
# What ingest records for the processing statement alone: no model reads it
ENGINE_KEYS = ("ocr_engine", "coglossa_models")


def model_provenance(source: Source) -> dict[str, Any]:
    """The source's provenance as the writer reads it: without what only the processing
    statement uses, so the payload is the one sent before CRL-278."""
    drop = (*ENGINE_KEYS, "coglossa_version") if source.format == GUIDE_FORMAT else ENGINE_KEYS
    return {k: v for k, v in source.provenance.items() if k not in drop}


def _names(value: object) -> list[str]:
    """The names in a provenance list; none when it is not one."""
    found = value if isinstance(value, list) else []
    return [name for v in found if isinstance(v, str) and (name := short_line(v))]


def _listed(noun: str, names: list[str]) -> str:
    return f"{noun if len(names) == 1 else noun + 's'} {', '.join(names)}"


def _ocr(source: Source) -> str:
    pages, pictures = ocr_page_count(source), ocr_picture_count(source)
    if not (pages or pictures):
        return ""
    # Tesseract is the only engine there is: a source stored before it was recorded names it
    engine = short_line(str(source.provenance.get("ocr_engine", "Tesseract")))
    languages = _names(source.provenance.get("ocr_languages"))
    read = [_listed("language", languages)] if languages else []
    return ", ".join([ocr_note(pages, pictures), engine, *read])


def _coglossa(source: Source) -> str:
    p = source.provenance
    made = "translation guide written" if source.format == GUIDE_FORMAT else "translated"
    version = short_line(str(p.get("coglossa_version", "(version not recorded)")))
    run_id = short_line(str(p.get("coglossa_run_id", "unknown")))
    models = _names(p.get("coglossa_models"))
    used = _listed("model", models) if models else "models not recorded"
    return f"{made} by Coglossa {version}, Coglossa run {run_id}, {used}"


def names_tool(source: Source) -> bool:
    """Whether the source's processing statement names the tool that made its text. Ingest
    records it for OCR and Coglossa; a transcript's is known only when the analyst states it."""
    return source.format not in TRANSCRIPT_FORMATS or bool(source.stated.processing)


def derived_processing(source: Source) -> str:
    """What the engine itself says of the source's processing; blank for a source read as it
    was written."""
    if source.kind is SourceKind.COGLOSSA_EXPORT:
        return _coglossa(source)
    if source.format in TRANSCRIPT_FORMATS:
        unknown = "" if names_tool(source) else "; how it was transcribed is not recorded"
        return f"transcript{unknown}"
    return _ocr(source)


def processing_statement(source: Source) -> str:
    """The source's processing statement: the engine's own part, then the analyst's."""
    return "; ".join(p for p in (derived_processing(source), source.stated.processing) if p)
