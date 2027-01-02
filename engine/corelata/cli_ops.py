"""CLI commands for the queued deployment (spec §10.2): `migrate`, `worker`, and (Tasks 9 and
10) the run lifecycle and `doctor`. They talk to Postgres; `corelata run FILES` without
`--project` needs none of them."""

import argparse
import asyncio
import json
import re
import sys
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from corelata import removal, service
from corelata.audit_log import (
    CLI_USER,
    Outcome,
    Selection,
    emit,
    format_event,
    read_events,
    start_audit_log,
    uuid_or_none,
)
from corelata.config import (
    ConfigError,
    CorelataConfig,
    audit_file,
    default_config_path,
    load_config,
)
from corelata.exports import ExportError, dump_json, write_outputs
from corelata.ingest.base import MAX_UNITS, IngestError
from corelata.ingest.ocr import OcrSettings
from corelata.logs import configure_json_logging, remove_json_logging
from corelata.prompts.check import validate_prompts
from corelata.prompts.library import PromptLibrary
from corelata.schema import TERMINAL_STATES, DiscoveryView, ReviewAction, RunProgress
from corelata.service import QueueUnavailableError
from corelata.standards.loader import PackError
from corelata.standards.schema import ResolvedPack
from corelata.storage import Storage, StorageError, build_storage
from corelata.store import runs
from corelata.store.db import Database, database_url, error_reason, redact
from corelata.store.migrate import (
    DatabaseUnavailable,
    connect_error,
    ensure_migrated,
    migration_state,
    upgrade,
)
from corelata.store.runs import NotFoundError
from corelata.trace import change_lines
from corelata.worker.app import ProcrastinateQueue, open_app, run_worker
from corelata.worker.execute import DB_ERRORS

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_INTERRUPTED = 0, 1, 2, 130
USER_ERRORS = (
    ConfigError,
    IngestError,
    PackError,
    StorageError,
    NotFoundError,
    service.ConflictError,
    service.InvalidRequestError,
    OSError,
)


def _config_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", type=Path, default=default_config_path())


# CRL-138: what the analyst states about a source, one option per source entry field
STATEMENT_OPTIONS = {
    "descriptor": "a source descriptor phrase from the pack's lexicon",
    "reliability_note": "the source's reliability, currency and completeness",
    "date_of_information": "when the source's information was issued or current",
    "origin": "who originated, authored or published the information",
    "access": "the source's access to what it reports, a term from the lexicon's source_access",
    "handling_marking": "the source's handling marking, one of the lexicon's handling_markings",
    "processing": "the tool that transcribed, translated or read the source outside Corelata",
}


def _statement_args(parser: argparse.ArgumentParser) -> None:
    for name, help_ in STATEMENT_OPTIONS.items():
        parser.add_argument(f"--{name.replace('_', '-')}", dest=name, help=help_)


def _statement(args: argparse.Namespace) -> dict[str, str]:
    """The statement options given; an empty value clears that field."""
    values = {name: getattr(args, name) for name in STATEMENT_OPTIONS}
    return {k: v for k, v in values.items() if v is not None}


def add_commands(sub: argparse._SubParsersAction) -> None:
    _config_arg(sub.add_parser("migrate", help="create or upgrade the database schema"))
    worker = sub.add_parser("worker", help="process queued runs and discoveries")
    _config_arg(worker)
    worker.add_argument("--burst", action="store_true", help="exit when the queue is empty")

    ingest = sub.add_parser("ingest", help="add source files to a project (database)")
    _config_arg(ingest)
    ingest.add_argument("inputs", nargs="*", type=Path)
    ingest.add_argument("--coglossa-export", action="append", default=[], type=Path)
    ingest.add_argument("--project", required=True)
    _statement_args(ingest)  # set on each file ingested (CRL-138)

    source = sub.add_parser("source", help="what the analyst states about a source (database)")
    source_sub = source.add_subparsers(dest="source_command", required=True)
    source_set = source_sub.add_parser(
        "set",
        help="set a source's descriptor, reliability note, date of information, origin, access, "
        "handling marking or processing; an empty value clears one, and the model infers a "
        "cleared entry field again",
    )
    _config_arg(source_set)
    source_set.add_argument("source_id")
    source_set.add_argument("--project", required=True)
    _statement_args(source_set)

    status = sub.add_parser("status", help="show a queued run or discovery")
    _config_arg(status)
    status.add_argument("id")
    status.add_argument("--json", action="store_true")

    cancel = sub.add_parser("cancel", help="cancel a queued or running run")
    _config_arg(cancel)
    cancel.add_argument("run_id")

    review = sub.add_parser("review", help="accept a completed run, or return it with a note")
    _config_arg(review)
    review.add_argument("run_id")
    action = review.add_mutually_exclusive_group(required=True)
    action.add_argument("--accept", dest="action", action="store_const", const="accept")
    action.add_argument("--return", dest="action", action="store_const", const="return")
    review.add_argument(
        "--note",
        default="",
        help="guidance for the writer (required for return unless a claim is marked disputed)",
    )
    review.add_argument("--actor", help="who reviewed")

    export = sub.add_parser(
        "export", help="write a run directory (trace and exports) from the database"
    )
    _config_arg(export)
    export.add_argument("run_id")
    export.add_argument("--out", type=Path, required=True)

    sources = sub.add_parser("sources", help="list a project's sources with their ids")
    _config_arg(sources)
    sources.add_argument("--project", required=True)

    delete_source = sub.add_parser(
        "delete-source", help="delete a source added by mistake (operators; cannot be undone)"
    )
    _config_arg(delete_source)
    delete_source.add_argument("source_id")
    delete_source.add_argument(
        "--with-runs",
        action="store_true",
        help="also delete the runs that used it, with their reports and traces",
    )
    delete_source.add_argument("--yes", action="store_true", help="do not ask to confirm")

    delete_project = sub.add_parser(
        "delete-project",
        help="delete a project and everything in it (operators; cannot be undone)",
    )
    _config_arg(delete_project)
    delete_project.add_argument("project", help="the project's name")
    delete_project.add_argument("--yes", action="store_true", help="do not ask to confirm")

    project_groups = sub.add_parser(
        "project-groups",
        help="print, set or clear the groups a project is restricted to (auth.groups_header)",
    )
    _config_arg(project_groups)
    project_groups.add_argument("project", help="the project's name")
    change = project_groups.add_mutually_exclusive_group()
    change.add_argument(
        "--set",
        nargs="+",
        metavar="GROUP",
        help="restrict the project to these groups, as the sign-in proxy names them",
    )
    change.add_argument("--clear", action="store_true", help="open the project to everyone")

    audit = sub.add_parser(
        "audit",
        help="print the access audit's events: who opened, downloaded and decided on what "
        "(audit.sink: file)",
    )
    _config_arg(audit)
    audit.add_argument(
        "--since",
        help="from this date or time (ISO 8601, UTC unless it names a zone), or this long ago: "
        "30m, 12h, 7d",
    )
    audit.add_argument("--user", help="only this user's events (as the proxy names them)")
    audit.add_argument("--project", help="only this project's events: its id, or its name")
    audit.add_argument("--json", action="store_true", help="print each event as its JSON line")

    doctor = sub.add_parser("doctor", help="check the installation")
    _config_arg(doctor)
    doctor.add_argument("--json", action="store_true", help="print the result as JSON")
    doctor.add_argument("--no-probe", action="store_true", help="skip the test completions")

    qualify = sub.add_parser(  # CRL-318
        "qualify",
        help="test the configured writer and auditor on the shipped suites (24 runs on your model "
        "servers) and keep a dated record",
    )
    _config_arg(qualify)
    qualify.add_argument(
        "--compare", action="store_true", help="also print the difference from the last record"
    )
    qualify.add_argument(
        "--concurrency", type=int, default=1, help="scenario runs in flight at once (1-16)"
    )
    qualify.add_argument("--out", type=Path, help="write bench.json and each run's trace here")


def _load(args: argparse.Namespace) -> CorelataConfig:
    cfg, warnings = load_config(args.config)
    for warning in warnings:
        print(f"{warning.level}: {warning.message}", file=sys.stderr)
    return cfg


def _with_db[T](cfg: CorelataConfig, fn: Callable[[Database], Awaitable[T]]) -> T:
    url = database_url(cfg)
    ensure_migrated(url)  # one clear line instead of a missing-table error

    async def go() -> T:
        db = Database(url)
        try:
            return await fn(db)
        finally:
            await db.dispose()

    return asyncio.run(go())


def _with_queue[T](
    cfg: CorelataConfig, fn: Callable[[Database, service.JobQueue], Awaitable[T]]
) -> T:
    async def go(db: Database) -> T:
        async with open_app(db.url) as opened:
            return await fn(db, ProcrastinateQueue(opened))

    return _with_db(cfg, go)


def _migrate(args: argparse.Namespace) -> int:
    cfg = _load(args)
    url = database_url(cfg)
    try:
        upgrade(url)
    except DB_ERRORS as e:
        raise connect_error(url, e) from e
    print(f"database at {redact(url)} is at revision {migration_state(url).head}")
    return EXIT_OK


def _worker(args: argparse.Namespace) -> int:
    cfg = _load(args)
    handler = configure_json_logging()
    try:
        asyncio.run(run_worker(cfg, burst=args.burst))
    finally:
        remove_json_logging(handler)
    return EXIT_OK


def _id(text: str, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(text)
    except ValueError:
        raise ConfigError(f"'{text}' is not a {what} id") from None


def _check_readable(path: Path) -> None:
    if not path.is_file():
        raise IngestError(f"input file not found: {path}")
    with path.open("rb") as f:
        f.read(1)


def _read(path: Path) -> bytes:
    if not path.is_file():
        raise IngestError(f"input file not found: {path}")
    return path.read_bytes()


def _cli_user(cfg: CorelataConfig) -> str | None:
    """Who a command is recorded as on the runs and sources it makes (CRL-319): `cli`, as in the
    access audit, where people sign in; nobody where they don't, as for a request there."""
    return CLI_USER if cfg.auth.mode == "trusted_header" else None


async def _ingest_files(
    db: Database,
    storage,
    project_id: uuid.UUID,
    inputs: list[Path],
    exports: list[Path],
    ocr: OcrSettings | None = None,
    statement: dict[str, str] | None = None,
    *,
    max_units: int = MAX_UNITS,
    user: str | None = None,
) -> list[uuid.UUID]:
    ids: list[uuid.UUID] = []
    for path in inputs:
        ids += await service.add_source(
            db,
            storage,
            project_id,
            path.name,
            _read(path),
            ocr=ocr,
            max_units=max_units,
            statement=statement,
            user=user,
        )
    for path in exports:
        ids += await service.add_source(
            db,
            storage,
            project_id,
            path.name,
            _read(path),
            coglossa_export=True,
            max_units=max_units,
            statement=statement,
            user=user,
        )
    return ids


async def _check_parent(db: Database, parent: uuid.UUID, project_name: str) -> None:
    """Refuse a missing parent run, or one in another project, before anything is created."""
    async with db.session() as s:
        run = await runs.get_run(s, parent)
        project = await runs.get_project(s, run.project_id)
    if project.name != project_name:
        raise service.InvalidRequestError(f"parent run {parent} belongs to another project")


def _ingest(args: argparse.Namespace) -> int:
    cfg = _load(args)
    if not args.inputs and not args.coglossa_export:
        raise ConfigError("give at least one input file or --coglossa-export")
    storage = build_storage(cfg.storage)

    given = _statement(args)

    async def go(db: Database) -> list[uuid.UUID]:
        statement = await service.check_statement(cfg, given) if given else None
        pid = await service.create_project(db, args.project)
        return await _ingest_files(
            db,
            storage,
            pid,
            args.inputs,
            args.coglossa_export,
            cfg.ingest.ocr_settings(),
            statement,
            max_units=cfg.ingest.max_units_per_source,
            user=_cli_user(cfg),
        )

    for sid in _with_db(cfg, go):
        print(sid)
    return EXIT_OK


def _source(args: argparse.Namespace) -> int:
    """`corelata source set` (CRL-138): what the analyst states about a source."""
    cfg = _load(args)
    source_id = _id(args.source_id, "source")
    given = _statement(args)
    if not given:
        options = ", ".join(f"--{n.replace('_', '-')}" for n in STATEMENT_OPTIONS)
        raise ConfigError(f"give at least one of {options}")

    async def go(db: Database) -> dict[str, str]:
        async with db.session() as s:
            project = await runs.find_project(s, args.project)
        row = await service.edit_source(db, cfg, project.id, source_id, given, user=_cli_user(cfg))
        return dict(row.stated or {})

    stated = _with_db(cfg, go)
    print(f"source {source_id}: " + ("nothing stated" if not stated else "stated"))
    for name, value in stated.items():
        print(f"  {name}: {value}")
    return EXIT_OK


def _queue_run(args: argparse.Namespace) -> int:
    cfg = _load(args)
    if not args.inputs and not args.coglossa_export and not args.source_id:
        raise ConfigError("give input files, --coglossa-export or --source-id")
    storage = build_storage(cfg.storage)
    prompts = PromptLibrary(cfg.prompts_dir)
    validate_prompts(cfg, prompts)
    parent = _id(args.parent_run, "run") if args.parent_run else None
    source_ids = [_id(s, "source") for s in args.source_id]
    for path in [*args.inputs, *args.coglossa_export]:
        _check_readable(path)

    async def go(db: Database, queue: service.JobQueue) -> uuid.UUID:
        if parent is not None:
            await _check_parent(db, parent, args.project)
        pid = await service.create_project(db, args.project)
        ingested = await _ingest_files(
            db,
            storage,
            pid,
            args.inputs,
            args.coglossa_export,
            cfg.ingest.ocr_settings(),
            max_units=cfg.ingest.max_units_per_source,
            user=_cli_user(cfg),
        )
        # a file the project has already gives its source back (CRL-126): listed once
        ids = list(dict.fromkeys([*source_ids, *ingested]))
        req = service.RunRequest(
            project_id=pid,
            source_ids=ids,
            value_statement=args.value_statement,
            profile=args.profile,
            max_iterations=args.max_iterations,
            extra_guidance=args.guidance,
            parent_run_id=parent,
            started_by=_cli_user(cfg),
            summarise_again=args.summarise_again,
        )
        return await service.start_run(db, storage, queue, cfg, prompts, req)

    run_id = _with_queue(cfg, go)
    print(f"run {run_id} queued in project '{args.project}'")
    return EXIT_OK


def _queue_discover(args: argparse.Namespace) -> int:
    cfg = _load(args)
    if not args.inputs and not args.coglossa_export and not args.source_id:
        raise ConfigError("give input files, --coglossa-export or --source-id")
    storage = build_storage(cfg.storage)
    source_ids = [_id(s, "source") for s in args.source_id]
    for path in [*args.inputs, *args.coglossa_export]:
        _check_readable(path)

    async def go(db: Database, queue: service.JobQueue) -> uuid.UUID:
        pid = await service.create_project(db, args.project)
        ingested = await _ingest_files(
            db,
            storage,
            pid,
            args.inputs,
            args.coglossa_export,
            cfg.ingest.ocr_settings(),
            max_units=cfg.ingest.max_units_per_source,
            user=_cli_user(cfg),
        )
        # a file the project has already gives its source back (CRL-126): listed once
        ids = list(dict.fromkeys([*source_ids, *ingested]))
        return await service.start_discovery(db, queue, pid, ids, args.audience)

    did = _with_queue(cfg, go)
    print(f"discovery {did} queued in project '{args.project}'")
    return EXIT_OK


def _show_run(p: RunProgress) -> str:
    status = f" ({p.status.value})" if p.status else ""
    lines = [
        f"run {p.run_id}: {p.state.value}{status}  iteration {p.iteration}/{p.max_iterations}"
        f"  attempts {p.attempts}"
    ]
    if p.parent_run_id:
        lines.append(f"parent: {p.parent_run_id}")
    if p.stages:
        lines.append(
            "stages: "
            + ", ".join(f"{s.stage}@{s.iteration} {'ok' if s.ok else 'failed'}" for s in p.stages)
        )
    if p.usage:
        lines.append(
            f"usage: {p.usage.calls} calls, in {p.usage.tokens_in} tokens, "
            f"out {p.usage.tokens_out} tokens"
        )
    if p.error:
        lines.append(f"error: {p.error}")
    if p.export_error:
        lines.append(f"export error: {p.export_error}")
    if p.waiting:
        lines.append(
            f"waiting for the model server {p.waiting.server}, down or busy since "
            f"{p.waiting.since.astimezone(UTC):%Y-%m-%d %H:%M:%S} UTC"
        )
    if p.worker_gone and p.cancel_requested:
        lines.append("cancel requested, but its worker is gone; cancel it again to end it now")
    elif p.worker_gone:
        lines.append(
            "its worker stopped responding; it starts over when a worker is running again, "
            "or cancel it to end it now"
        )
    elif p.cancel_requested and p.state not in TERMINAL_STATES:
        lines.append("cancel requested; the run stops after the current stage")
    return "\n".join(lines) + "\n"


def _show_discovery(d: DiscoveryView) -> str:
    lines = [f"discovery {d.discovery_id}: {d.state.value}  sources {len(d.source_ids)}"]
    if d.audience_hint:
        lines.append(f"audience hint: {d.audience_hint}")
    for i, c in enumerate(d.candidates, start=1):
        lines.append(f"  {i}. {c.text}")
        lines.append(f"     audience: {c.audience}; evidence: {', '.join(c.evidence) or 'none'}")
        if c.confidence_note:
            lines.append(f"     note: {c.confidence_note}")
    if d.reports is not None and d.changes is not None:
        lines.append("accepted reports checked against:")
        lines += change_lines(d.reports, d.changes)
    if d.error:
        lines.append(f"error: {d.error}")
    return "\n".join(lines) + "\n"


def _status(args: argparse.Namespace) -> int:
    cfg = _load(args)
    some_id = _id(args.id, "run or discovery")

    async def go(db: Database) -> RunProgress | DiscoveryView:
        try:
            return await service.run_progress(
                db, some_id, stalled_after_s=cfg.worker.stalled_after_s
            )
        except NotFoundError:
            try:
                return await service.get_discovery(
                    db,
                    some_id,
                    deadline_s=cfg.worker.discovery_deadline_s,
                    start_deadline_s=cfg.worker.discovery_start_deadline_s,
                )
            except NotFoundError:
                raise NotFoundError(f"no run or discovery {some_id}") from None

    view = _with_db(cfg, go)
    if args.json:
        print(dump_json(view.model_dump(mode="json")), end="")
    elif isinstance(view, RunProgress):
        print(_show_run(view), end="")
    else:
        print(_show_discovery(view), end="")
    return EXIT_OK


def _cancel(args: argparse.Namespace) -> int:
    cfg = _load(args)
    run_id = _id(args.run_id, "run")
    state = _with_db(
        cfg,
        lambda db: service.cancel_run(db, run_id, stalled_after_s=cfg.worker.stalled_after_s),
    )
    if state in TERMINAL_STATES:
        print(f"run {run_id} cancelled")
    else:
        print(f"run {run_id}: cancel requested; it stops after the current stage")
    return EXIT_OK


def _review(args: argparse.Namespace) -> int:
    cfg = _load(args)
    run_id = _id(args.run_id, "run")
    storage = build_storage(cfg.storage)
    prompts = PromptLibrary(cfg.prompts_dir)
    validate_prompts(cfg, prompts)
    action = ReviewAction(args.action)

    async def go(db: Database, queue: service.JobQueue) -> uuid.UUID | None:
        return await service.review_run(
            db,
            storage,
            queue,
            cfg,
            prompts,
            run_id,
            action,
            note=args.note,
            actor=args.actor,
            started_by=_cli_user(cfg),
        )

    child = _with_queue(cfg, go)
    if action is ReviewAction.ACCEPT:
        print(f"run {run_id} accepted")
    else:
        print(f"run {run_id} returned; new run {child} queued")
    return EXIT_OK


def _export(args: argparse.Namespace) -> int:
    cfg = _load(args)
    run_id = _id(args.run_id, "run")
    storage = build_storage(cfg.storage)

    async def go(db: Database):
        record = await service.get_run_record(db, run_id)
        return record, await service.reference_document(db, storage, run_id)

    record, reference = _with_db(cfg, go)
    pack = ResolvedPack.model_validate(record.pack_snapshot)
    out: Path = args.out
    if out.exists() and not out.is_dir():
        raise ConfigError(f"{out} is not a directory")
    out.mkdir(parents=True, exist_ok=True)
    if reference is not None:
        (out / "reference.docx").write_bytes(reference)
        pack.docx_reference_path = out / "reference.docx"
    try:
        write_outputs(out, record, pack, with_claim_ids=False)
    except ExportError as e:
        if e.fatal:  # a DOCX failure: `run_command` reports it and exits 1
            raise
        # a PDF failure alone is reported and the export still succeeds (R-CRL172-8)
        print(f"run {run_id}: {e}; every other file was written", file=sys.stderr)
    print(f"run {run_id} ({record.state.value}) -> {out}")
    return EXIT_OK


def _sources(args: argparse.Namespace) -> int:
    cfg = _load(args)
    for item in _with_db(cfg, lambda db: removal.list_sources(db, args.project)):
        used = f"used by {item.runs} run{'' if item.runs == 1 else 's'}"
        print(f"{item.id}  {item.created_at:%Y-%m-%d %H:%M}  {used:<16}  {item.name}")
    return EXIT_OK


def _show_removal(r: removal.Removal) -> None:
    print(f"This deletes {removal.summary(r)}:")
    for items, what in zip(r.groups(), ("source", "run", "discovery"), strict=True):
        for item in items:
            print(f"  {what} {item.id}  {item.label}")
    print(f"  stored files under {', '.join(r.prefixes)}")


def _confirmed(args: argparse.Namespace, word: str) -> bool:
    """`--yes`, or the operator typed `word` at a terminal (as restore.sh asks)."""
    if args.yes:
        return True
    if not sys.stdin.isatty():
        raise ConfigError("this needs a terminal to confirm; add --yes to delete without asking")
    try:
        answer = input(f"This cannot be undone. Type '{word}' to go on: ")
    except EOFError:
        return False
    return answer.strip() == word


def _delete(
    args: argparse.Namespace,
    plan: Callable[[Database], Awaitable[removal.Removal]],
    go: Callable[[Database, Storage, removal.Removal], Awaitable[removal.Removal]],
    word: Callable[[removal.Removal], str],
    *,
    action: str,
    source: uuid.UUID | None = None,
    with_runs: bool = True,
) -> int:
    """Show what goes, refuse what may not, ask, delete what was shown (or nothing, should it
    have changed meanwhile) and log the audit line."""
    cfg = _load(args)
    storage = build_storage(cfg.storage)
    audit = start_audit_log(cfg)  # the access audit's event (CRL-216)
    try:
        found: removal.Removal | None = None
        try:
            found = _with_db(cfg, plan)
            # refused before asking; checked again under lock
            removal.check(found, with_runs=with_runs)
        except (NotFoundError, service.ConflictError) as e:
            removal.audit_event(action, removal.failure_outcome(e), found, source=source)
            raise
        _show_removal(found)
        if not _confirmed(args, word(found)):
            print("not confirmed; nothing was deleted", file=sys.stderr)
            return EXIT_FAILED
        handler = configure_json_logging()  # the audit line, as JSON on stderr
        try:
            done = _with_db(cfg, lambda db: go(db, storage, found))
        finally:
            remove_json_logging(handler)
    finally:
        if audit is not None:
            audit.stop()
    print(f"deleted {removal.summary(done)}")
    return EXIT_OK


def _delete_source(args: argparse.Namespace) -> int:
    source_id = _id(args.source_id, "source")
    return _delete(
        args,
        lambda db: removal.plan_source(db, source_id),
        lambda db, storage, found: removal.delete_source(
            db, storage, source_id, with_runs=args.with_runs, expected=found
        ),
        lambda _: "delete",
        action=removal.SOURCE_ACTION,
        source=source_id,
        with_runs=args.with_runs,
    )


def _delete_project(args: argparse.Namespace) -> int:
    return _delete(
        args,
        lambda db: removal.plan_project(db, args.project),
        lambda db, storage, found: removal.delete_project(
            db, storage, args.project, expected=found
        ),
        lambda found: found.project,
        action=removal.PROJECT_ACTION,
    )


_SPAN = re.compile(r"(\d{1,5})([mhd])")  # at most 273 years back
_SPAN_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


GROUPS_ACTION = "project.groups"  # the access audit's action for a change (CRL-290)


def _groups_outcome(error: Exception) -> Outcome:
    if isinstance(error, NotFoundError):
        return Outcome.NOT_FOUND
    if isinstance(error, service.InvalidRequestError):
        return Outcome.REFUSED
    return Outcome.ERROR


def _change_groups(
    cfg: CorelataConfig, name: str, values: list[str], delimiter: str
) -> service.ProjectGroups:
    """Set the groups and record the change in the access audit (CRL-290): `allowed` once it is
    committed, with the groups before and after (names that are not short tokens written
    `invalid`); a failure with its outcome and the project when one was found, never the
    error's message or the names given."""
    audit = start_audit_log(cfg)
    try:
        try:
            changed = _with_db(
                cfg, lambda db: service.set_project_groups(db, name, values, delimiter)
            )
        except Exception as e:
            emit(
                GROUPS_ACTION,
                user=CLI_USER,
                outcome=_groups_outcome(e),
                project=e.project_id if isinstance(e, service.ProjectGroupsRefused) else None,
            )
            raise
        before, after = changed.before, changed.after
        assert after is not None  # a change stores a list
        emit(
            GROUPS_ACTION,
            user=CLI_USER,
            outcome=Outcome.ALLOWED,
            project=changed.project_id,
            before=None if before is None else len(before),
            after=len(after),
            names=after,
            before_names=before,
            before_unreadable=True if before is None else None,
        )
        return changed
    finally:
        if audit is not None:
            audit.stop()


def _project_groups(args: argparse.Namespace) -> int:
    """`corelata project-groups` (CRL-214): the operator's view of a project's groups, never
    filtered by them. A change is an access-audit event (CRL-290); a read is not."""
    cfg = _load(args)
    values = [] if args.clear else args.set
    delimiter = cfg.auth.groups_delimiter
    if values is None:
        groups = _with_db(
            cfg, lambda db: service.set_project_groups(db, args.project, None, delimiter)
        ).after
    else:
        groups = _change_groups(cfg, args.project, values, delimiter).after
    if groups is None:
        shown = "groups unreadable, so only admin_groups open it; --set or --clear them"
    else:
        shown = f"groups {', '.join(groups)}" if groups else "open to everyone"
    print(f"project {args.project}: {shown}")
    if cfg.auth.groups_header is None:
        print(
            "warning: auth.groups_header is not set: a project's groups are stored but not "
            "enforced, and every signed-in user reads every project",
            file=sys.stderr,
        )
    return EXIT_OK


def _since(text: str, now: datetime | None = None) -> datetime:
    """`--since`: an ISO 8601 date or time (UTC unless it names a zone), or a span back from
    now such as 30m, 12h or 7d."""
    now = now or datetime.now(UTC)
    if span := _SPAN.fullmatch(text.strip()):
        return now - timedelta(**{_SPAN_UNITS[span[2]]: int(span[1])})
    try:
        when = datetime.fromisoformat(text.strip())
    except ValueError:
        raise ConfigError(
            f"--since {text!r}: give a date or time (2026-12-01, 2026-12-01T09:00) or a span "
            "back from now (30m, 12h, 7d)"
        ) from None
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def _audit(args: argparse.Namespace) -> int:
    """`corelata audit` (CRL-216): the file sink's events that match, oldest first."""
    cfg = _load(args)
    path = audit_file(cfg)
    if cfg.audit.sink != "file" or path is None:
        raise ConfigError(
            "audit.sink is stderr: the events are in the API's log (docker compose logs api); "
            "set audit.sink: file to keep them in a file this command reads"
        )
    since = _since(args.since) if args.since is not None else None
    project = args.project
    if project is not None and uuid_or_none(project) is None:
        name = project
        project = str(_with_db(cfg, lambda db: service.project_id_by_name(db, name)))
    selection = Selection(since=since, user=args.user, project=uuid_or_none(project) or project)
    reading = read_events(path, selection)
    try:
        for event in reading:  # printed as it is read (CRL-297)
            print(json.dumps(event, ensure_ascii=False) if args.json else format_event(event))
    except FileNotFoundError:
        print(f"no audit events yet: {path} does not exist", file=sys.stderr)
        return EXIT_OK
    if reading.unreadable:
        n = reading.unreadable
        print(
            f"warning: skipped {n} unreadable line{'' if n == 1 else 's'} in {path}",
            file=sys.stderr,
        )
    return EXIT_OK


def _doctor(args: argparse.Namespace) -> int:
    from corelata.doctor import run_doctor
    from corelata.schema import CheckStatus

    report = asyncio.run(run_doctor(args.config, probe=not args.no_probe))
    if args.json:
        print(report.model_dump_json(indent=2))
    else:
        for c in report.checks:
            print(f"{c.status.value.upper():<5} {c.name}: {c.message}")
            if c.fix and c.status is not CheckStatus.PASS:
                print(f"      fix: {c.fix}")
    return EXIT_OK if report.ok else EXIT_FAILED


def _qualify(args: argparse.Namespace) -> int:
    from corelata.cli_qualify import run

    return run(args)


COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "migrate": _migrate,
    "worker": _worker,
    "ingest": _ingest,
    "source": _source,
    "status": _status,
    "cancel": _cancel,
    "review": _review,
    "export": _export,
    "doctor": _doctor,
    "qualify": _qualify,
    "audit": _audit,
    "sources": _sources,
    "delete-source": _delete_source,
    "delete-project": _delete_project,
    "project-groups": _project_groups,
    "queue-run": _queue_run,  # `corelata run --project`, dispatched by cli.py
    "queue-discover": _queue_discover,  # `corelata discover --project`
}


def run_command(args: argparse.Namespace, command: str | None = None) -> int:
    try:
        return COMMANDS[command or args.command](args)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED
    except DatabaseUnavailable as e:  # before USER_ERRORS: it is a ConfigError
        print(f"error: {e}", file=sys.stderr)
    except USER_ERRORS as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE
    except ExportError as e:
        print(f"error: {e}", file=sys.stderr)
    except DB_ERRORS as e:
        print(f"error: cannot reach the database: {error_reason(e)}", file=sys.stderr)
    except QueueUnavailableError as e:
        print(f"error: cannot reach the database: {e}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001 - last resort: never show a traceback to the user
        print(f"error: internal error: {type(e).__name__}: {e}", file=sys.stderr)
    return EXIT_FAILED
