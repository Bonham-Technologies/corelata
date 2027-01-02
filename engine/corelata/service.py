"""Control plane (spec §10.1 semantics, §10.2 commands): projects, sources, queued runs,
cancel and review. The CLI uses it now and the REST API will in M4a. It never calls a model:
work reaches the worker through a JobQueue. Task 7 adds discoveries."""

import asyncio
import contextlib
import hashlib
import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, BinaryIO, Literal, Protocol

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from corelata import __version__
from corelata.config import CorelataConfig, WorkerConfig, config_hash
from corelata.exports import dump_json
from corelata.groups import GroupsError, clean_groups, stored_groups
from corelata.ingest.base import MAX_UNITS, IngestError
from corelata.ingest.coglossa import load_coglossa_export
from corelata.ingest.ocr import OcrSettings
from corelata.ingest.pool import ParsePool
from corelata.ingest.registry import check_extension
from corelata.ingest.units import read_source
from corelata.pipeline import load_run_pack
from corelata.prompts.check import check_prompt_ids, run_prompt_ids
from corelata.prompts.library import PromptLibrary
from corelata.schema import (
    TERMINAL_STATES,
    ChangeCheck,
    ChangeCheckResult,
    ClaimMark,
    DiscoveryKind,
    DiscoveryState,
    DiscoveryView,
    Finding,
    ProjectSummary,
    Report,
    ReviewAction,
    ReviewDecision,
    ReviewMark,
    ReviewMarks,
    ReviewState,
    RunKind,
    RunProgress,
    RunRecord,
    RunState,
    RunSummary,
    Source,
    SourceKind,
    SourceNotice,
    SourceStatement,
    Usage,
)
from corelata.schema.context import PassageContext
from corelata.schema.coverage import PassageView, SourcePassages
from corelata.schema.progress import ModelWait
from corelata.schema.ranking import ranked_refs, ranking_of
from corelata.schema.review import accept_blockers, disputed_findings, marks_view
from corelata.stages.marking import missing_marking_errors
from corelata.stages.stated import statement_errors
from corelata.standards.loader import pack_hash, statement_lexicon
from corelata.standards.schema import Lexicon, ProfileReview, ResolvedPack
from corelata.storage import Storage, StorageError, display_name, safe_filename, storage_call
from corelata.store import discoveries, records, runs
from corelata.store.db import Database, error_reason
from corelata.store.models import Discovery, Project, ReviewEvent, Run, SourceRow
from corelata.trace import (
    ClaimProvenance,
    RunTrace,
    ranked_texts,
    report_claim_provenance,
    run_trace,
)

log = logging.getLogger("corelata.service")

TASK_RUN = "corelata.run"
TASK_DISCOVER = "corelata.discover"
_MAX_FILENAME = 255
# The configuration's defaults, for callers without one (tests); the API and the CLI pass theirs.
DISCOVERY_DEADLINE_S = WorkerConfig().discovery_deadline_s
DISCOVERY_START_DEADLINE_S = WorkerConfig().discovery_start_deadline_s
STALLED_AFTER_S = WorkerConfig().stalled_after_s


# Runs, discoveries and the periodic tasks share one queue and `worker.concurrency`; a discovery
# takes the next free slot ahead of waiting runs (R-M17-29). Everything else keeps procrastinate's
# default priority, 0 (a higher one is fetched first).
DISCOVERY_PRIORITY = 1


class JobQueue(Protocol):
    async def defer(
        self, task: str, *, lock: str | None = None, priority: int = 0, **kwargs: str
    ) -> None: ...


class ConflictError(Exception):
    """The request conflicts with the current data; the message says why (HTTP 409)."""


class InvalidRunStateError(ConflictError):
    """The run is not in a state that allows the action; the message says why."""


class QueueUnavailableError(Exception):
    """The job queue (the database) could not be reached; the message says why (HTTP 503)."""


class InvalidRequestError(ValueError):
    """The request itself is invalid; the message says why (HTTP 422)."""


# CRL-83, CRL-111: the statement and the guidance go into every writer and auditor prompt and the
# trace, so a pasted document is refused here, for the API and the CLI alike, instead of
# overflowing a model's context after the spend. A return note becomes the revision's guidance.
# The API's request models and the web app's textareas use the same per-field limits.
VALUE_STATEMENT_MAX_LENGTH = 4000
GUIDANCE_MAX_LENGTH = 8000
# Each return appends its note to the parent's guidance, so a chain of returns grows it. The cap is
# three per-field limits (about 6,000 tokens): a run started with full guidance can always be
# returned with a full-length note, and many short notes fit after that.
RUN_GUIDANCE_MAX_LENGTH = 3 * GUIDANCE_MAX_LENGTH
GUIDANCE_CAP_MESSAGE = (
    f"this report's returns would carry more than {RUN_GUIDANCE_MAX_LENGTH} characters of writer "
    "guidance; start a new report with the guidance that still applies"
)


def check_run_text(value_statement: str, extra_guidance: str) -> None:
    """The CRL-83 limits on a run's free text; `corelata run` checks them before any model call."""
    if len(value_statement) > VALUE_STATEMENT_MAX_LENGTH:
        raise InvalidRequestError(
            f"a value statement is at most {VALUE_STATEMENT_MAX_LENGTH} characters"
        )
    if len(extra_guidance) > GUIDANCE_MAX_LENGTH:
        raise InvalidRequestError(
            f"the writer guidance is at most {GUIDANCE_MAX_LENGTH} characters"
        )


def run_lock(run_id: uuid.UUID) -> str:
    return f"run:{run_id}"


def discovery_lock(discovery_id: uuid.UUID) -> str:
    return f"discovery:{discovery_id}"


async def _mark_run_failed(db: Database, run_id: uuid.UUID, message: str) -> None:
    """Fail a run nothing has started: once it left `created` the worker owns its ending."""
    async with db.session() as s, s.begin():
        run = await runs.get_run(s, run_id, lock=True)
        if RunState(run.state) is not RunState.CREATED:
            return
        run.state = RunState.FAILED.value
        run.error = message
        run.finished_at = await runs.db_now(s)
        await runs.notify_run(s, run_id)
        await reruns_ended(s, [run_id])


async def _mark_discovery_failed(db: Database, discovery_id: uuid.UUID, message: str) -> None:
    async with db.session() as s, s.begin():
        row = await discoveries.get(s, discovery_id, lock=True)
        if row.state != DiscoveryState.CREATED.value:
            return
        row.state = DiscoveryState.FAILED.value
        row.error = message
        row.finished_at = await runs.db_now(s)


def _queue_reason(e: Exception) -> str:
    """The driver's reason. QueueUnavailableError wraps procrastinate's message-less
    ConnectorException, whose __cause__ is the driver error, and adds its own prefix."""
    if isinstance(e, QueueUnavailableError):
        wrapped = e.__cause__
        e = (wrapped.__cause__ if wrapped is not None else None) or wrapped or e  # type: ignore[assignment]
    return error_reason(e)


async def _defer_run(
    db: Database, queue: JobQueue, run_id: uuid.UUID, *, summarise_again: bool = False
) -> None:
    """Queue the run's job. The row committed before this call (M3 follow-up); if the queue
    refuses, the row says so instead of sitting `created` with no job. `summarise_again`
    (CRL-338) travels with the job alone: it changes what the run sends, not what it is."""
    again = {"summarise_again": "true"} if summarise_again else {}
    try:
        await queue.defer(TASK_RUN, lock=run_lock(run_id), run_id=str(run_id), **again)
    except Exception as e:
        try:
            await _mark_run_failed(db, run_id, f"could not queue the run: {_queue_reason(e)}")
        except Exception as marking:  # the queue and the database may be one outage
            log.warning(
                "could not mark %s %s failed after a queue failure: %s",
                "run",
                run_id,
                error_reason(marking),
            )
        raise


async def _defer_discovery(db: Database, queue: JobQueue, discovery_id: uuid.UUID) -> None:
    try:
        await queue.defer(
            TASK_DISCOVER,
            lock=discovery_lock(discovery_id),
            priority=DISCOVERY_PRIORITY,
            discovery_id=str(discovery_id),
        )
    except Exception as e:
        try:
            await _mark_discovery_failed(
                db, discovery_id, f"could not queue the discovery: {_queue_reason(e)}"
            )
        except Exception as marking:
            log.warning(
                "could not mark %s %s failed after a queue failure: %s",
                "discovery",
                discovery_id,
                error_reason(marking),
            )
        raise


@dataclass(frozen=True)
class RunRequest:
    project_id: uuid.UUID
    source_ids: list[uuid.UUID]
    value_statement: str
    profile: str | None = None
    max_iterations: int | None = None
    extra_guidance: str = ""
    parent_run_id: uuid.UUID | None = None
    # CRL-94: `check` audits the project source `report_source_id`, a finished report, with
    # `source_ids` as its evidence; its value statement may be empty.
    kind: RunKind = RunKind.REPORT
    report_source_id: uuid.UUID | None = None
    # CRL-139: a return's disputed claims, one writer finding each, for the rerun's first draft
    reviewer_findings: list[Finding] | None = None
    # CRL-168: a check of `report_source_id`, the report this run delivered as an analyst
    # edited it; its sources, statement, profile and pack snapshot are that run's.
    derived_from_run_id: uuid.UUID | None = None
    # CRL-317: the completed check of new sources this update comes from; its trace keeps a copy
    change_check_id: uuid.UUID | None = None
    # CRL-319: the signed-in user who asks for it (`cli` for a command); None when unknown
    started_by: str | None = None
    # CRL-338: summarise every long source again instead of reading a summary kept from an
    # earlier report or suggestion
    summarise_again: bool = False


# ---------------------------------------------------------------- projects and sources


async def create_project(db: Database, name: str) -> uuid.UUID:
    async with db.session() as s, s.begin():
        return (await runs.get_or_create_project(s, name)).id


def clean_project_groups(values: list[str], delimiter: str) -> list[str]:
    """`groups.clean_groups`, a bad name refused as an invalid request (CRL-214)."""
    try:
        return clean_groups(values, delimiter)
    except GroupsError as e:
        raise InvalidRequestError(str(e)) from None


async def new_project(db: Database, name: str, groups: list[str] | None = None) -> Project:
    """`POST /api/projects`: a new project, restricted to `groups` (already cleaned, CRL-214)
    when given; an existing name is a conflict. (The CLI's `create_project` reuses an existing
    name instead: `run --project NAME` means "that project, created if needed".)"""
    name = name.strip()
    if not name:
        raise InvalidRequestError("a project needs a name")
    if len(name) > 200:
        raise InvalidRequestError("a project name is at most 200 characters")
    try:
        async with db.session() as s, s.begin():
            project = Project(name=name, groups=groups or None)
            s.add(project)
            await s.flush()
    except IntegrityError as e:
        raise ConflictError(f"a project named '{name}' already exists") from e
    return project


async def get_project(db: Database, project_id: uuid.UUID) -> Project:
    async with db.session() as s:
        return await runs.get_project(s, project_id)


async def project_of(
    db: Database, *, run_id: uuid.UUID | None = None, discovery_id: uuid.UUID | None = None
) -> uuid.UUID | None:
    """The project a run or a discovery belongs to, None for an unknown one: the access audit
    names the project of every run it records (CRL-216)."""
    if run_id is not None:
        query = select(Run.project_id).where(Run.id == run_id)
    elif discovery_id is not None:
        query = select(Discovery.project_id).where(Discovery.id == discovery_id)
    else:
        return None
    async with db.session() as s:
        return await s.scalar(query)


async def access_of(
    db: Database,
    *,
    project_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    discovery_id: uuid.UUID | None = None,
) -> runs.ProjectAccess | None:
    """The project a project, run or discovery id leads to, with its stored groups; None for an
    unknown id (CRL-214). One statement."""
    async with db.session() as s:
        if project_id is not None:
            return await runs.project_access(s, project_id)
        if run_id is not None:
            return await runs.run_access(s, run_id)
        assert discovery_id is not None
        return await discoveries.access(s, discovery_id)


class ProjectGroupsRefused(InvalidRequestError):
    """A bad group name for a project that exists: the message says why, `project_id` names the
    project for the access audit (CRL-290)."""

    def __init__(self, message: str, project_id: uuid.UUID) -> None:
        super().__init__(message)
        self.project_id = project_id


@dataclass(frozen=True)
class ProjectGroups:
    """`set_project_groups`' answer (CRL-290): the project and its groups before and after, each
    None when the stored value is not a list of group names (only admins open it then)."""

    project_id: uuid.UUID
    before: list[str] | None
    after: list[str] | None


def _sorted_groups(value: Any) -> list[str] | None:
    stored = stored_groups(value)
    return None if stored is None else sorted(stored)


async def set_project_groups(
    db: Database, name: str, values: list[str] | None, delimiter: str
) -> ProjectGroups:
    """`corelata project-groups` (CRL-214): restrict the project named `name` to `values`, or
    open it to everyone with an empty list; with `values` None the groups are only read, and
    `after` is `before`. An unknown project is a NotFoundError whatever the values; a bad name
    a ProjectGroupsRefused. A change locks the project's row, so `before` is the value it
    replaced (CRL-290)."""
    async with db.session() as s, s.begin():
        project = await runs.find_project(s, name, for_update=values is not None)
        before = _sorted_groups(project.groups)
        if values is None:
            return ProjectGroups(project.id, before, before)
        try:
            cleaned = clean_project_groups(values, delimiter)
        except InvalidRequestError as e:
            raise ProjectGroupsRefused(str(e), project.id) from None
        await runs.set_project_groups(s, project.id, cleaned)
        return ProjectGroups(project.id, before, cleaned)


async def project_id_by_name(db: Database, name: str) -> uuid.UUID:
    """The id of the project named `name` (NotFoundError when there is none)."""
    async with db.session() as s:
        return (await runs.find_project(s, name)).id


async def list_projects(db: Database) -> list[Project]:
    async with db.session() as s:
        return await runs.list_projects(s)


async def list_project_summaries(db: Database) -> list[tuple[Project, ProjectSummary]]:
    """`GET /api/projects`: every project with what the sidebar shows (M18 spec §7.1)."""
    async with db.session() as s:
        return await runs.project_summaries(s)


async def get_project_summary(
    db: Database, project_id: uuid.UUID
) -> tuple[Project, ProjectSummary]:
    async with db.session() as s:
        found = await runs.project_summaries(s, project_id)
    if not found:
        raise runs.NotFoundError(f"project {project_id} not found")
    return found[0]


def new_project_summary(project: Project) -> ProjectSummary:
    """A project just created has no sources and no runs."""
    return ProjectSummary(last_activity_at=project.created_at)


async def list_sources(db: Database, project_id: uuid.UUID) -> list[SourceRow]:
    async with db.session() as s:
        await runs.get_project(s, project_id)
        return await runs.list_sources(s, project_id)


async def source_unit_counts(
    db: Database, source_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, int]]:
    """Each source's units and hidden units (CRL-182), counted in the database."""
    async with db.session() as s:
        return await runs.source_unit_counts(s, source_ids)


def _statement_lexicon(cfg: CorelataConfig) -> Lexicon:
    return statement_lexicon(cfg.standards.default_pack, packs_dir=cfg.standards.packs_dir)


async def check_statement(cfg: CorelataConfig, changes: Mapping[str, str]) -> dict[str, str]:
    """What an analyst states about a source (CRL-138), each value stripped and checked: within
    its length, and a descriptor or access term from the default pack's lexicon (a descriptor any
    of its profiles adds counts). An empty value clears that field. The pack is read off the
    event loop."""
    try:
        cleaned = SourceStatement.model_validate(dict(changes))
    except ValidationError as e:
        first = e.errors()[0]
        raise InvalidRequestError(f"{first['loc'][0]}: {first['msg']}") from None
    given = {k: getattr(cleaned, k) for k in changes}
    lexicon = await asyncio.to_thread(_statement_lexicon, cfg)
    if errors := statement_errors(cleaned, lexicon, "source"):
        raise InvalidRequestError("; ".join(errors))
    return given


def _restated(row: SourceRow, changes: Mapping[str, str]) -> SourceStatement:
    return SourceStatement.model_validate({**(row.stated or {}), **changes})


async def edit_source(
    db: Database,
    cfg: CorelataConfig,
    project_id: uuid.UUID,
    source_id: uuid.UUID,
    changes: Mapping[str, str],
    *,
    hide_other_projects: bool = False,
    user: str | None = None,
) -> SourceRow:
    """`PATCH /api/projects/{id}/sources/{sid}` and `corelata source set` (CRL-138): set the
    fields of what the analyst states about the source that `changes` names, an empty value
    clearing one; the others stay. A run already queued keeps what it was queued with. `user`,
    who is signed in, is recorded as who stated it when the edit changes it (CRL-319). With
    `hide_other_projects` (project groups on, CRL-214) an unknown source answers as one of
    another project does, so the answer never says that a source the caller cannot see
    exists."""
    given = await check_statement(cfg, changes)
    async with db.session() as s, s.begin():
        try:
            row: SourceRow | None = await runs.get_source(s, source_id, lock=True)
        except runs.NotFoundError:
            if not hide_other_projects:
                raise
            row = None
        if row is None or row.project_id != project_id:
            raise runs.NotFoundError(f"source {source_id} not in project {project_id}")
        return await runs.set_source_statement(s, source_id, _restated(row, given), by=user)


def _nothing_left(data: BinaryIO) -> bool:
    """Whether the file has nothing left to read; it is left where it stood."""
    start = data.tell()
    empty = not data.read(1)
    data.seek(start)
    return empty


def _parse_stored(
    storage: Storage, key: str, coglossa_export: bool, ocr: OcrSettings | None, max_units: int
) -> list[tuple[Source, list[SourceNotice]]]:
    """Parsing a PDF can take seconds, and reading its scanned pages with OCR a second or two a
    page per CPU: it runs off the event loop so the API keeps answering. Each source comes with
    what of its file was not read (CRL-182): nothing, for a Coglossa export and its guide."""
    with storage.local_file(key) as path:
        if coglossa_export:
            return [(s, []) for s in load_coglossa_export("src1", path, max_units=max_units)]
        return [read_source("src1", path, ocr=ocr, max_units=max_units)]


def _sha256(data: bytes | BinaryIO) -> str:
    """The upload's sha256, as its ingestor will record it; a file is read a piece at a time
    from where it stands and left there."""
    if isinstance(data, bytes):
        return hashlib.sha256(data).hexdigest()
    start = data.tell()
    digest = hashlib.sha256()
    while chunk := data.read(1 << 20):
        digest.update(chunk)
    data.seek(start)
    return digest.hexdigest()


class _AlreadyThere(Exception):  # noqa: N818 - control flow, never seen outside
    """Rolls back an insert that found the file in the project after all (CRL-126)."""

    def __init__(self, ids: list[uuid.UUID]) -> None:
        super().__init__()
        self.ids = ids


@dataclass(frozen=True)
class AddedSources:
    """What an upload gave the project: the new source ids, or, when the project had the file
    already (`existing`), that source's ids and nothing new (CRL-126)."""

    ids: list[uuid.UUID]
    existing: bool = False


async def store_source(
    db: Database,
    storage: Storage,
    project_id: uuid.UUID,
    filename: str,
    data: bytes | BinaryIO,
    *,
    coglossa_export: bool = False,
    ocr: OcrSettings | None = None,
    max_units: int = MAX_UNITS,
    statement: Mapping[str, str] | None = None,
    parsers: ParsePool | None = None,
    user: str | None = None,
) -> AddedSources:
    """Store an upload, parse it into units (spec §5) and record it. It gives the new source
    ids: one, or two for a Coglossa export that carries a translation guide. A file that cannot
    be parsed is not kept. `data` is the content, or a binary file read from where it stands
    (the API passes the file Starlette spooled the upload to, so the body is never held in
    memory). `ocr` is `ingest.ocr`'s settings when it is auto: a PDF's scanned pages are read on
    this request, off the event loop (CRL-95). `max_units` is `ingest.max_units_per_source`: a
    file that gives more units is refused (CRL-177). `parsers` is the API's bounded pool, whose
    `ParsersBusyError` keeps nothing of the file (CRL-295); without it the file is parsed in the
    event loop's default executor.

    A file the project has already, by sha256 and kind, whatever its name, is neither stored
    nor parsed again: the answer is that source, `existing` (CRL-126). Two identical uploads at
    once both store and parse; the second to insert finds the first under the project's lock
    and removes its own file.

    `statement`: fields of what the analyst states about the source, checked by
    `check_statement` (CRL-138). They are set on the upload's first source, the file itself
    (not a Coglossa export's translation guide), and on that source when the project had the file
    already, as an edit would set them.

    `user`, who is signed in, is recorded as who uploaded each new source (CRL-319); a source the
    project had already keeps its first uploader."""
    name = display_name(filename)
    if not name:
        raise InvalidRequestError("the upload has no file name")
    if len(name) > _MAX_FILENAME:
        raise InvalidRequestError(f"the file name is longer than {_MAX_FILENAME} characters")
    if not coglossa_export:
        check_extension(name)
    if isinstance(data, bytes):
        empty = not data
    else:  # the spooled file of an upload may be on disk
        empty = await asyncio.to_thread(_nothing_left, data)
    if empty:
        raise IngestError(f"{name} is empty")
    kind = SourceKind.COGLOSSA_EXPORT if coglossa_export else SourceKind.FILE
    sha256 = await asyncio.to_thread(_sha256, data)
    async with db.session() as s:
        await runs.get_project(s, project_id)
        found = await runs.find_source(s, project_id, sha256, kind)
    if found:
        await _restate_existing(db, found[0], statement, user)
        return AddedSources(found, existing=True)
    source_id = uuid.uuid4()
    prefix = f"projects/{project_id}/sources/{source_id}/"
    key = prefix + safe_filename(name)
    try:
        await storage_call(storage.put, key, data)
        parse = asyncio.to_thread if parsers is None else parsers.run
        parsed = await parse(_parse_stored, storage, key, coglossa_export, ocr, max_units)
        first, notices = parsed[0]
        parsed[0] = (
            first.model_copy(
                update={"name": name, "stated": SourceStatement.model_validate(statement or {})}
            ),
            notices,
        )
        ids: list[uuid.UUID] = []
        async with db.session() as s, s.begin():
            await runs.lock_project(s, project_id)
            # an identical upload may have been inserted while this one was parsed
            if found := await runs.find_source(s, project_id, sha256, kind):
                raise _AlreadyThere(found)
            for i, (source, notices) in enumerate(parsed):
                row = await runs.add_source(
                    s,
                    project_id,
                    source,
                    storage_key=key,
                    source_id=source_id if i == 0 else None,
                    notices=notices,
                    uploaded_by=user,
                )
                ids.append(row.id)
    except _AlreadyThere as there:
        with contextlib.suppress(StorageError):
            await storage_call(storage.delete_prefix, prefix)
        await _restate_existing(db, there.ids[0], statement, user)
        return AddedSources(there.ids, existing=True)
    except BaseException:
        with contextlib.suppress(StorageError):  # nothing points at the file
            await storage_call(storage.delete_prefix, prefix)
        raise
    return AddedSources(ids)


async def _restate_existing(
    db: Database, source_id: uuid.UUID, statement: Mapping[str, str] | None, user: str | None
) -> None:
    """An upload of a file the project has already sets the statement given with it on that
    source (CRL-138), as an edit would."""
    if not statement:
        return
    async with db.session() as s, s.begin():
        row = await runs.get_source(s, source_id, lock=True)
        await runs.set_source_statement(s, source_id, _restated(row, statement), by=user)


async def add_source(
    db: Database,
    storage: Storage,
    project_id: uuid.UUID,
    filename: str,
    data: bytes | BinaryIO,
    *,
    coglossa_export: bool = False,
    ocr: OcrSettings | None = None,
    max_units: int = MAX_UNITS,
    statement: Mapping[str, str] | None = None,
    user: str | None = None,
) -> list[uuid.UUID]:
    """`store_source`'s ids: the new sources, or the ones the project has for this file."""
    added = await store_source(
        db,
        storage,
        project_id,
        filename,
        data,
        coglossa_export=coglossa_export,
        ocr=ocr,
        max_units=max_units,
        statement=statement,
        user=user,
    )
    return added.ids


# ---------------------------------------------------------------- runs


async def _create_run(
    db: Database,
    storage: Storage,
    cfg: CorelataConfig,
    prompts: PromptLibrary,
    req: RunRequest,
    *,
    pack_name: str,
    pack_hash_: str,
    pack_snapshot: dict[str, Any],
    profile: str | None,
    reference: bytes | None,
    session: AsyncSession | None = None,
) -> uuid.UUID:
    """The run row, its ordered sources and, when the profile has one, a copy of the reference
    document under runs/<id>/ so the run renders with the template it was queued with. With
    `session` the rows join the caller's transaction (a return, R-M15-3) and the caller removes
    runs/<id>/ if that transaction does not commit; without one they commit here."""
    run_id = uuid.uuid4()
    key = f"runs/{run_id}/reference.docx" if reference is not None else None

    async def insert(s: AsyncSession) -> None:
        if req.parent_run_id is not None:
            parent = await runs.get_run(s, req.parent_run_id)
            if parent.project_id != req.project_id:
                raise InvalidRequestError(
                    f"parent run {req.parent_run_id} belongs to another project"
                )
        if req.kind is RunKind.REPORT:
            await _check_statements(s, req, Lexicon.model_validate(pack_snapshot["lexicon"]))
        change_check = await _change_check(s, req)
        await runs.create_run(
            s,
            project_id=req.project_id,
            value_statement=req.value_statement.strip(),
            profile=profile,
            max_iterations=(
                0  # a check has no revision loop (R-CRL94-7), as its trace says
                if req.kind is RunKind.CHECK
                else cfg.pipeline.max_iterations
                if req.max_iterations is None
                else req.max_iterations
            ),
            extra_guidance=req.extra_guidance,
            config_hash=config_hash(cfg),
            config_snapshot=cfg.model_dump(mode="json"),
            pack_name=pack_name,
            pack_hash=pack_hash_,
            pack_snapshot=pack_snapshot,
            prompt_versions=prompts.versions(
                check_prompt_ids() if req.kind is RunKind.CHECK else run_prompt_ids()
            ),
            corelata_version=__version__,
            docx_reference_key=key,
            parent_run_id=req.parent_run_id,
            source_ids=req.source_ids,
            run_id=run_id,
            kind=req.kind.value,
            report_source_id=req.report_source_id,
            reviewer_findings=req.reviewer_findings,
            derived_from_run_id=req.derived_from_run_id,
            change_check=change_check,
            started_by=req.started_by,
        )

    try:
        if key is not None:
            await storage_call(storage.put, key, reference)
        if session is not None:
            await insert(session)
        else:
            async with db.session() as s, s.begin():
                await insert(s)
    except BaseException:
        if key is not None:
            with contextlib.suppress(StorageError):
                await storage_call(storage.delete_prefix, f"runs/{run_id}/")
        raise
    return run_id


async def _change_check(s: AsyncSession, req: RunRequest) -> ChangeCheck | None:
    """The check of new sources an update run names (CRL-317), copied for its trace: a completed
    one of the same project, whose sources the run reads, so every passage the check cites is a
    passage of the run's own sources."""
    if req.change_check_id is None:
        return None
    row = await discoveries.get(s, req.change_check_id)
    if row.project_id != req.project_id:
        raise InvalidRequestError(f"change check {row.id} belongs to another project")
    check = await discoveries.change_check(s, row.id)
    if check is None:
        raise InvalidRequestError(f"{row.id} is not a completed check of new sources")
    given = {str(i) for i in req.source_ids}
    if missing := [c.name for c in check.sources if c.source_id not in given]:
        raise InvalidRequestError(
            f"the run must read every source of the change check; missing: {', '.join(missing)}"
        )
    return check


async def _check_statements(s: AsyncSession, req: RunRequest, lexicon: Lexicon) -> None:
    """What the analyst states about each of the run's sources must fit the lexicon the run
    snapshots (CRL-138): a profile may allow a descriptor the run's profile does not. Every
    source must state a handling marking when the pack orders its markings or another of the
    run's sources states one (CRL-169); the error names each that does not."""
    rows = {r.id: r for r in await runs.list_sources(s, req.project_id)}
    named = [
        (f"source {row.name}", SourceStatement.model_validate(row.stated or {}))
        for sid in req.source_ids
        if (row := rows.get(sid)) is not None
    ]
    errors = [error for name, stated in named for error in statement_errors(stated, lexicon, name)]
    errors += missing_marking_errors(named, lexicon)
    if errors:
        raise InvalidRequestError("; ".join([*errors, "change the source or the profile"]))


def _validate(req: RunRequest) -> None:
    if req.kind is RunKind.CHECK:
        if req.report_source_id is None:
            raise InvalidRequestError("a check needs report_source_id, the report to check")
        if req.report_source_id in req.source_ids:
            raise InvalidRequestError("the report to check cannot also be one of its sources")
        if req.parent_run_id is not None:
            raise InvalidRequestError("a check has no parent run")
        if req.change_check_id is not None:
            raise InvalidRequestError("change_check_id is for a report run (kind: report)")
    elif req.report_source_id is not None:
        raise InvalidRequestError("report_source_id is for a check (kind: check)")
    elif req.derived_from_run_id is not None:
        raise InvalidRequestError("derived_from_run_id is for a check (kind: check)")
    elif not req.value_statement.strip():
        raise InvalidRequestError("a run needs a value statement")
    check_run_text(req.value_statement, req.extra_guidance)
    if not req.source_ids and req.derived_from_run_id is None:
        raise InvalidRequestError("a run needs at least one source")
    if len(set(req.source_ids)) != len(req.source_ids):
        raise InvalidRequestError("a source may be listed only once")
    if req.max_iterations is not None and not 0 <= req.max_iterations <= 10:
        raise InvalidRequestError("max_iterations must be between 0 and 10")


async def start_run(
    db: Database,
    storage: Storage,
    queue: JobQueue,
    cfg: CorelataConfig,
    prompts: PromptLibrary,
    req: RunRequest,
) -> uuid.UUID:
    """Snapshot the pack, store the run and queue it (spec §7.2 `created`)."""
    _validate(req)
    if req.derived_from_run_id is not None:
        return await _start_edited_check(db, storage, queue, cfg, prompts, req)
    # off the event loop: it reads the packs directory and the reference document (CRL-113)
    pack, reference = await asyncio.to_thread(_run_pack_and_reference, cfg, req.profile)
    run_id = await _create_run(
        db,
        storage,
        cfg,
        prompts,
        req,
        pack_name=pack.name,
        pack_hash_=pack_hash(pack),
        pack_snapshot=pack.model_dump(mode="json"),
        profile=pack.profile,
        reference=reference,
    )
    await _defer_run(db, queue, run_id, summarise_again=req.summarise_again)
    return run_id


async def _start_edited_check(
    db: Database,
    storage: Storage,
    queue: JobQueue,
    cfg: CorelataConfig,
    prompts: PromptLibrary,
    req: RunRequest,
) -> uuid.UUID:
    """A check of a report the analyst edited after delivery (CRL-168): the run that delivered
    it must be a completed report run of the same project, and the check takes its sources (in
    its order, so the carried claims' evidence refs still name the same units), its statement
    unless one is given, its profile and its pack snapshot, as a return's rerun does. Every
    refusal is a 422."""
    assert req.derived_from_run_id is not None
    async with db.session() as s:
        delivered = await runs.get_run(s, req.derived_from_run_id)
        source_ids = await runs.run_source_ids(s, delivered.id)
    if delivered.project_id != req.project_id:
        raise InvalidRequestError(f"run {delivered.id} belongs to another project")
    if delivered.kind != RunKind.REPORT.value or not delivered.report:
        raise InvalidRequestError(
            f"run {delivered.id} delivered no report of its own; only a completed report run's "
            "edited report is checked against it"
        )
    if len(source_ids) != len(delivered.report.get("sources", [])):
        raise InvalidRequestError(
            f"a source of run {delivered.id} was deleted since; check the edited report without "
            "derived_from_run_id"
        )
    if req.source_ids and req.source_ids != source_ids:
        raise InvalidRequestError(
            f"a check of an edited report uses the sources of run {delivered.id}, in its order; "
            "leave source_ids out"
        )
    if req.report_source_id in source_ids:
        raise InvalidRequestError("the report to check cannot also be one of its sources")
    if req.profile is not None and req.profile != delivered.profile:
        raise InvalidRequestError(
            f"a check of an edited report uses the profile of run {delivered.id}"
        )
    reference = (
        await storage_call(storage.get, delivered.docx_reference_key)
        if delivered.docx_reference_key
        else None
    )
    req = replace(
        req,
        source_ids=source_ids,
        value_statement=req.value_statement.strip() or delivered.value_statement,
        profile=delivered.profile,
    )
    run_id = await _create_run(
        db,
        storage,
        cfg,
        prompts,
        req,
        pack_name=delivered.pack_name,
        pack_hash_=delivered.pack_hash,
        pack_snapshot=delivered.pack_snapshot,
        profile=delivered.profile,
        reference=reference,
    )
    await _defer_run(db, queue, run_id, summarise_again=req.summarise_again)
    return run_id


def _run_pack_and_reference(
    cfg: CorelataConfig, profile: str | None
) -> tuple[ResolvedPack, bytes | None]:
    """The pack a run snapshots and its profile's reference document, if it has one. PackError
    for an unknown or draft profile."""
    pack = load_run_pack(cfg, profile)
    path = pack.docx_reference_path
    return pack, path.read_bytes() if path is not None else None


async def cancel_run(
    db: Database, run_id: uuid.UUID, *, stalled_after_s: float = STALLED_AFTER_S
) -> RunState:
    """Ask a run to stop. A run nothing is executing yet ends at once. So does a run whose job
    was taken by a worker that is gone, its heartbeat `stalled_after_s` old or its worker row
    deleted (R-M17-2): the job is closed as aborted in the same transaction, so it never runs
    again, and should that worker still be alive it stops at its next write (`RunEnded` in the
    worker). A run a live worker holds stops at its next stage boundary (the pipeline polls the
    flag). Returns the state after the call. Callers with a configuration pass
    `worker.stalled_after_s`."""
    async with db.session() as s, s.begin():
        run = await runs.get_run(s, run_id, lock=True)
        state = RunState(run.state)
        if state in TERMINAL_STATES:
            raise InvalidRunStateError(f"run {run_id} is already {state.value}")
        run.cancel_requested = True
        ends_now = state is RunState.CREATED or await runs.close_abandoned_job(
            s, run_id, stalled_after_s=stalled_after_s
        )
        if ends_now:
            run.state = RunState.CANCELLED.value
            run.finished_at = await runs.db_now(s)
        await runs.notify_run(s, run_id)  # the flag shows on the progress page at once
        if ends_now:
            await reruns_ended(s, [run_id])
        return RunState(run.state)


# A rerun that ends in one of these produced no report to review, so its return is not spent
# (R-M15-1, R-M15-9): the run can be returned, or accepted, again.
FREED_BY = TERMINAL_STATES - {RunState.COMPLETED}

Reruns = dict[uuid.UUID, tuple[RunState, str | None]]


async def _store_review_state(s: AsyncSession, run_id: uuid.UUID) -> None:
    """Recompute the decision from the events and reruns this transaction sees and store it on
    the run (CRL-17, R-M10-1, R-M15-2): two indexed reads per review, none per progress read. The
    row lock comes first, so a concurrent review of the same run waits and then sees this one's
    events."""
    await runs.lock_run(s, run_id)
    events = await runs.load_review_events(s, run_id)
    state = _review_state(events, await _reruns(s, events))
    await runs.set_review_state(s, run_id, state.model_dump(mode="json") if state else None)


async def _reruns(s: AsyncSession, events: list[ReviewEvent]) -> Reruns:
    return await runs.rerun_states(s, [e.child_run_id for e in events if e.child_run_id])


async def reruns_ended(
    s: AsyncSession, run_ids: list[uuid.UUID], *, tolerate: bool = False
) -> None:
    """The runs in `run_ids` reached a terminal state in this transaction: recompute each one's
    parent's stored decision and announce the parent (R-M15-2), so an open Review page sees the
    rerun's fate. Call it after the runs' own writes, with their row locks held; the parents'
    locks come second, in sorted order, and no path holds a parent's lock while it waits for a
    child's (R-M15-10). A run without a parent costs one read. With `tolerate` (the orphan
    sweep, whose one transaction must not stall on one bad parent, R-M15-21) each parent runs in
    its own savepoint: a parent that cannot be recomputed is logged and skipped, but a lost
    connection still propagates (R-M14-15)."""
    for parent in await runs.parent_ids(s, run_ids):
        if not tolerate:
            await _store_review_state(s, parent)
            await runs.notify_run(s, parent)
            continue
        try:
            async with s.begin_nested():
                await _store_review_state(s, parent)
                await runs.notify_run(s, parent)
        except Exception as e:
            if isinstance(e, DBAPIError) and e.connection_invalidated:
                raise
            log.warning(
                "sweep: could not record a rerun's end on run %s: %s", parent, error_reason(e)
            )


def _live_return(events: list[ReviewEvent], reruns: Reruns) -> ReviewEvent | None:
    """The return that spends the run's one return (R-M8-1 as R-M15-1 reads it): the newest
    return whose rerun is being created, still running, or completed."""
    for event in reversed(events):
        if event.action != ReviewAction.RETURN.value:
            continue
        rerun = reruns.get(event.child_run_id) if event.child_run_id else None
        if rerun is None or rerun[0] not in FREED_BY:
            return event
    return None


async def review_run(
    db: Database,
    storage: Storage,
    queue: JobQueue,
    cfg: CorelataConfig,
    prompts: PromptLibrary,
    run_id: uuid.UUID,
    action: ReviewAction,
    *,
    note: str = "",
    actor: str | None = None,
    started_by: str | None = None,
) -> uuid.UUID | None:
    """Spec §10.1 review: `accept` records the decision; `return` records it and creates a
    linked run (`parent_run_id`) over the same sources, statement and pack snapshot, with the
    note appended to the writer guidance; `started_by` is recorded as who started that run
    (CRL-319). Returns the new run's id for a return. A run whose
    rerun ended without a report can be returned again (R-M15-1); a run whose stored decision
    is an accept cannot be returned (R-M16-1). The rerun, the return event and the stored
    decision commit in one transaction under the run's row lock (R-M15-3): a second return, or
    a return racing an accept, waits for the lock and then sees the other's decision, and an
    interrupted return leaves nothing behind unless its commit landed. A rerun left without a
    queued job (a cancellation during `_defer_run`, after the commit) stays CREATED and spends
    the return until the orphan sweep fails it, which frees the return."""
    if len(note) > GUIDANCE_MAX_LENGTH:
        raise InvalidRequestError(f"a review note is at most {GUIDANCE_MAX_LENGTH} characters")
    child: uuid.UUID | None = None
    try:
        async with db.session() as s, s.begin():
            run = await runs.get_run(s, run_id, lock=True)
            if RunState(run.state) is not RunState.COMPLETED:
                raise InvalidRunStateError(
                    f"run {run_id} is {run.state}; only a completed run can be reviewed"
                )
            if run.kind == RunKind.CHECK.value:
                # R-CRL94-6: a check reports on someone else's report; there is no writer to
                # return it to and nothing of Corelata's to accept.
                raise InvalidRunStateError(
                    f"run {run_id} is a check; a check is not accepted or returned"
                )
            report = Report.model_validate(run.report) if run.report else None
            marks = await runs.load_review_marks(s, run_id) if report is not None else []
            if action is ReviewAction.ACCEPT:
                if report is not None and _review_rules(run).require_key_judgments_checked:
                    # CRL-139: the profile's opt-in; read under the row lock, so a mark that
                    # commits while this accept waits is counted
                    blockers = accept_blockers(report, marks)
                    if blockers:
                        raise ConflictError(
                            f"run {run_id} cannot be accepted yet: its profile requires every "
                            f"key-judgment claim checked and none disputed "
                            f"({'; '.join(blockers)})"
                        )
                await runs.add_review_event(s, run_id, action.value, note, actor, None)
                await _store_review_state(s, run_id)
                return None
            findings = disputed_findings(report, marks) if report is not None else []
            if not note.strip() and not findings:
                raise InvalidRequestError(
                    "a return needs a note for the writer, or a claim marked disputed"
                )
            if (run.review_state or {}).get("decision") == ReviewDecision.ACCEPTED.value:
                # An accept is the reviewer's final word on the report, which may already have
                # gone out (CRL-21, R-M16-1). Read under the row lock, so an accept that commits
                # while this return waits for the lock is seen here.
                raise ConflictError(f"run {run_id} was accepted; start a new run to change it")
            events = await runs.load_review_events(s, run_id)
            earlier = _live_return(events, await _reruns(s, events))
            if earlier is not None:
                if earlier.child_run_id is None:
                    raise ConflictError(
                        f"run {run_id} is being returned; its rerun is not ready yet"
                    )
                raise ConflictError(
                    f"run {run_id} was already returned; its rerun is {earlier.child_run_id}. "
                    "Return that run to iterate again"
                )
            guidance = (
                f"{run.extra_guidance}\nReviewer note: {note.strip()}".strip()
                if note.strip()
                else run.extra_guidance
            )
            if len(guidance) > RUN_GUIDANCE_MAX_LENGTH:
                raise InvalidRequestError(GUIDANCE_CAP_MESSAGE)
            reference = (
                await storage_call(storage.get, run.docx_reference_key)
                if run.docx_reference_key
                else None
            )
            child = await _create_run(
                db,
                storage,
                cfg,
                prompts,
                RunRequest(
                    project_id=run.project_id,
                    source_ids=await runs.run_source_ids(s, run_id),
                    value_statement=run.value_statement,
                    profile=run.profile,
                    max_iterations=run.max_iterations,
                    extra_guidance=guidance,
                    parent_run_id=run_id,
                    reviewer_findings=findings,
                    started_by=started_by,
                ),
                pack_name=run.pack_name,
                pack_hash_=run.pack_hash,
                pack_snapshot=run.pack_snapshot,
                profile=run.profile,
                reference=reference,
                session=s,
            )
            await runs.add_review_event(s, run_id, action.value, note, actor, child)
            await _store_review_state(s, run_id)
    except BaseException:
        # Nothing committed, so the database has nothing to undo. The rerun's copy of the
        # reference document goes in a thread that storage_call waits for even when cancelled,
        # so no CancelledError can stop it half way (R-M15-3, R-M19-4).
        if child is not None:
            with contextlib.suppress(StorageError):
                await storage_call(storage.delete_prefix, f"runs/{child}/")
        raise
    await _defer_run(db, queue, child)
    return child


def _review_rules(run: Run) -> ProfileReview:
    """The review settings of the profile the run snapshotted (CRL-139); none before them."""
    return ProfileReview.model_validate(run.pack_snapshot.get("review") or {})


def _marks_closed(run: Run) -> str | None:
    """Why the run's review marks can no longer change (CRL-139), or None while they can: they
    can exactly while Accept and Return are offered, so not once the run is accepted, nor while
    a return's revision is being written or has its report (the disputed claims went to it)."""
    if run.kind == RunKind.CHECK.value:
        return f"run {run.id} is a check; its claims are not reviewed"
    review = run.review_state or {}
    if review.get("decision") == ReviewDecision.ACCEPTED.value:
        return f"run {run.id} was accepted; its review marks can no longer change"
    if review.get("decision") == ReviewDecision.RETURNED.value and (
        review.get("child_state") is None or RunState(review["child_state"]) not in FREED_BY
    ):
        return (
            f"run {run.id} was returned; mark the claims of its revision "
            f"{review.get('child_run_id') or ''}".rstrip()
        )
    return None


async def _marks_of(s: AsyncSession, run: Run) -> ReviewMarks:
    if RunState(run.state) is not RunState.COMPLETED or not run.report:
        raise InvalidRunStateError(f"run {run.id} has no report (state {run.state})")
    return marks_view(
        Report.model_validate(run.report),
        await runs.load_review_marks(s, run.id),
        editable=_marks_closed(run) is None,
        require_key_judgments_checked=_review_rules(run).require_key_judgments_checked,
    )


async def review_marks(db: Database, run_id: uuid.UUID) -> ReviewMarks:
    """`GET /api/runs/{id}/marks` (CRL-139): each claim's mark and the counts. 409 while the run
    has no report."""
    async with db.session() as s:
        return await _marks_of(s, await runs.get_run(s, run_id))


async def mark_claim(
    db: Database,
    run_id: uuid.UUID,
    claim_id: str,
    mark: ClaimMark,
    *,
    comment: str = "",
    actor: str | None = None,
) -> ReviewMarks:
    """Mark a claim of the delivered report checked or disputed (CRL-139). The mark is added
    under the run's row lock, which an accept also takes, so no mark lands after an accept: a
    mark on an accepted run (or a returned one, `_marks_closed`) is a ConflictError. A claim the
    report does not have is a NotFoundError."""
    if len(comment) > GUIDANCE_MAX_LENGTH:
        raise InvalidRequestError(f"a review comment is at most {GUIDANCE_MAX_LENGTH} characters")
    async with db.session() as s, s.begin():
        run = await runs.get_run(s, run_id, lock=True)
        if RunState(run.state) is not RunState.COMPLETED or not run.report:
            raise InvalidRunStateError(f"run {run_id} has no report (state {run.state})")
        if (closed := _marks_closed(run)) is not None:
            raise ConflictError(closed)
        report = Report.model_validate(run.report)
        if all(c.id != claim_id for c in report.claims):
            raise runs.NotFoundError(f"claim {claim_id} is not in the report of run {run_id}")
        await runs.add_review_mark(s, run_id, claim_id, mark.value, comment.strip(), actor)
        return await _marks_of(s, run)


def _review_state(events: list[ReviewEvent], reruns: Reruns) -> ReviewState | None:
    """The decision the review events amount to, given each rerun's state and error (`reruns`,
    by run id). A live return (its rerun being created, running or completed) wins over any
    accept; otherwise the latest event decides, so an accept after a failed rerun is "accepted",
    and a return whose rerun failed, with nothing after it, is "returned" with the rerun's fate.
    None when nobody reviewed the run."""
    if not events:
        return None
    chosen = _live_return(events, reruns) or events[-1]
    if chosen.action == ReviewAction.ACCEPT.value:
        return ReviewState(decision=ReviewDecision.ACCEPTED, at=chosen.at, actor=chosen.actor)
    rerun = reruns.get(chosen.child_run_id) if chosen.child_run_id else None
    state, error = rerun if rerun is not None and rerun[0] in TERMINAL_STATES else (None, None)
    return ReviewState(
        decision=ReviewDecision.RETURNED,
        at=chosen.at,
        actor=chosen.actor,
        child_run_id=str(chosen.child_run_id) if chosen.child_run_id else None,
        child_state=state,
        child_error=error,
        note=chosen.note,
    )


def _progress(
    run: Run, stages: list, source_ids: list[uuid.UUID], *, worker_gone: bool = False
) -> RunProgress:
    return RunProgress(
        run_id=str(run.id),
        project_id=str(run.project_id),
        parent_run_id=str(run.parent_run_id) if run.parent_run_id else None,
        kind=RunKind(run.kind),
        report_source_id=str(run.report_source_id) if run.report_source_id else None,
        derived_from_run_id=str(run.derived_from_run_id) if run.derived_from_run_id else None,
        state=RunState(run.state),
        status=run.status,
        value_statement=run.value_statement,
        extra_guidance=run.extra_guidance,
        profile=run.profile,
        source_ids=[str(i) for i in source_ids],
        iteration=run.iteration,
        max_iterations=run.max_iterations,
        stages=stages,
        usage=Usage.model_validate(run.token_usage) if run.token_usage else None,
        cancel_requested=run.cancel_requested,
        worker_gone=worker_gone,
        waiting=(
            ModelWait.model_validate(run.model_wait)
            if run.model_wait and not worker_gone and RunState(run.state) not in TERMINAL_STATES
            else None
        ),
        attempts=run.attempts,
        error=run.error,
        export_error=run.export_error,
        review=ReviewState.model_validate(run.review_state) if run.review_state else None,
        started_by=run.started_by,
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
    )


async def run_progress(
    db: Database, run_id: uuid.UUID, *, stalled_after_s: float = STALLED_AFTER_S
) -> RunProgress:
    """The run as the progress page shows it. A run not yet ended costs one extra read, of
    whether the worker that took it is gone (`RunProgress.worker_gone`, CRL-49, CRL-69); callers
    with a configuration pass `worker.stalled_after_s`, as for `cancel_run`."""
    async with db.session() as s:
        run = await runs.get_run_brief(s, run_id)
        live = RunState(run.state) not in TERMINAL_STATES
        gone = live and await runs.has_abandoned_job(s, run_id, stalled_after_s=stalled_after_s)
        # The decision is stored on the run by review_run (CRL-17, R-M10-1); review_event is
        # never read here.
        stages = await runs.load_stages(s, run_id, with_coverage=False)  # CRL-219
        return _progress(run, stages, await runs.run_source_ids(s, run_id), worker_gone=gone)


def _summary(run: Run) -> RunSummary:
    review = run.review_state or {}
    return RunSummary(
        run_id=str(run.id),
        project_id=str(run.project_id),
        parent_run_id=str(run.parent_run_id) if run.parent_run_id else None,
        kind=RunKind(run.kind),
        state=RunState(run.state),
        status=run.status,
        value_statement=run.value_statement,
        profile=run.profile,
        iteration=run.iteration,
        max_iterations=run.max_iterations,
        created_at=run.created_at,
        finished_at=run.finished_at,
        review_decision=review.get("decision"),
        review_child_state=review.get("child_state"),
        started_by=run.started_by,
    )


async def list_runs(
    db: Database,
    project_id: uuid.UUID,
    *,
    limit: int = 100,
    before: tuple[datetime, uuid.UUID] | None = None,
    started_by: str | None = None,
) -> list[RunSummary]:
    """A project's runs, newest first; `before` (from `parse_run_cursor`) starts after that run,
    and `started_by` keeps only the runs that user started (CRL-319)."""
    async with db.session() as s:
        await runs.get_project(s, project_id)
        found = await runs.list_runs(
            s, project_id, limit=limit, before=before, started_by=started_by
        )
        return [_summary(r) for r in found]


def run_cursor(run: RunSummary) -> str:
    """The cursor that pages after `run` (CRL-24, R-M14-1): `<created_at>|<run_id>`, the time in
    ISO-8601 UTC to the microsecond, as Postgres stores it."""
    stamp = run.created_at.astimezone(UTC).isoformat(timespec="microseconds")
    return f"{stamp.replace('+00:00', 'Z')}|{run.run_id}"


def parse_run_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    """`run_cursor`'s inverse. Anything else is an InvalidRequestError (HTTP 422)."""
    stamp, _, run_id = cursor.rpartition("|")
    try:
        created_at = datetime.fromisoformat(stamp)
        if created_at.tzinfo is None:
            raise ValueError("no time zone")
        return created_at, uuid.UUID(run_id)
    except ValueError:
        raise InvalidRequestError(
            "invalid cursor 'before': pass the next_before of the previous page"
        ) from None


async def stored_export(
    db: Database, storage: Storage, run_id: uuid.UUID, name: str
) -> bytes | None:
    """One of the worker's stored renders (`trace.json`, `report.docx`, ...), or None when the run
    has not stored one by that name. Reads the file off the event loop."""
    async with db.session() as s:
        await runs.get_run(s, run_id)
        row = next((r for r in await runs.list_exports(s, run_id) if r.name == name), None)
    if row is None:
        return None
    content = await storage_call(storage.get, row.storage_key)
    if name != "trace.json":
        return content
    async with db.session() as s:
        marks = await runs.load_review_marks(s, run_id)
    if not marks:
        return content  # as stored, byte for byte
    return await asyncio.to_thread(_with_marks, content, marks)


def _with_marks(trace: bytes, marks: list[ReviewMark]) -> bytes:
    """The stored trace with the run's review marks (CRL-139), which are made after the worker
    stored it; the rest of the trace is unchanged."""
    data = json.loads(trace)
    data["review_marks"] = [m.model_dump(mode="json") for m in marks]
    return dump_json(data).encode("utf-8")


async def production_marks(db: Database, run_id: uuid.UUID) -> int:
    """How many review marks the run's "How this report was produced" section counts, 0 when its
    profile has no such section (CRL-139): with any, the stored renders are out of date."""
    async with db.session() as s:
        return await runs.production_marks(s, run_id)


async def get_run_record(
    db: Database, run_id: uuid.UUID, *, with_io: bool = True, with_coverage: bool = True
) -> RunRecord:
    """`with_io=False` leaves the model calls' stored request and response unread (CRL-103);
    `with_coverage=False` the `rendering` output's coverage lists, which no render reads
    (CRL-219)."""
    async with db.session() as s:
        return await records.load_record(s, run_id, with_io=with_io, with_coverage=with_coverage)


async def get_findings(db: Database, run_id: uuid.UUID) -> list[Finding]:
    """Every audit finding of the run, all iterations, from the finding rows alone (CRL-103);
    only a run with none is looked up, so an unknown run is still a NotFoundError."""
    async with db.session() as s:
        found = await runs.load_findings(s, run_id)
        if not found:
            await runs.require_run(s, run_id)
        return found


async def get_run_trace(db: Database, run_id: uuid.UUID) -> RunTrace:
    """`GET /api/runs/{id}/trace`: the record without the model calls' stored request and
    response (CRL-103), and without the sources' units (CRL-124) and the coverage lists
    (CRL-219), which the database counts; the trace is built off the event loop."""
    async with db.session() as s:
        record = await records.load_record(
            s, run_id, with_io=False, with_units=False, with_coverage=False
        )
        units = await records.unit_counts(s, run_id)
        coverage = await records.coverage_counts(s, run_id)
        # CRL-233: the units the ranking lists alone, for their first lines
        ranking = ranking_of(record.stages)
        refs = ranked_refs(ranking)
        sources = await records.load_sources(s, run_id, refs=refs) if refs else []
    return await asyncio.to_thread(
        run_trace, record, units, coverage=coverage, ranked=ranked_texts(ranking, sources)
    )


async def source_passages(
    db: Database,
    run_id: uuid.UUID,
    source_id: str,
    which: Literal["read", "not_read"],
    *,
    offset: int,
    limit: int,
) -> SourcePassages:
    """One page of a source's uncited passages (CRL-213) in the order its coverage lists them,
    each with its text: the page's slice of that source's list alone, cut in the database, then
    the page's units alone (CRL-124). NotFoundError for an unknown run, and for a run or source
    with no coverage (a check, a run that delivered no report, a run from before CRL-213)."""
    async with db.session() as s:
        await runs.require_run(s, run_id)
        page = await records.coverage_page(s, run_id, source_id, which, offset=offset, limit=limit)
        if page is None:
            raise runs.NotFoundError(f"run {run_id} has no passage coverage for source {source_id}")
        units: dict[str, tuple[str, str]] = {}
        if page.items:
            for source in await records.load_sources(s, run_id, refs=[p.ref for p in page.items]):
                units |= {f"{source.id}/{u.id}": (u.locator, u.text) for u in source.units}
    return SourcePassages(
        source_id=source_id,
        which=which,
        total=page.total,
        offset=offset,
        ordered_by=page.ordered_by,
        items=[
            PassageView(
                ref=p.ref,
                locator=units[p.ref][0],
                text=units[p.ref][1],
                score=p.score,
                why=getattr(p, "why", None),
            )
            for p in page.items
            if p.ref in units
        ],
    )


async def passage_context(
    db: Database, run_id: uuid.UUID, source_id: str, unit_id: str, *, before: int, after: int
) -> PassageContext:
    """The passages around one passage of a run's source (CRL-315), from the stored units alone:
    a check run and a run from before CRL-315 have them too. NotFoundError for an unknown run,
    source or passage."""
    async with db.session() as s:
        await runs.require_run(s, run_id)
        found = await records.passage_context(
            s, run_id, source_id, unit_id, before=before, after=after
        )
    if found is None:
        raise runs.NotFoundError(f"run {run_id} has no passage {source_id}/{unit_id}")
    return found


async def get_claim_provenance(db: Database, run_id: uuid.UUID, claim_id: str) -> ClaimProvenance:
    """A claim of the delivered report with its evidence units, from the report and the units the
    claim cites alone (CRL-103, CRL-124). InvalidRunStateError while the run has no report;
    TraceError for a claim the report does not have."""
    async with db.session() as s:
        state, report = await records.load_report(s, run_id)
        if report is None:
            raise InvalidRunStateError(f"run {run_id} has no report (state {state.value})")
        claim = next((c for c in report.claims if c.id == claim_id), None)
        refs = claim.evidence if claim is not None else []
        sources = await records.load_sources(s, run_id, refs=refs)
    return report_claim_provenance(str(run_id), report, sources, claim_id)


async def reference_document(db: Database, storage: Storage, run_id: uuid.UUID) -> bytes | None:
    """The DOCX reference the run was queued with, or None when its profile names none."""
    async with db.session() as s:
        run = await runs.get_run(s, run_id)
    if not run.docx_reference_key:
        return None
    return await storage_call(storage.get, run.docx_reference_key)


# ---------------------------------------------------------------- discovery (spec §7.1)


async def start_discovery(
    db: Database,
    queue: JobQueue,
    project_id: uuid.UUID,
    source_ids: list[uuid.UUID],
    audience_hint: str = "",
    *,
    kind: DiscoveryKind = DiscoveryKind.STATEMENTS,
    max_reports: int = 0,
) -> uuid.UUID:
    """Queue a discovery over the chosen sources. It never starts a run by itself. With kind
    `changes` (CRL-317) it checks them against the project's accepted reports: refused when the
    project has none, or when `max_reports` (`pipeline.prior_judgments.max_reports`) is 0."""
    if kind is DiscoveryKind.CHANGES:
        if audience_hint.strip():
            raise InvalidRequestError("audience_hint is for a discovery of kind `statements`")
        if max_reports == 0:
            raise InvalidRequestError(
                "accepted reports are not read on this deployment: "
                "pipeline.prior_judgments.max_reports is 0"
            )
    if not source_ids:
        raise InvalidRequestError("a discovery needs at least one source")
    if len(set(source_ids)) != len(source_ids):
        raise InvalidRequestError("a source may be listed only once")
    async with db.session() as s, s.begin():
        if kind is DiscoveryKind.CHANGES and not await runs.accepted_reports(
            s, project_id, limit=1
        ):
            raise InvalidRequestError("the project has no accepted report to check against")
        row = await discoveries.create(
            s,
            project_id=project_id,
            source_ids=source_ids,
            audience_hint=audience_hint.strip(),
            kind=kind,
        )
    await _defer_discovery(db, queue, row.id)
    return row.id


def _duration(seconds: float) -> str:
    if seconds % 60 == 0:
        minutes = int(seconds // 60)
        return f"{minutes} minute{'' if minutes == 1 else 's'}"
    if seconds == int(seconds):
        return f"{int(seconds)} seconds"
    return f"{seconds:f}".rstrip("0") + " seconds"  # never an exponent


def discovery_deadline_error(deadline_s: float) -> str:
    """What a discovery past its work limit records as its error; the New run screen shows it."""
    return (
        f"Discovery did not finish within {_duration(deadline_s)} and was stopped. "
        "Start a new discovery."
    )


def discovery_start_error(start_deadline_s: float) -> str:
    """What a discovery no worker claimed within its start limit records as its error."""
    return (
        f"Discovery did not start within {_duration(start_deadline_s)} and was stopped: the "
        "worker was stopped or busy with runs. Start a new discovery."
    )


async def expire_discoveries(
    s: AsyncSession,
    *,
    start_deadline_s: float,
    deadline_s: float,
    discovery_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """Fail every discovery past the limit that applies to it (only `discovery_id`, when given),
    with that limit's error; returns the ids it failed (R-M17-26)."""
    return await discoveries.expire(
        s,
        start_deadline_s=start_deadline_s,
        deadline_s=deadline_s,
        start_error=discovery_start_error(start_deadline_s),
        error=discovery_deadline_error(deadline_s),
        discovery_id=discovery_id,
    )


async def run_changes(db: Database, run_id: uuid.UUID) -> ChangeCheckResult | None:
    """What the newest completed check of new sources found for this run's accepted report
    (CRL-317, `discoveries.latest_changes`)."""
    async with db.session() as s:
        run = await runs.get_run_brief(s, run_id)
        return await discoveries.latest_changes(s, run.project_id, run_id)


async def get_discovery(
    db: Database,
    discovery_id: uuid.UUID,
    *,
    deadline_s: float = DISCOVERY_DEADLINE_S,
    start_deadline_s: float = DISCOVERY_START_DEADLINE_S,
) -> DiscoveryView:
    """The discovery as stored, after failing it if it is past the limit that applies and not
    ended (R-M17-1, R-M17-26), on the database's clock: `created_at` + `start_deadline_s` while
    no worker has claimed it, `started_at` + `deadline_s` once one has. The limits hold whenever
    anyone reads, with or without a worker. Callers with a configuration pass
    `worker.discovery_deadline_s` and `worker.discovery_start_deadline_s`."""
    async with db.session() as s:
        async with s.begin():
            await expire_discoveries(
                s,
                start_deadline_s=start_deadline_s,
                deadline_s=deadline_s,
                discovery_id=discovery_id,
            )
        return await discoveries.view(
            s, discovery_id, deadline_s=deadline_s, start_deadline_s=start_deadline_s
        )
