"""Who opened, downloaded and decided on what (CRL-216): one JSON line per event on the
`corelata.audit` logger, for the site's security officer.

A line carries `ts` (UTC), `logger`, `user` (the trusted-header user; `anonymous` with
`auth.mode: none`; `cli` for an operator's command; null when a request was refused before
anyone was signed in), `action`, `outcome` (`allowed`, `refused`, `not_found`, `error`, or
`cancelled` for a client that went away before the answer started), the
`project`, `run` and `source` ids it touched (null when none), and, for some actions, a few more
ids or names: an HTTP `status`, a download's `format`, a `claim` id, a review's `decision`, a
mark's `mark`, a created project's `restricted` and `groups` count, and for `corelata
project-groups --set` or `--clear` (`project.groups`, CRL-290) the counts `before` and `after`,
the groups in `names` and `before_names`, and `before_unreadable` when the stored groups were
not a list of names. Never a report's, a source's or a statement's text: every value is an id,
a user name, a number or a short token, and a string that is not one is written as `invalid`.

`audit.events` (default on) turns it on, `audit.sink` sends it to stderr (default) or appends it
to a file (`audit.path`, by default audit/events.jsonl on the files volume). The logger does not
propagate, so the lines are not repeated in the process's own log, and an event never fails
the request or command that made it: a sink that cannot be written logs a warning on
`corelata.audit_sink` and the work goes on. Lines are written by a thread, never on the event
loop; the file is opened `O_APPEND` and each line is one `write`, so several API workers and
processes can share it.

The queue between an event and that thread holds at most `QUEUE_SIZE` events (CRL-255): when a
sink is slow or stuck, an event that finds it full is dropped, never waited for, and counted.
The first drop, every `DROP_WARN_EVERY`th after it and the queue taking events again each log a
warning on `corelata.audit_sink` with the counts, as does stopping a sink that dropped any.
Stopping writes what is queued, waiting at most `STOP_TIMEOUT_S` for a stuck sink.
"""

import json
import logging
import os
import queue
import re
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from logging.handlers import QueueHandler
from pathlib import Path
from typing import Any, TextIO

from corelata.config import CorelataConfig, audit_file

LOGGER_NAME = "corelata.audit"
log = logging.getLogger(LOGGER_NAME)
log.propagate = False  # a sink of its own: never repeated in the process's JSON log
log.setLevel(logging.INFO)  # whatever the process's own log level is
_sink_log = logging.getLogger("corelata.audit_sink")

ANONYMOUS = "anonymous"  # who, with auth.mode none
CLI_USER = "cli"  # who, for an operator's command
INVALID = "invalid"  # a value that is not an id or a short token
FILE_MODE = 0o640  # before the umask
DIR_MODE = 0o750  # the directory a missing file is created in, before the umask
QUEUE_SIZE = 10_000  # events waiting for the writer thread; more are dropped (CRL-255)
DROP_WARN_EVERY = 1_000  # while the queue is full, a warning for every so many drops
STOP_TIMEOUT_S = 5.0  # how long stopping waits for the writer to write what is queued

# The fixed fields of every line, in this order; the others follow in the order given.
FIXED = ("ts", "logger", "user", "action", "outcome", "project", "run", "source")
# An id, a format, a claim id, a pack name: never a sentence.
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")


class Outcome(StrEnum):
    ALLOWED = "allowed"
    REFUSED = "refused"
    NOT_FOUND = "not_found"
    ERROR = "error"
    CANCELLED = "cancelled"  # the client went away before an answer started


def outcome_of(status: int) -> Outcome:
    """An HTTP status as an outcome: 404 not found, any other 4xx refused, 5xx error."""
    if status >= 500:
        return Outcome.ERROR
    if status == 404:
        return Outcome.NOT_FOUND
    if status >= 400:
        return Outcome.REFUSED
    return Outcome.ALLOWED


def token(value: object) -> str | None:
    """`value` as a short token (an id, a format, a name), `invalid` for any other text, None
    for None."""
    if value is None:
        return None
    text = str(value)
    return text if _TOKEN.fullmatch(text) else INVALID


def uuid_or_none(value: object) -> str | None:
    """`value` as a UUID's text, None when it is not one."""
    if value is None:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def _value(value: Any) -> Any:
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, list | tuple):
        return [token(v) for v in value]
    return token(value)


def event_line(
    action: str,
    *,
    user: str | None,
    outcome: Outcome,
    project: object = None,
    run: object = None,
    source: object = None,
    when: datetime | None = None,
    **extra: Any,
) -> str:
    """One event as its JSON line (without the newline). `extra` values that are None are left
    out; the rest must be numbers, booleans, tokens or lists of tokens."""
    data: dict[str, Any] = {
        "ts": (when or datetime.now(UTC)).isoformat(),
        "logger": LOGGER_NAME,
        "user": user,
        "action": token(action),
        "outcome": Outcome(outcome).value,
        "project": token(project),
        "run": token(run),
        "source": token(source),
    }
    for name, value in extra.items():
        if value is not None and name not in FIXED:
            data[name] = _value(value)
    return json.dumps(data, ensure_ascii=False)


def emit(action: str, *, user: str | None, outcome: Outcome, **fields: Any) -> None:
    """Log the event. Never raises: an event that cannot be built is a warning."""
    try:
        log.info("%s", event_line(action, user=user, outcome=outcome, **fields))
    except Exception:  # noqa: BLE001 - the event is never worth the request
        _sink_log.warning("audit event %s not recorded", action, exc_info=True)


# ---------------------------------------------------------------- sinks


def append_line(path: Path, data: bytes) -> None:
    """Append `data` with one `write` on a file opened O_APPEND (created, with its directory,
    when missing): lines from several processes never interleave."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags, FILE_MODE)
    except FileNotFoundError:
        path.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
        fd = os.open(path, flags, FILE_MODE)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
    finally:
        os.close(fd)


class AuditFileHandler(logging.Handler):
    """Appends each record as one line; a file that cannot be written is a warning, never an
    error (the file is opened for each line, so a log rotation is picked up)."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path

    def emit(self, record: logging.LogRecord) -> None:
        try:
            append_line(self.path, (self.format(record) + "\n").encode("utf-8"))
        except Exception as e:  # noqa: BLE001 - log and go on
            _sink_log.warning("audit event not written to %s: %s", self.path, e)


class _StderrHandler(logging.StreamHandler[TextIO]):
    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802 - logging's name
        _sink_log.warning("audit event not written to stderr", exc_info=sys.exc_info())


def check_audit_file(path: Path) -> None:
    """OSError when the file sink cannot be appended to: a server refuses to start then."""
    append_line(path, b"")


class _DroppingQueueHandler(QueueHandler):
    """Puts each event on the bounded queue without waiting; an event that finds it full is
    dropped and counted. `logging.Handler.handle` holds the handler's lock around `emit`, so
    the counts change under it, whichever thread logs."""

    def __init__(self, records: "queue.Queue[Any]") -> None:
        super().__init__(records)
        self.records = records
        self.dropped = 0  # since the sink started
        self.dropping = 0  # in the current run of drops; 0 while the queue takes events

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.records.put_nowait(record)
        except queue.Full:
            self.dropped += 1
            self.dropping += 1
            if self.dropping == 1 or self.dropping % DROP_WARN_EVERY == 0:
                _sink_log.warning(
                    "audit queue full (%d events): %d events dropped (%d since it started)",
                    self.records.maxsize,
                    self.dropping,
                    self.dropped,
                )
            return
        if self.dropping:
            _sink_log.warning(
                "audit queue taking events again after dropping %d (%d since it started)",
                self.dropping,
                self.dropped,
            )
            self.dropping = 0


_STOP = object()  # tells the writer thread to finish


class _Writer:
    """The thread that takes each event off the queue and hands it to the sink."""

    def __init__(self, records: "queue.Queue[Any]", target: logging.Handler) -> None:
        self.records = records
        self.target = target
        self.stop_queued = False
        self.thread: threading.Thread | None = threading.Thread(
            target=self._run, name="corelata-audit", daemon=True
        )
        self.thread.start()

    def _run(self) -> None:
        while True:
            record = self.records.get()
            try:
                if record is _STOP:
                    return
                self.target.handle(record)  # the sinks' handlers log their own failures
            finally:
                self.records.task_done()

    def stop(self, timeout: float) -> bool:
        """Write what is queued and end the thread; False when the sink did not take it within
        `timeout` seconds (the daemon thread is then left to finish or die with the process)."""
        if self.thread is None:
            return True
        deadline = time.monotonic() + timeout
        if not self.stop_queued:
            try:
                self.records.put(_STOP, timeout=timeout)
            except queue.Full:
                return False
            self.stop_queued = True
        self.thread.join(max(0.0, deadline - time.monotonic()))
        if self.thread.is_alive():
            return False
        self.thread = None
        return True


@dataclass
class AuditLog:
    """The sink a process started; `stop` writes what is queued and detaches it."""

    handler: _DroppingQueueHandler
    writer: _Writer
    queue: "queue.Queue[Any]"

    @property
    def dropped(self) -> int:
        """Events dropped because the queue was full, since the sink started."""
        return self.handler.dropped

    def flush(self) -> None:
        """Wait until every event logged so far is written."""
        self.queue.join()

    def stop(self) -> None:
        log.removeHandler(self.handler)
        if not self.writer.stop(STOP_TIMEOUT_S):
            _sink_log.warning(
                "audit sink stopped with about %d events not written after %g s",
                self.queue.qsize(),
                STOP_TIMEOUT_S,
            )
        if self.dropped:
            _sink_log.warning("audit sink stopped: %d events were dropped", self.dropped)


def start_audit_log(cfg: CorelataConfig, stream: TextIO | None = None) -> AuditLog | None:
    """Attach the configured sink to the `corelata.audit` logger, written by a thread; None
    when `audit.events` is off. Idempotent: a sink attached earlier is replaced."""
    if not cfg.audit.events:
        return None
    target: logging.Handler
    if cfg.audit.sink == "file":
        path = audit_file(cfg)
        assert path is not None  # validate_config refused a file sink without one
        target = AuditFileHandler(path)
    else:
        target = _StderrHandler(stream or sys.stderr)
    target.setFormatter(logging.Formatter("%(message)s"))
    records: queue.Queue[Any] = queue.Queue(maxsize=QUEUE_SIZE)
    handler = _DroppingQueueHandler(records)
    for earlier in [h for h in log.handlers if isinstance(h, QueueHandler)]:
        log.removeHandler(earlier)
    log.addHandler(handler)
    return AuditLog(handler=handler, writer=_Writer(records, target), queue=records)


# ---------------------------------------------------------------- reading the file sink


@dataclass
class Selection:
    """`corelata audit`'s filters; None matches anything."""

    since: datetime | None = None
    user: str | None = None
    project: str | None = None

    def matches(self, event: dict[str, Any]) -> bool:
        if self.user is not None and event.get("user") != self.user:
            return False
        if self.project is not None and event.get("project") != self.project:
            return False
        if self.since is not None:
            try:
                when = datetime.fromisoformat(str(event.get("ts")))
            except ValueError:
                return False
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            if when < self.since:
                return False
        return True


def _lines(path: Path) -> Iterator[str]:
    with path.open(encoding="utf-8", errors="replace") as f:
        yield from f


@dataclass
class Reading:
    """The file's events that match, in file order, read a line at a time as they are iterated
    (CRL-297): a file of any size is never held in memory."""

    path: Path
    selection: Selection
    unreadable: int = 0  # lines that are not a JSON object, of those the last iteration read

    def __iter__(self) -> Iterator[dict[str, Any]]:
        self.unreadable = 0
        for line in _lines(self.path):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except ValueError:
                self.unreadable += 1
                continue
            if not isinstance(event, dict):
                self.unreadable += 1
                continue
            if self.selection.matches(event):
                yield event


def read_events(path: Path, selection: Selection) -> Reading:
    """The file's events that match, to iterate; iterating raises FileNotFoundError when there is
    no file."""
    return Reading(path=path, selection=selection)


def format_event(event: dict[str, Any]) -> str:
    """One event on one line for a terminal: time, user, action, outcome, then the rest."""
    head = [str(event.get(k) if event.get(k) is not None else "-") for k in FIXED[2:5]]
    rest = [
        f"{k}={v}"
        for k, v in event.items()
        if k not in FIXED[:5] and v is not None and k != "logger"
    ]
    return "  ".join([str(event.get("ts", "-")), *head, *rest])
