"""Spec §10.1: projects and their sources."""

import uuid
from datetime import datetime
from typing import Annotated, Any

from corelata import service
from corelata.groups import stored_groups
from corelata.schema import LatestRun, ProjectSummary, SourceKind, SourceNotice, SourceStatement
from corelata.schema.source import STATED_MAX_LENGTH
from corelata.service import InvalidRequestError
from corelata.store.models import Project, SourceRow
from corelata.store.runs import stored_notices
from fastapi import APIRouter, Form, Response, UploadFile
from pydantic import BaseModel, Field

from corelata_api.access import Caller, ReadableProject, Who, can_read
from corelata_api.audit import AuditNote
from corelata_api.auth import User
from corelata_api.context import ApiContext, Ctx
from corelata_api.errors import ErrorBody
from corelata_api.uploads import UploadRoute, read_upload

router = APIRouter(tags=["projects"])


class CreateProject(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    groups: list[str] | None = Field(
        None,
        description=(
            "Restrict the project to these groups, as the sign-in proxy names them in "
            "`auth.groups_header` (CRL-214); left out or null, it is open to every signed-in user. "
            "422 while `auth.groups_header` is not set, and for a group the caller is not in, "
            "unless the caller is in one of `auth.admin_groups`."
        ),
    )


_SUMMARY = {name: str(f.description) for name, f in ProjectSummary.model_fields.items()}


class ProjectView(BaseModel):
    """A project and what the sidebar shows for it (M18 spec §7.1)."""

    id: str
    name: str
    created_at: datetime
    last_activity_at: datetime = Field(description=_SUMMARY["last_activity_at"])
    reports_writing: int = Field(description=_SUMMARY["reports_writing"])
    reports_to_review: int = Field(description=_SUMMARY["reports_to_review"])
    latest_run: LatestRun | None = Field(description=_SUMMARY["latest_run"])
    groups: list[str] = Field(
        default_factory=list,
        description=(
            "The groups the project is restricted to when `auth.groups_header` is set "
            "(CRL-214). Left out when it has none: open to every signed-in user."
        ),
        exclude_if=lambda groups: not groups,
    )
    change_check: bool = Field(
        default=False,
        description=(
            "True when new sources can be checked against the project's accepted reports "
            "(CRL-317): it has one, and `pipeline.prior_judgments.max_reports` is above 0. Left "
            "out otherwise."
        ),
        exclude_if=lambda change_check: not change_check,
    )

    @classmethod
    def of(cls, ctx: ApiContext, project: Project, summary: ProjectSummary) -> "ProjectView":
        reads_accepted = ctx.cfg.pipeline.prior_judgments.max_reports > 0
        return cls(
            id=str(project.id),
            name=project.name,
            created_at=project.created_at,
            **summary.model_dump(exclude={"reports_accepted"}),
            groups=sorted(stored_groups(project.groups) or []),
            change_check=reads_accepted and summary.reports_accepted > 0,
        )


class SourceView(BaseModel):
    id: str
    project_id: str
    kind: SourceKind
    name: str
    format: str
    sha256: str
    provenance: dict[str, Any]
    stated: SourceStatement = Field(
        default_factory=SourceStatement,
        description=(
            "What the analyst states about the source for its entry in a report (CRL-138); a run "
            "writes each stated value over the model's. Left out when nothing is stated."
        ),
        exclude_if=lambda stated: not stated.values(),
    )
    uploaded_by: str | None = Field(
        None,
        description=(
            "The signed-in user who uploaded the source (`cli` for a command, CRL-319); a second "
            "upload of the same file does not change it. Left out when unknown: without "
            "`auth.mode: trusted_header`, and for a source made before it was recorded."
        ),
        exclude_if=lambda name: name is None,
    )
    stated_by: str | None = Field(
        None,
        description=(
            "Who last changed what is stated about the source (CRL-319). Left out when unknown, "
            "and when nothing is stated."
        ),
        exclude_if=lambda name: name is None,
    )
    created_at: datetime
    already_in_project: bool = Field(
        default=False,
        description=(
            "True on an upload's or a Coglossa import's answer (200, not 201) when the project "
            "had this file already, by sha256: the source it has, and nothing was added "
            "(CRL-126). Always false in a list."
        ),
    )
    units: int = Field(
        description=(
            "How many units (passages, rows, records) the source was read into, its hidden ones "
            "among them (CRL-182)"
        )
    )
    hidden_units: int = Field(
        description=(
            "How many of the units the document hides from its reader: kept in the trace and "
            "withheld from the models (CRL-137, CRL-182)"
        )
    )
    notices: list[SourceNotice] | None = Field(
        description=(
            "What of the file was not read, each with its count and a sentence to show (CRL-182): "
            "formula cells without a saved value, attachments and other parts of a message; and "
            "how many of a PDF's tables were read, and not recognised (CRL-279), and of a "
            "transcript's characters were read in an assumed charset (CRL-296). Empty when "
            "there is nothing to tell; null for a source uploaded before CRL-182, which has "
            "no record of it."
        )
    )

    @classmethod
    def of(
        cls, row: SourceRow, counts: tuple[int, int], *, already_in_project: bool = False
    ) -> "SourceView":
        """`counts`: the source's units and hidden units (`service.source_unit_counts`)."""
        provenance, notices = stored_notices(row.provenance)
        return cls(
            id=str(row.id),
            project_id=str(row.project_id),
            kind=SourceKind(row.kind),
            name=row.name,
            format=row.format,
            sha256=row.sha256,
            provenance=provenance,
            stated=SourceStatement.model_validate(row.stated or {}),
            uploaded_by=row.uploaded_by,
            stated_by=row.stated_by,
            created_at=row.created_at,
            already_in_project=already_in_project,
            units=counts[0],
            hidden_units=counts[1],
            notices=notices,
        )


async def source_views(ctx: Ctx, rows: list[SourceRow]) -> list[SourceView]:
    """The views of these sources, their units counted in one query (CRL-182)."""
    counts = await service.source_unit_counts(ctx.db, [r.id for r in rows])
    return [SourceView.of(r, counts[r.id]) for r in rows]


# An upload or an import of a file the project has already answers 200 with that source.
ADDED_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "model": list[SourceView],
        "description": "the project had this file already: its source, already_in_project",
    },
    503: {
        "model": ErrorBody,
        "description": "the database or job queue is unavailable; or, with a Retry-After header, "
        "the server is busy reading other files and nothing was stored",
    },
}


async def added_views(
    ctx: Ctx,
    project_id: uuid.UUID,
    added: service.AddedSources,
    response: Response,
    audit: dict[str, Any],
) -> list[SourceView]:
    """The views of what an upload gave, in its order; 200 when the project had the file. The
    access audit names the sources (CRL-216)."""
    audit["source"] = str(added.ids[0]) if added.ids else None
    if len(added.ids) > 1:
        audit["sources"] = [str(i) for i in added.ids]
    audit["already_in_project"] = added.existing
    if added.existing:
        response.status_code = 200
    by_id = {row.id: row for row in await service.list_sources(ctx.db, project_id)}
    counts = await service.source_unit_counts(ctx.db, added.ids)
    return [
        SourceView.of(by_id[i], counts[i], already_in_project=added.existing) for i in added.ids
    ]


@router.get("/projects")
async def list_projects(ctx: Ctx, who: Who) -> list[ProjectView]:
    """Every project the caller may read (CRL-214), with what the sidebar shows for it."""
    return [
        ProjectView.of(ctx, p, s)
        for p, s in await service.list_project_summaries(ctx.db)
        if can_read(who, p.groups)
    ]


def _new_groups(ctx: Ctx, who: Caller, given: list[str] | None) -> list[str] | None:
    """The groups a new project is restricted to (CRL-214): none unless given; refused while
    project groups are off (nothing would enforce them), and a caller who is not an admin names
    only groups they are in, so nobody creates a project they cannot open."""
    if given is None:
        return None
    auth = ctx.cfg.auth
    if who.groups is None:
        raise InvalidRequestError(
            "groups: auth.groups_header is not set, so a project's groups would not be enforced"
        )
    groups = service.clean_project_groups(given, auth.groups_delimiter)
    if not who.admin and (others := [g for g in groups if g not in who.groups]):
        raise InvalidRequestError(f"groups: you are not in {', '.join(others)}")
    return groups


@router.post("/projects", status_code=201)
async def create_project(body: CreateProject, ctx: Ctx, who: Who, audit: AuditNote) -> ProjectView:
    groups = _new_groups(ctx, who, body.groups)
    project = await service.new_project(ctx.db, body.name, groups=groups)
    audit["project"] = str(project.id)
    # whether it was created restricted, and to how many groups (CRL-290)
    audit["restricted"] = bool(groups)
    audit["groups"] = len(groups or [])
    return ProjectView.of(ctx, project, service.new_project_summary(project))


@router.get("/projects/{project_id}")
async def get_project(project_id: ReadableProject, ctx: Ctx) -> ProjectView:
    return ProjectView.of(ctx, *await service.get_project_summary(ctx.db, project_id))


@router.get("/projects/{project_id}/sources")
async def list_sources(project_id: ReadableProject, ctx: Ctx) -> list[SourceView]:
    return await source_views(ctx, await service.list_sources(ctx.db, project_id))


def _stated(name: str, description: str) -> Any:
    return Field(None, max_length=STATED_MAX_LENGTH[name], description=description)


class SourceEdit(BaseModel):
    """What the analyst states about a source (CRL-138). A field left out stays as it is; an
    empty string clears it, and the model infers it again."""

    descriptor: str | None = _stated(
        "descriptor", "A source descriptor phrase from the pack's lexicon"
    )
    reliability_note: str | None = _stated(
        "reliability_note", "The source's reliability, currency and completeness"
    )
    date_of_information: str | None = _stated(
        "date_of_information", "When the source's information was issued or current"
    )
    origin: str | None = _stated("origin", "Who originated, authored or published the information")
    access: str | None = _stated(
        "access", "The source's access to what it reports, a term from the lexicon's source_access"
    )
    handling_marking: str | None = _stated(
        "handling_marking", "The source's handling marking, one of the pack's handling_markings"
    )
    processing: str | None = _stated(
        "processing", "The tool that transcribed, translated or read the source outside Corelata"
    )

    def changes(self) -> dict[str, str]:
        return self.model_dump(exclude_none=True)


@router.patch("/projects/{project_id}/sources/{source_id}")
async def edit_source(
    project_id: ReadableProject,
    source_id: uuid.UUID,
    body: SourceEdit,
    ctx: Ctx,
    who: Who,
    user: User,
) -> SourceView:
    """Set what the analyst states about a source (CRL-138): its descriptor, access and handling
    marking (CRL-169) are checked against the default pack's lexicon, and a run checks them again
    against its own. A run already queued keeps the values it was queued with."""
    row = await service.edit_source(
        ctx.db,
        ctx.cfg,
        project_id,
        source_id,
        body.changes(),
        # project groups on: another project's source answers as an unknown one (CRL-214)
        hide_other_projects=who.enforced,
        user=user,
    )
    [view] = await source_views(ctx, [row])
    return view


def _form(name: str) -> Any:
    return Form(max_length=STATED_MAX_LENGTH[name])


async def upload_source(
    project_id: ReadableProject,
    ctx: Ctx,
    user: User,
    response: Response,
    audit: AuditNote,
    file: UploadFile,
    kind: Annotated[SourceKind, Form()] = SourceKind.FILE,
    descriptor: Annotated[str | None, _form("descriptor")] = None,
    reliability_note: Annotated[str | None, _form("reliability_note")] = None,
    date_of_information: Annotated[str | None, _form("date_of_information")] = None,
    origin: Annotated[str | None, _form("origin")] = None,
    access: Annotated[str | None, _form("access")] = None,
    handling_marking: Annotated[str | None, _form("handling_marking")] = None,
    processing: Annotated[str | None, _form("processing")] = None,
) -> list[SourceView]:
    """Store and parse one upload (spec §5): one source, or two for a Coglossa export that
    carries a translation guide. Nothing is kept when the file cannot be parsed. With
    `ingest.ocr: auto` a PDF's scanned pages are read by OCR before the answer (CRL-95). A file
    the project has already (same sha256 and kind) is not added again: 200 with that source
    (CRL-126). The optional `descriptor`, `reliability_note`, `date_of_information`, `origin`,
    `access`, `handling_marking` (CRL-169) and `processing` (CRL-278) are what the analyst
    states about the source, as `PATCH` sets them (CRL-138); for a file the project has already
    they are set on that source."""
    given = {
        "descriptor": descriptor,
        "reliability_note": reliability_note,
        "date_of_information": date_of_information,
        "origin": origin,
        "access": access,
        "handling_marking": handling_marking,
        "processing": processing,
    }
    stated = {k: v for k, v in given.items() if v is not None}
    await service.get_project(ctx.db, project_id)  # 404 before reading the body
    statement = await service.check_statement(ctx.cfg, stated) if stated else None
    data = await read_upload(file, ctx.cfg.api.max_upload_mb)
    added = await service.store_source(
        ctx.db,
        ctx.storage,
        project_id,
        file.filename or "",
        data,
        coglossa_export=kind is SourceKind.COGLOSSA_EXPORT,
        ocr=ctx.cfg.ingest.ocr_settings(),  # scanned PDF pages are read here, off the loop
        max_units=ctx.cfg.ingest.max_units_per_source,
        statement=statement,
        parsers=ctx.parsers,
        user=user,
    )
    return await added_views(ctx, project_id, added, response, audit)


# UploadRoute answers 413 for an over-limit body before it is spooled (CRL-88, CRL-104).
router.add_api_route(
    "/projects/{project_id}/sources",
    upload_source,
    methods=["POST"],
    status_code=201,
    responses=ADDED_RESPONSES,
    route_class_override=UploadRoute,
)
