"""Spec §10.1 runs: start, list, progress, cancel, review."""

import uuid
from typing import Annotated

from corelata import service
from corelata.schema import (
    ChangeCheckResult,
    ClaimMark,
    ReviewAction,
    ReviewMarks,
    RunKind,
    RunProgress,
    RunSummary,
)
from corelata.service import GUIDANCE_MAX_LENGTH, VALUE_STATEMENT_MAX_LENGTH
from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from corelata_api.access import (
    ReadableProject,
    ReadableRun,
    Who,
    require_discovery,
    require_project,
    require_run,
)
from corelata_api.audit import AuditNote
from corelata_api.auth import User
from corelata_api.context import Ctx

router = APIRouter(tags=["runs"])


# The text limits are the service's (CRL-83, CRL-111); declaring them here puts them in the
# OpenAPI schema, which the web app's textareas follow.
class CreateRun(BaseModel):
    project_id: uuid.UUID
    source_ids: list[uuid.UUID] = Field(
        default_factory=list,
        description="The run's sources, in order: at least one, except for a check with "
        "`derived_from_run_id`, which takes that run's (given, they must be the same).",
    )
    # CRL-94: required for a report run (the service answers 422 without one), optional for a
    # check.
    value_statement: str = Field("", max_length=VALUE_STATEMENT_MAX_LENGTH)
    kind: RunKind = Field(
        RunKind.REPORT,
        description="`report` writes a report from the sources; `check` audits the finished "
        "report `report_source_id` against the standards pack, the sources as its evidence.",
    )
    report_source_id: uuid.UUID | None = Field(
        None, description="With `kind: check`: the project source holding the report to check."
    )
    derived_from_run_id: uuid.UUID | None = Field(
        None,
        description="With `kind: check`: the completed report run of this project whose "
        "delivered report `report_source_id` is, as an analyst edited it (CRL-168). Only the "
        "analyst's sentences are audited; the others keep their evidence, quotes and review "
        "marks.",
    )
    profile: str | None = None
    max_iterations: int | None = Field(None, ge=0, le=10)
    extra_guidance: str = Field("", max_length=GUIDANCE_MAX_LENGTH)
    parent_run_id: uuid.UUID | None = None  # rerun after a gate rejection, by hand
    change_check_id: uuid.UUID | None = Field(
        None,
        description="With `kind: report`: the completed discovery of kind `changes` this run "
        "updates a report for (CRL-317). The run must read every source it checked; its trace "
        "keeps the result and the model calls.",
    )
    summarise_again: bool = Field(
        False,
        description="Summarise every long source again instead of reusing a summary kept from an "
        "earlier report or suggestion in the project (CRL-338); what the run makes replaces it.",
    )


class ReviewRequest(BaseModel):
    action: ReviewAction
    note: str = Field("", max_length=GUIDANCE_MAX_LENGTH)


class MarkRequest(BaseModel):
    """A reviewer's mark on one claim of the delivered report (CRL-139)."""

    mark: ClaimMark
    comment: str = Field("", max_length=GUIDANCE_MAX_LENGTH)


class ReviewResult(BaseModel):
    action: ReviewAction
    child: RunProgress | None  # the linked rerun a `return` created (spec §10.1)


class RunPage(BaseModel):
    """One page of a project's runs, newest first (keyset paging on created_at and id)."""

    runs: list[RunSummary]
    next_before: str | None = Field(
        description="Pass as `before` for the next page; null when this page is the last."
    )


@router.post("/runs", status_code=202)
async def create_run(
    body: CreateRun, ctx: Ctx, who: Who, user: User, audit: AuditNote
) -> RunProgress:
    """Snapshot the pack, store the run and queue it; the worker does the rest unattended. A
    check (`kind: check`) audits an uploaded report without rewriting it."""
    audit.update(project=str(body.project_id), kind=body.kind.value)
    # CRL-214: before anything else, so a run of a project the caller cannot read is a 404
    # exactly as an unknown one is (the same check on another project's readable run stays the
    # service's 422)
    await require_project(ctx, who, body.project_id)
    for earlier in (body.parent_run_id, body.derived_from_run_id):
        if earlier is not None:
            await require_run(ctx, who, earlier)
    if body.change_check_id is not None:
        await require_discovery(ctx, who, body.change_check_id)
    req = service.RunRequest(
        project_id=body.project_id,
        source_ids=body.source_ids,
        value_statement=body.value_statement,
        profile=body.profile,
        max_iterations=body.max_iterations,
        extra_guidance=body.extra_guidance,
        parent_run_id=body.parent_run_id,
        kind=body.kind,
        report_source_id=body.report_source_id,
        derived_from_run_id=body.derived_from_run_id,
        change_check_id=body.change_check_id,
        started_by=user,
        summarise_again=body.summarise_again,
    )
    run_id = await service.start_run(ctx.db, ctx.storage, ctx.queue, ctx.cfg, ctx.prompts, req)
    audit["run"] = str(run_id)
    return await service.run_progress(
        ctx.db, run_id, stalled_after_s=ctx.cfg.worker.stalled_after_s
    )


@router.get("/runs")
async def list_runs(
    ctx: Ctx,
    audit: AuditNote,
    project_id: ReadableProject,
    user: User,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    before: Annotated[str | None, Query(max_length=100)] = None,
    mine: Annotated[
        bool, Query(description="Only the runs the signed-in user started (CRL-319).")
    ] = False,
) -> RunPage:
    """A project's runs, newest first, `limit` at a time; `before` is the previous page's
    `next_before`. 422 for `mine` when nobody is signed in (`auth.mode: none`)."""
    audit["project"] = str(project_id)
    after = service.parse_run_cursor(before) if before is not None else None
    if mine and user is None:
        raise service.InvalidRequestError("mine: nobody is signed in (auth.mode is none)")
    found = await service.list_runs(
        ctx.db, project_id, limit=limit + 1, before=after, started_by=user if mine else None
    )
    page = found[:limit]
    more = len(found) > limit  # one row past the page says whether another page exists
    return RunPage(runs=page, next_before=service.run_cursor(page[-1]) if more else None)


@router.get("/runs/{run_id}")
async def get_run(run_id: ReadableRun, ctx: Ctx) -> RunProgress:
    return await service.run_progress(
        ctx.db, run_id, stalled_after_s=ctx.cfg.worker.stalled_after_s
    )


@router.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: ReadableRun, ctx: Ctx) -> RunProgress:
    """A run nothing executes yet ends at once, and so does a run whose worker is gone (its job
    is closed, so it never runs again); a run a live worker holds stops at its next stage
    boundary."""
    await service.cancel_run(ctx.db, run_id, stalled_after_s=ctx.cfg.worker.stalled_after_s)
    return await service.run_progress(
        ctx.db, run_id, stalled_after_s=ctx.cfg.worker.stalled_after_s
    )


@router.post("/runs/{run_id}/review")
async def review_run(
    run_id: ReadableRun, body: ReviewRequest, ctx: Ctx, user: User, audit: AuditNote
) -> ReviewResult:
    """`accept` records the decision; `return` records it and queues a linked run seeded with
    the note as additional writer guidance."""
    audit["decision"] = body.action.value
    child = await service.review_run(
        ctx.db,
        ctx.storage,
        ctx.queue,
        ctx.cfg,
        ctx.prompts,
        run_id,
        body.action,
        note=body.note,
        actor=user,
        started_by=user,
    )
    audit["child_run"] = str(child) if child is not None else None
    progress = (
        await service.run_progress(ctx.db, child, stalled_after_s=ctx.cfg.worker.stalled_after_s)
        if child is not None
        else None
    )
    return ReviewResult(action=body.action, child=progress)


@router.get("/runs/{run_id}/changes")
async def get_changes(run_id: ReadableRun, ctx: Ctx) -> ChangeCheckResult | None:
    """What the newest completed check of new sources found for this run's accepted report, and
    for it alone (CRL-317); null when no check has read it."""
    return await service.run_changes(ctx.db, run_id)


@router.get("/runs/{run_id}/marks")
async def get_marks(run_id: ReadableRun, ctx: Ctx) -> ReviewMarks:
    """Each claim's review mark and the counts the review screen shows before Accept (CRL-139).
    409 while the run has no report."""
    return await service.review_marks(ctx.db, run_id)


@router.put("/runs/{run_id}/marks/{claim_id}")
async def mark_claim(
    run_id: ReadableRun, claim_id: str, body: MarkRequest, ctx: Ctx, user: User, audit: AuditNote
) -> ReviewMarks:
    """Mark a claim of the delivered report `checked` or `disputed`, with a comment; the latest
    mark on a claim is its mark, and every mark is kept in the trace (CRL-139). 409 once the
    run is accepted (marks are final then) or while a return's revision stands; 404 for a
    claim the report does not have."""
    audit["mark"] = body.mark.value
    return await service.mark_claim(
        ctx.db, run_id, claim_id, body.mark, comment=body.comment, actor=user
    )
