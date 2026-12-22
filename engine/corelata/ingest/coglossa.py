"""Coglossa export adapter (spec §5.3). The vendored JSON Schema documents the full export; the
pydantic subset below is what Corelata reads. Unknown fields are ignored, unknown schema
versions are refused."""

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from corelata.ingest.base import MAX_UNITS, IngestError, file_sha256, read_utf8, too_many_units
from corelata.ingest.injection import suspect_meta
from corelata.schema import BlockKind, Source, SourceKind, SourceUnit
from corelata.text import short_line

VENDORED_SCHEMA = Path(__file__).parent / "vendor" / "coglossa-report-1.schema.json"
MAX_MODELS = 20  # model names recorded from one export (CRL-278); the rest are counted


class CoglossaExportError(IngestError):
    pass


class _Loose(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Flag(_Loose):
    code: str


class _Score(_Loose):
    reliability: str = "unscored"


class _Span(_Loose):
    id: str
    text: str
    agreement: str
    chosen_from: str
    score: _Score = Field(default_factory=_Score)
    flags: list[_Flag] = Field(default_factory=list)


class _Glossary(_Loose):
    term: str
    rendering: str
    locked: bool = False


class _Guide(_Loose):
    summary: str = ""
    style_guide: str = ""
    glossary: list[_Glossary] = Field(default_factory=list)


class _Document(_Loose):
    source_path: str
    format: str
    sha256: str


class CoglossaExport(_Loose):
    schema_version: Literal["1"]
    coglossa_version: str
    run_id: str | None = None
    document: _Document
    spans: list[_Span]
    guide: _Guide = Field(default_factory=_Guide)
    # read only for the names of the models (`_models`), so neither can refuse an export
    candidates: Any = None
    config: Any = None


def _models(export: CoglossaExport) -> dict[str, Any]:
    """The provenance's `coglossa_models` (CRL-278): the models that wrote the candidate
    translations, then those of the other roles, each once; empty when the export names none."""
    candidates = export.candidates if isinstance(export.candidates, list) else []
    named = [c.get("model") for c in candidates if isinstance(c, dict)]
    roles = export.config.get("roles") if isinstance(export.config, dict) else None
    named += roles.values() if isinstance(roles, dict) else []
    names = list(dict.fromkeys(n for m in named if isinstance(m, str) and (n := short_line(m))))
    if len(names) > MAX_MODELS:
        names = [*names[:MAX_MODELS], f"and {len(names) - MAX_MODELS} more"]
    return {"coglossa_models": names} if names else {}


def _parse(path: Path) -> CoglossaExport:
    try:
        raw: Any = json.loads(read_utf8(path))
    except json.JSONDecodeError as e:
        raise CoglossaExportError(f"{path.name} is not valid JSON ({e.msg})") from e
    version = raw.get("schema_version") if isinstance(raw, dict) else None
    if version != "1":
        raise CoglossaExportError(
            f"{path.name}: Coglossa export schema_version '{version}' is not supported (want '1')"
        )
    try:
        return CoglossaExport.model_validate(raw)
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        raise CoglossaExportError(f"{path.name}: {where}: {first['msg']}") from e


def load_coglossa_export(source_id: str, path: Path, *, max_units: int = MAX_UNITS) -> list[Source]:
    """`max_units`: `ingest.max_units_per_source` (CRL-177), which the translation and the guide
    are each held to, like any other source."""
    export = _parse(path)
    run_id = export.run_id or "unknown"
    units = [
        SourceUnit(
            id=f"u{i}",
            text=span.text,
            locator=f"coglossa:{run_id}/span:{span.id}",
            kind=BlockKind.PARAGRAPH,
            meta={
                "reliability": span.score.reliability,
                "agreement": span.agreement,
                "chosen_from": span.chosen_from,
                "flags": [f.code for f in span.flags],
            }
            | suspect_meta(span.text),
        )
        for i, span in enumerate(export.spans, start=1)
        if span.text.strip()
    ]
    if not units:
        raise CoglossaExportError(f"{path.name} contains no usable text (no spans)")
    if len(units) > max_units:
        raise too_many_units(path.name, max_units)
    sha = file_sha256(path)
    made_by = {"coglossa_version": export.coglossa_version, **_models(export)}
    main = Source(
        id=source_id,
        kind=SourceKind.COGLOSSA_EXPORT,
        name=path.name,
        format="coglossa",
        sha256=sha,
        provenance={
            "coglossa_run_id": run_id,
            **made_by,
            "document": export.document.model_dump(),
        },
        units=units,
    )
    guide_texts: list[tuple[str, dict[str, Any]]] = []
    if export.guide.summary.strip():
        guide_texts.append((export.guide.summary, {"part": "summary"}))
    if export.guide.style_guide.strip():
        guide_texts.append((export.guide.style_guide, {"part": "style_guide"}))
    guide_texts += [
        (f"{g.term} -> {g.rendering}", {"locked": g.locked}) for g in export.guide.glossary
    ]
    if not guide_texts:
        return [main]
    if len(guide_texts) > max_units:
        raise too_many_units(path.name, max_units)
    guide = Source(
        id=f"{source_id}-guide",
        kind=SourceKind.COGLOSSA_EXPORT,
        name=f"{path.name} (translation guide)",
        format="coglossa-guide",
        sha256=sha,
        provenance={"coglossa_run_id": run_id, "part": "guide", **made_by},
        units=[
            SourceUnit(
                id=f"u{i}",
                text=text,
                locator=f"coglossa:{run_id}/guide:{i}",
                kind=BlockKind.PARAGRAPH,
                meta=meta | suspect_meta(text),
            )
            for i, (text, meta) in enumerate(guide_texts, start=1)
        ],
    )
    return [main, guide]
