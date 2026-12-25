"""Spec §10.1 report and trace views. The report is served from the worker's stored export
(spec §8.4 invariant 5) unless claim ids are requested, which re-renders from the stored record
once per run and format (CRL-9); every byte here comes from the database and storage, never from
a model."""

import asyncio
import tempfile
import uuid
from pathlib import Path as FilePath
from typing import Annotated, Literal

from corelata import service
from corelata.exports import DOCUMENT_FORMATS, export_failure, format_failure, render_report
from corelata.schema import Finding, RunRecord, RunState
from corelata.schema.context import PassageContext
from corelata.schema.coverage import SourcePassages
from corelata.service import InvalidRunStateError
from corelata.standards.schema import ResolvedPack
from corelata.store.runs import NotFoundError
from corelata.trace import ClaimProvenance, RunTrace
from fastapi import APIRouter, Path, Query, Response

from corelata_api.access import ReadableRun
from corelata_api.audit import AuditNote
from corelata_api.context import ApiContext, Ctx
from corelata_api.headers import REPORT_CSP, REPORT_FRAME_OPTIONS
from corelata_api.uploads import content_disposition

router = APIRouter(tags=["reports"])

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MEDIA = {
    "json": "application/json",
    "md": "text/markdown; charset=utf-8",
    "html": "text/html; charset=utf-8",
    "docx": DOCX,
    "pdf": "application/pdf",  # PDF/UA-1 and PDF/A-2a (CRL-172)
    "csv": "text/csv; charset=utf-8",  # a check run's findings sheet (CRL-94)
}
Format = Literal["json", "md", "html", "docx", "pdf"]
ExportName = Literal[
    "trace.json",
    "gate.json",
    "report.json",
    "report.md",
    "report.html",
    "report.docx",
    "report.pdf",
    "findings.csv",
]


def _file(content: bytes, *, media: str, filename: str, attachment: bool) -> Response:
    headers = {"Content-Disposition": content_disposition(filename, inline=not attachment)}
    if media == MEDIA["html"]:
        headers["Content-Security-Policy"] = REPORT_CSP  # CRL-68
        headers["X-Frame-Options"] = REPORT_FRAME_OPTIONS  # CRL-131
    return Response(content=content, media_type=media, headers=headers)


async def _record_with_report(ctx: ApiContext, run_id: uuid.UUID) -> RunRecord:
    """The record a re-render reads, without the model calls' stored request and response: no
    report format renders them, and "How this report was produced" reads only each call's role,
    model and outcome (CRL-156); nor the `rendering` output's coverage lists, which no format
    renders (CRL-219)."""
    record = await service.get_run_record(ctx.db, run_id, with_io=False, with_coverage=False)
    if record.report is None:
        raise InvalidRunStateError(f"run {run_id} has no report (state {record.state.value})")
    return record


def _render(record: RunRecord, fmt: str, *, with_claim_ids: bool, reference: bytes | None) -> bytes:
    """One export from the stored record, off the event loop; the DOCX reads the run's stored
    reference document from a temporary file."""
    pack = ResolvedPack.model_validate(record.pack_snapshot)
    with tempfile.TemporaryDirectory() as tmp:
        path: FilePath | None = None
        if fmt == "docx" and reference is not None:
            path = FilePath(tmp) / "reference.docx"
            path.write_bytes(reference)
        out = render_report(
            record,
            pack,
            fmt,
            with_claim_ids=with_claim_ids,
            document_claim_ids=with_claim_ids,
            docx_reference=path,
        )
    return out if isinstance(out, bytes) else out.encode("utf-8")


def _cache_key(fmt: str, *, with_claim_ids: bool, marks: int) -> str:
    """The render cache's key within a run: the format alone for the claim-ids render (R-M9-5),
    and the review marks counted when "How this report was produced" counts them (CRL-139):
    marks are only ever added, so the count changes whenever the section would, and the cache
    drops a render's older `@<marks>` versions when it stores a newer one (CRL-156). The plain
    render of a format the worker never stored (the PDF of a run from before CRL-172) is
    `<format>-plain`."""
    if not marks:
        return fmt if with_claim_ids else f"{fmt}-plain"
    return f"{fmt}{'+ids' if with_claim_ids else ''}@{marks}"


async def _re_render(
    ctx: ApiContext, run_id: uuid.UUID, fmt: str, *, with_claim_ids: bool = True, marks: int = 0
) -> bytes:
    """The re-render, once per (run, format, marks) for the life of the process (R-M9-5): the
    record is loaded only here, and only on a miss."""
    key = _cache_key(fmt, with_claim_ids=with_claim_ids, marks=marks)
    cached = ctx.renders.get(str(run_id), key)
    if cached is not None:
        return cached
    record = await _record_with_report(ctx, run_id)
    reference = None
    if fmt == "docx":
        reference = await service.reference_document(ctx.db, ctx.storage, run_id)
    try:
        content = await asyncio.to_thread(
            _render, record, fmt, with_claim_ids=with_claim_ids, reference=reference
        )
    except Exception as e:
        if fmt not in DOCUMENT_FORMATS:
            raise
        raise InvalidRunStateError(export_failure(fmt, e)) from e
    ctx.renders.put(str(run_id), key, content)
    return content


@router.get(
    "/runs/{run_id}/report",
    response_class=Response,
    responses={200: {"content": {MEDIA[f]: {} for f in ("json", "md", "html", "docx", "pdf")}}},
)
async def get_report(
    run_id: ReadableRun,
    ctx: Ctx,
    audit: AuditNote,
    format: Format = "html",
    with_claim_ids: bool = False,
    download: bool = False,
) -> Response:
    """The delivered report. Without claim ids: the worker's stored file, byte for byte (404 if
    none is stored). With them: re-rendered from the stored record (spec §9), as is a report whose
    profile's "How this report was produced" counts review marks made since (CRL-139). A run that
    completed before the PDF export existed has its PDF rendered from the stored record, once
    (CRL-172). 409 while the run has no report, or when the requested format's export failed (a
    failed PDF never blocks the DOCX, nor the reverse)."""
    attachment = download or format in DOCUMENT_FORMATS
    # the access audit tells a download, by format, from a view (CRL-216)
    audit.update(action="report.download" if attachment else "report.view", format=format)
    progress = await service.run_progress(ctx.db, run_id)  # an unknown run is a plain 404
    if progress.state is not RunState.COMPLETED:
        raise InvalidRunStateError(f"run {run_id} has no report (state {progress.state.value})")
    if format in DOCUMENT_FORMATS and (failed := format_failure(progress.export_error, format)):
        raise InvalidRunStateError(failed)
    # CRL-139: a profile's "How this report was produced" counts the review marks, which come
    # after the worker stored the renders; with any, the report is re-rendered.
    marks = await service.production_marks(ctx.db, run_id)
    if with_claim_ids or marks:
        content = await _re_render(ctx, run_id, format, with_claim_ids=with_claim_ids, marks=marks)
    else:
        stored = await service.stored_export(ctx.db, ctx.storage, run_id, f"report.{format}")
        if stored is None and format == "pdf":  # a run from before CRL-172
            stored = await _re_render(ctx, run_id, format, with_claim_ids=False)
        if stored is None:
            raise NotFoundError(f"run {run_id} has no stored export report.{format}")
        content = stored
    return _file(
        content,
        media=MEDIA[format],
        filename=f"report-{str(run_id)[:8]}.{format}",
        attachment=attachment,
    )


@router.get(
    "/runs/{run_id}/exports/{name}",
    response_class=Response,
    responses={200: {"content": {media: {} for media in MEDIA.values()}}},
)
async def get_export(run_id: ReadableRun, name: ExportName, ctx: Ctx) -> Response:
    """A file the worker stored for the run, as stored (the trace JSON download among them); the
    trace also carries the review marks made since, when there are any (CRL-139)."""
    content = await service.stored_export(ctx.db, ctx.storage, run_id, name)
    if content is None:
        raise NotFoundError(f"run {run_id} has no stored export {name}")
    stem, ext = name.rsplit(".", 1)
    return _file(
        content,
        media=MEDIA[ext],
        filename=f"{stem}-{str(run_id)[:8]}.{ext}",
        attachment=True,
    )


@router.get("/runs/{run_id}/trace")
async def get_trace(run_id: ReadableRun, ctx: Ctx) -> RunTrace:
    """Summary, draft-to-draft changes and model calls (spec §10.3 Process tab), any state."""
    # The calls are summaries without their bodies: the stored request and response are not
    # read (CRL-103), nor the sources' units (CRL-124). The docstrings here are the OpenAPI
    # descriptions.
    return await service.get_run_trace(ctx.db, run_id)


@router.get("/runs/{run_id}/findings")
async def get_findings(run_id: ReadableRun, ctx: Ctx) -> list[Finding]:
    """Every audit finding, all iterations (spec §10.3 Audit tab)."""
    # the finding rows alone (CRL-103)
    return await service.get_findings(ctx.db, run_id)


@router.get("/runs/{run_id}/claims/{claim_id}")
async def get_claim(run_id: ReadableRun, claim_id: str, ctx: Ctx) -> ClaimProvenance:
    """A claim with its evidence units (spec §10.3 Provenance tab). 409 without a report, 404
    for a claim the report does not have."""
    # the report and the sources' units alone (CRL-103)
    return await service.get_claim_provenance(ctx.db, run_id, claim_id)


PASSAGES_PAGE_MAX = 200
# far past any source's units, and low enough that offset + limit stays a Postgres integer: the
# page is cut in the database (CRL-213)
PASSAGES_OFFSET_MAX = 1_000_000_000


@router.get("/runs/{run_id}/sources/{source_id}/passages")
async def get_source_passages(
    run_id: ReadableRun,
    source_id: Annotated[str, Path(pattern=r"^src[1-9][0-9]{0,5}$")],
    ctx: Ctx,
    which: Literal["read", "not_read"] = "read",
    offset: Annotated[int, Query(ge=0, le=PASSAGES_OFFSET_MAX)] = 0,
    limit: Annotated[int, Query(ge=1, le=PASSAGES_PAGE_MAX)] = 50,
) -> SourcePassages:
    """One page of a source's passages the report does not cite (spec §10.3 Sources tab,
    CRL-213): `read` those a model read in full, `not_read` those no model read in full, in the
    order the run's coverage lists them (by score with a ranker), each with its text. 404 for an
    unknown run or source, and for a run that recorded no coverage (a check, a run that delivered
    no report, a run from before CRL-213)."""
    # that source's coverage entry and the page's units alone (CRL-124)
    return await service.source_passages(
        ctx.db, run_id, source_id, which, offset=offset, limit=limit
    )


CONTEXT_MAX = 20  # passages a side


@router.get("/runs/{run_id}/sources/{source_id}/passages/{unit_id}/context")
async def get_passage_context(
    run_id: ReadableRun,
    source_id: Annotated[str, Path(pattern=r"^src[1-9][0-9]{0,5}$")],
    unit_id: Annotated[str, Path(pattern=r"^u[1-9][0-9]{0,8}$")],
    ctx: Ctx,
    before: Annotated[int, Query(ge=0, le=CONTEXT_MAX)] = 2,
    after: Annotated[int, Query(ge=0, le=CONTEXT_MAX)] = 2,
) -> PassageContext:
    """The passages before and after one passage of a run's source, in document order (spec §10.3
    Provenance tab, CRL-315). The passage itself comes with them, and is left out when only one
    of `before` and `after` is above 0: the next page of a list that already has it. A hidden
    passage keeps its place without its text or locator. 404 for an unknown run, source or
    passage."""
    return await service.passage_context(
        ctx.db, run_id, source_id, unit_id, before=before, after=after
    )
