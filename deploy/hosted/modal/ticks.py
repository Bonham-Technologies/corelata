"""What each run of the hosted cron did, as JSON lines (CRL-312). Standard library only, and no
Modal import. `run_tick` runs the cron's steps, writes one line per step it tried and exactly one
last line, and fails with an error that says only which step failed and how. README.md § Cron
events and the alert rule lists the fields; `cron_rule.py` reads them."""

import json
import logging
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from typing import Protocol

EVENT = "hosted_cron"
VERSION = 1
# What a step needs, by a name that says nothing about where it is. The hosted demos share one
# Postgres server and one Modal workspace, so two apps failing on either are one incident.
DATABASE = "shared-postgres"
MODAL = "modal"

# The exception classes an event may name, the most telling first: the first of them found
# anywhere in a failure's chain is the one named, and a failure with none of them is "other".
# A cause that lasts comes before a timeout, which may only be its symptom.
SAFE_ERRORS = (
    "InvalidPassword",
    "InvalidAuthorizationSpecification",
    "InvalidCatalogName",
    "InsufficientPrivilege",
    "UndefinedTable",
    "UndefinedColumn",
    "UndefinedFunction",
    "TooManyConnections",
    "CannotConnectNow",
    "AdminShutdown",
    "CrashShutdown",
    "DeadlockDetected",
    "LockNotAvailable",
    "QueryCanceled",
    "ConnectionTimeout",
    "PoolTimeout",
    "PoolClosed",
    "ConfigError",
    "ValidationError",
    "ConnectorException",
    "ProgrammingError",
    "IntegrityError",
    "InterfaceError",
    "OperationalError",
    "DBAPIError",
    "ModuleNotFoundError",
    "ImportError",
    "TimeoutError",
    "ConnectionError",
    "OSError",
    "KeyError",
    "ValueError",
    "TypeError",
    "AttributeError",
    "RuntimeError",
    "SystemExit",
)

Phase = Callable[[str], AbstractContextManager[None]]


class Queue(Protocol):
    """What the cron reads of the queue (`corelata.worker.app.QueueStatus`)."""

    @property
    def due(self) -> bool: ...
    @property
    def stalled(self) -> bool: ...
    @property
    def live_worker(self) -> bool: ...
    @property
    def needs_worker(self) -> bool: ...


class CronFailed(RuntimeError):
    """The cron's failure as Modal shows it: the step and a class from `SAFE_ERRORS`."""


def safe_error(error: BaseException) -> str:
    """The class of `SAFE_ERRORS` that best says why `error` was raised, or "other". A name and
    never a message: a driver's message holds the host, the user and sometimes the query."""
    names: set[str] = set()
    seen: set[int] = set()
    waiting: list[object] = [error]
    while waiting:
        e = waiting.pop()
        if not isinstance(e, BaseException) or id(e) in seen:
            continue
        seen.add(id(e))
        names.update(c.__name__ for c in type(e).__mro__)
        waiting += [getattr(e, "orig", None), e.__cause__, e.__context__]
        if isinstance(e, BaseExceptionGroup):
            waiting += e.exceptions
    return next((name for name in SAFE_ERRORS if name in names), "other")


class Tick:
    """The lines of one cron run. `emit`, `now` and `clock` are for the tests."""

    def __init__(
        self,
        app: str,
        *,
        emit: Callable[[str], object] = lambda line: print(line, flush=True),
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._app, self._emit, self._now, self._clock = app, emit, now, clock
        self._id = uuid.uuid4().hex
        self._started = clock()
        self._attempts: Counter[str] = Counter()
        self.decision = "unknown"
        self._due: bool | None = None
        self._stalled: bool | None = None
        self.failed_phase: str | None = None

    @contextmanager
    def phase(self, name: str) -> Iterator[None]:
        """One attempt at a step of the run: its line is written when it ends, however it ends."""
        self._attempts[name] += 1
        started = self._clock()
        try:
            yield
        except BaseException as e:
            self.failed_phase = name
            if _is_failure(e):
                self._write("phase", name, started, "failed", safe_error(e))
            else:
                self._write("phase", name, started, "cancelled")
            raise
        self.failed_phase = None
        self._write("phase", name, started, "ok")

    def read(self, queue: Queue) -> None:
        self._due, self._stalled = queue.due, queue.stalled
        if queue.needs_worker:
            self.decision = "spawn"
        else:
            self.decision = "live_worker" if queue.live_worker else "none"

    def finish(self, outcome: str, error: str | None = None) -> None:
        self._write("tick", self.failed_phase, self._started, outcome, error)

    def _write(
        self, kind: str, phase: str | None, started: float, outcome: str, error: str | None = None
    ) -> None:
        attempts = self._attempts[phase] if phase else max(self._attempts.values(), default=1)
        needs = {"config_guard": f"{self._app}-config", "spawn": MODAL}
        now = self._now().astimezone(UTC).isoformat(timespec="milliseconds")
        fields = {
            "event": EVENT,
            "v": VERSION,
            "kind": kind,
            "tick": self._id,
            "ts": now.replace("+00:00", "Z"),
            "app": self._app,
            "dependency": needs.get(phase or "", DATABASE),
            "phase": phase,
            "attempt": attempts,
            "elapsed_ms": round((self._clock() - started) * 1000),
            "outcome": outcome,
            "error": error,
            "decision": self.decision,
            "due": self._due,
            "stalled": self._stalled,
        }
        self._emit(json.dumps(fields))


_IDLE = {"none": "idle", "live_worker": "live_worker", "spawn": "spawn_requested"}


def run_tick(tick: Tick, check: Callable[[Phase], Queue], spawn: Callable[[], object]) -> None:
    """Run `check`, which enters `tick.phase` around each of its steps and returns the queue as it
    found it, then `spawn` once when that queue needs a worker. Whatever happens, one last line
    says how the run ended, and a failure or a cancel is still raised."""
    try:
        queue = check(tick.phase)
        tick.read(queue)
        if queue.needs_worker:
            with tick.phase("spawn"):
                spawn()
    except BaseException as e:
        if not _is_failure(e):
            tick.finish("cancelled")
            # the cancel itself, without what it interrupted or a message
            e.__cause__ = e.__context__ = None
            e.args = ()
            raise
        error = safe_error(e)
    else:
        tick.finish(_IDLE[tick.decision])
        return
    tick.finish("failed", error)
    # raised out here, so that the driver's error is not chained to it as its context
    raise CronFailed(f"{tick.failed_phase or 'cron'}: {error}")


def _is_failure(e: BaseException) -> bool:
    """A cancel (asyncio's, Modal's or Ctrl-C) is no failure; a `sys.exit` is."""
    return isinstance(e, (Exception, SystemExit))


# Loggers that can quote a driver's message: psycopg's pool logs each failed connection with the
# host and the user, SQLAlchemy and asyncio a driver's whole traceback, and two of the engine's
# warnings (a notification not sent, a rerun's end not recorded) the database's first line.
QUIET = ("psycopg", "sqlalchemy", "procrastinate", "asyncio", "corelata.store", "corelata.service")


def quiet_logs() -> None:
    """Keep driver messages out of the cron's log. The sweep's own warnings still show."""
    for name in QUIET:
        logging.getLogger(name).setLevel(logging.CRITICAL)
