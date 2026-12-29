"""CRL-312: what the hosted cron writes to its log, and CRL-313: what it tries again. app.py's own
`cron()` and the engine's own `cron_pass` run here, behind a stand-in for Modal, for the database
and for the three steps that reach it (engine/tests/worker/test_on_demand.py runs those on a real
one)."""

import asyncio
import contextlib
import itertools
import json
import logging
import traceback
import types
from datetime import datetime
from unittest import mock

import psycopg
import pytest
from psycopg.errors import ConnectionTimeout, InvalidPassword
from psycopg_pool import PoolTimeout
from sqlalchemy.exc import OperationalError

import corelata.worker.app as worker_app
import ticks
from corelata.worker.app import QueueStatus
from corelata.worker.connect_retry import ConnectRetry
from settings import HERE, HOSTED_TEMPLATE
from test_settings import ENV, SECRETS, URL
from ticks import QUIET, CronFailed, Tick, run_tick, safe_error

MARKER = "s3cr3t-marker"
IDLE = QueueStatus(due=False, stalled=False, live_worker=False)
PHASES = ["config_guard", "orphan_sweep", "discovery_expiry", "queue_check"]
STEPS = {
    "orphan_sweep": "sweep_orphans",
    "discovery_expiry": "expire_discoveries",
    "queue_check": "queue_status",
}
SWEEPS = ["sweep_orphans", "dispose", "expire_discoveries", "dispose"]
DUE = QueueStatus(due=True, stalled=False, live_worker=False)
FIELDS = [
    "event",
    "v",
    "kind",
    "tick",
    "ts",
    "app",
    "dependency",
    "phase",
    "attempt",
    "elapsed_ms",
    "outcome",
    "error",
    "decision",
    "due",
    "stalled",
]


def database_error():
    """What SQLAlchemy raised on 2026-12-22, with a marker everywhere a secret could be."""
    cause = ConnectionTimeout(f"connection to {MARKER}.example failed: password {MARKER}")
    error = OperationalError(f"SELECT '{MARKER}'", {"job": MARKER}, cause)
    error.__cause__ = cause
    return error


def fake_modal():
    """The parts of `modal` that app.py uses when it is imported; a function keeps its `spawn`."""

    def function(**_):
        def decorate(f):
            f.spawn = mock.Mock()
            return f

        return decorate

    def passes(*_, **__):
        return lambda f: f

    modal = types.ModuleType("modal")
    modal.App = lambda name: types.SimpleNamespace(function=function)
    modal.is_local = lambda: True
    modal.concurrent = modal.asgi_app = modal.fastapi_endpoint = passes
    for name in ("Secret", "Image", "Period", "Cron", "Function"):
        setattr(modal, name, mock.MagicMock())
    return modal


@pytest.fixture
def hosted(tmp_path, monkeypatch):
    """app.py with its real guard and config, on an idle queue. `calls` lists the steps run and
    the databases closed, `connects` what each connection for a sweep ends in (nothing: it is
    made), `waits` the pauses before a second try, which pass at once. A step's result, or a
    list of them, one a call, is in `results`."""
    loggers = [logging.getLogger(name) for name in QUIET]
    levels = [logger.level for logger in loggers]
    app = types.ModuleType("hosted_app")
    app.__file__ = str(HERE / "app.py")
    with mock.patch.dict("sys.modules", modal=fake_modal()):
        source = (HERE / "app.py").read_text(encoding="utf-8")
        exec(compile(source, app.__file__, "exec"), app.__dict__)
    app.CONFIG, app.RENDERED = HOSTED_TEMPLATE, tmp_path / "corelata.yaml"
    app.calls, app.connects, app.waits = [], [], []
    for name in ("PGOPTIONS", "PGSERVICE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {**dict.fromkeys(SECRETS, "x" * 32), **ENV}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("CORELATA_DATABASE_URL", URL)

    def step(name, result):
        async def run(*_, **__):
            app.calls.append(name)
            end = app.results[name]
            if isinstance(end, list):
                end = end.pop(0)
            if isinstance(end, BaseException):
                raise end
            return end

        monkeypatch.setattr(worker_app, name, run)
        return result

    app.results = {name: step(name, ([], [])) for name in STEPS.values()}
    app.results["queue_status"] = IDLE

    class Database:
        def __init__(self, url):
            assert url == URL
            self.engine = self

        @contextlib.asynccontextmanager
        async def connect(self):
            if app.connects and (end := app.connects.pop(0)):
                raise end
            yield

        async def dispose(self):
            app.calls.append("dispose")

    async def pause(seconds):
        app.waits.append(seconds)

    app.Database = Database
    monkeypatch.setattr(worker_app, "Database", Database)
    monkeypatch.setattr(worker_app, "ConnectRetry", lambda: ConnectRetry(sleep=pause))
    yield app
    for logger, level in zip(loggers, levels, strict=True):
        logger.setLevel(level)


def lines(capsys):
    """The lines written since the last read: every one is an event with exactly the fields."""
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    for e in events:
        assert list(e) == FIELDS
        assert (e["event"], e["v"], e["app"]) == ("hosted_cron", 1, "corelata")
        assert e["ts"].endswith("Z") and datetime.fromisoformat(e["ts"])
        assert isinstance(e["elapsed_ms"], int) and e["elapsed_ms"] >= 0
    assert len({e["tick"] for e in events}) == 1
    assert [e["kind"] for e in events] == ["phase"] * (len(events) - 1) + ["tick"]
    return events


@pytest.mark.parametrize(
    ("queue", "outcome", "decision"),
    [
        ((False, False, False), "idle", "none"),
        ((False, False, True), "live_worker", "live_worker"),
        ((True, False, True), "live_worker", "live_worker"),
        ((True, False, False), "spawn_requested", "spawn"),
        ((False, True, False), "spawn_requested", "spawn"),
        ((False, True, True), "spawn_requested", "spawn"),
        ((True, True, False), "spawn_requested", "spawn"),
        ((True, True, True), "spawn_requested", "spawn"),
    ],
)
def test_a_tick_says_what_it_found_and_asked_for(hosted, capsys, queue, outcome, decision):
    due, stalled, live = queue
    hosted.results["queue_status"] = QueueStatus(due=due, stalled=stalled, live_worker=live)
    hosted.cron()
    events = lines(capsys)
    spawned = decision == "spawn"
    assert [e["phase"] for e in events[:-1]] == PHASES + ["spawn"] * spawned
    assert {e["outcome"] for e in events[:-1]} == {"ok"}
    end = events[-1]
    assert (end["outcome"], end["decision"]) == (outcome, decision)
    assert (end["due"], end["stalled"], end["error"], end["phase"]) == (due, stalled, None, None)
    # the steps once each, the database closed, and one spawn at most
    assert hosted.calls == [*SWEEPS, "queue_status"]
    assert hosted.worker.spawn.call_count == spawned


def test_the_decision_is_unknown_until_the_queue_is_read(hosted, capsys):
    hosted.results["queue_status"] = DUE
    hosted.cron()
    events = lines(capsys)
    assert [e["decision"] for e in events] == ["unknown"] * 4 + ["spawn"] * 2
    assert [e["due"] for e in events] == [None] * 4 + [True] * 2


@pytest.mark.parametrize("error", [ConnectionTimeout(MARKER), PoolTimeout(MARKER)])
@pytest.mark.parametrize(("queue", "outcome"), [(DUE, "spawn_requested"), (IDLE, "idle")])
def test_a_timeout_then_an_answer_is_one_more_read(hosted, capsys, caplog, error, queue, outcome):
    """CRL-313: two reads, one pause, and one spawn when the second read finds work."""
    hosted.results["queue_status"] = [error, queue]
    hosted.cron()
    events = lines(capsys)
    assert hosted.calls == [*SWEEPS, "queue_status", "queue_status"]  # neither sweep again
    assert len(hosted.waits) == 1 and 1 <= hosted.waits[0] <= 4
    assert hosted.worker.spawn.call_count == queue.needs_worker
    reads = [e for e in events if e["phase"] == "queue_check"]
    assert [(e["attempt"], e["outcome"], e["error"]) for e in reads] == [
        (1, "failed", type(error).__name__),
        (2, "ok", None),
    ]
    end = events[-1]
    assert (end["attempt"], end["outcome"], end["error"]) == (2, outcome, None)
    assert MARKER not in json.dumps(events) + caplog.text


@pytest.mark.parametrize("sweep", [0, 1])
def test_a_sweep_is_tried_again_only_before_its_first_statement(hosted, capsys, sweep):
    hosted.connects = [None] * sweep + [database_error()]
    hosted.cron()
    tried = [e["phase"] for e in lines(capsys)[1:-1]]
    phases = PHASES[1:]
    assert tried == [*phases[: sweep + 1], *phases[sweep:]]
    # each sweep ran once, and the failed try's database was closed before the next
    assert hosted.calls == [*SWEEPS[: 2 * sweep], "dispose", *SWEEPS[2 * sweep :], "queue_status"]


def test_two_failed_ticks_then_a_recovery(hosted, capsys):
    """Each failed tick is one failure in Modal; the tick that recovers starts one worker."""
    late = [PoolTimeout(MARKER), ConnectionTimeout(MARKER)]
    hosted.results["queue_status"] = [*late, *late, DUE]
    for _ in range(2):
        with pytest.raises(CronFailed, match="^queue_check: ConnectionTimeout$") as caught:
            hosted.cron()
        events = lines(capsys)
        assert [e["outcome"] for e in events] == ["ok"] * 3 + ["failed"] * 3
        assert (events[-1]["attempt"], events[-1]["decision"]) == (2, "unknown")
        assert MARKER not in "".join(traceback.format_exception(caught.value))
        hosted.worker.spawn.assert_not_called()
    hosted.cron()
    assert lines(capsys)[-1]["outcome"] == "spawn_requested"
    assert hosted.worker.spawn.call_count == 1 and len(hosted.waits) == 2


@pytest.mark.parametrize(
    "error",
    [psycopg.OperationalError(MARKER), InvalidPassword(MARKER), ValueError(MARKER)],
)
def test_a_lasting_failure_is_not_tried_again(hosted, capsys, error):
    hosted.results["queue_status"] = error
    with pytest.raises(CronFailed, match=f"^queue_check: {type(error).__name__}$"):
        hosted.cron()
    assert lines(capsys)[-1]["attempt"] == 1
    assert hosted.waits == [] and hosted.calls.count("queue_status") == 1


@pytest.mark.parametrize("phase", STEPS)
def test_a_database_failure_names_its_step_and_nothing_else(hosted, capsys, caplog, phase):
    hosted.results[STEPS[phase]] = database_error()
    with pytest.raises(CronFailed) as caught:
        hosted.cron()
    events = lines(capsys)
    done = PHASES[: PHASES.index(phase) + 1]
    again = phase == "queue_check"  # the only step tried again once it has its connection
    assert [e["phase"] for e in events] == [*done, *[phase] * again, phase]
    for e in events[-2:]:
        assert (e["outcome"], e["error"]) == ("failed", "ConnectionTimeout")
        assert (e["dependency"], e["decision"], e["due"]) == ("shared-postgres", "unknown", None)
    every = [*SWEEPS, "queue_status", "queue_status"]
    assert hosted.calls == every[: 2 * (len(done) - 1)]  # no later step ran
    hosted.worker.spawn.assert_not_called()
    assert str(caught.value) == f"{phase}: ConnectionTimeout"
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    shown = "".join(traceback.format_exception(caught.value)) + json.dumps(events) + caplog.text
    assert MARKER not in shown


def test_the_guard_still_refuses_another_database(hosted, capsys, monkeypatch):
    monkeypatch.setenv("CORELATA_DATABASE_URL", URL.replace("/corelata?", f"/{MARKER}?"))
    with pytest.raises(CronFailed, match="^config_guard: ValueError$") as caught:
        hosted.cron()
    events = lines(capsys)
    assert [e["phase"] for e in events] == ["config_guard"] * 2
    assert events[-1]["dependency"] == "corelata-config"
    assert hosted.calls == []
    assert MARKER not in "".join(traceback.format_exception(caught.value))


def test_a_failed_spawn_is_a_failure(hosted, capsys):
    hosted.results["queue_status"] = DUE
    hosted.worker.spawn.side_effect = RuntimeError(MARKER)
    with pytest.raises(CronFailed, match="^spawn: RuntimeError$"):
        hosted.cron()
    end = lines(capsys)[-1]
    assert (end["phase"], end["dependency"], end["outcome"]) == ("spawn", "modal", "failed")
    assert (end["decision"], end["due"]) == ("spawn", True)
    assert hosted.worker.spawn.call_count == 1


def test_a_database_that_does_not_close_fails_its_step(hosted, capsys, monkeypatch):
    async def dispose(self):
        raise database_error()

    monkeypatch.setattr(hosted.Database, "dispose", dispose)
    with pytest.raises(CronFailed, match="^orphan_sweep: ConnectionTimeout$"):
        hosted.cron()
    assert [e["outcome"] for e in lines(capsys)] == ["ok", "failed", "failed"]
    assert hosted.calls == ["sweep_orphans"]  # its work is done, so it is not tried again


def test_a_failure_between_the_steps_still_ends_the_tick(capsys):
    """Nothing of `cron_pass` runs outside a step today; a line would still say the run failed."""

    def check(phase):
        with phase("orphan_sweep"):
            pass
        raise database_error()

    with pytest.raises(CronFailed, match="^cron: ConnectionTimeout$"):
        run_tick(Tick("corelata"), check, mock.Mock())
    events = lines(capsys)
    assert [e["outcome"] for e in events] == ["ok", "failed"]
    assert events[-1]["phase"] is None


@pytest.mark.parametrize("stop", [asyncio.CancelledError, KeyboardInterrupt])
def test_a_cancel_stays_a_cancel(hosted, capsys, stop):
    cancelled = stop(MARKER)
    cancelled.__context__ = database_error()
    hosted.results["expire_discoveries"] = cancelled
    with pytest.raises(stop) as caught:
        hosted.cron()
    events = lines(capsys)
    assert [e["outcome"] for e in events] == ["ok", "ok", "cancelled", "cancelled"]
    assert {e["error"] for e in events} == {None}
    assert hosted.calls == SWEEPS and hosted.waits == []
    assert MARKER not in "".join(traceback.format_exception(caught.value))


def test_logs_that_can_quote_a_driver_stay_out(hosted, capsys, caplog):
    def queue_status(*_, **__):
        logging.getLogger("psycopg.pool").warning("error connecting in 'pool-1': %s", MARKER)
        logging.getLogger("sqlalchemy.pool.impl.QueuePool").error("%s", MARKER)
        logging.getLogger("corelata.store").warning("notification not sent: %s", MARKER)
        logging.getLogger("corelata.service").warning("not recorded: %s", MARKER)
        logging.getLogger("corelata.worker").warning("ours")
        return IDLE

    hosted.results["queue_status"] = IDLE
    with mock.patch.object(worker_app, "queue_status", mock.AsyncMock(side_effect=queue_status)):
        hosted.cron()
    lines(capsys)
    assert MARKER not in caplog.text and "ours" in caplog.text


def test_elapsed_times_follow_the_monotonic_clock():
    written = []
    clock = itertools.count(100, 0.25)
    tick = Tick("corelata", emit=written.append, clock=lambda: next(clock))
    with tick.phase("orphan_sweep"):
        pass
    tick.finish("idle")
    assert [json.loads(w)["elapsed_ms"] for w in written] == [250, 750]


def test_a_second_attempt_is_counted_and_clears_the_failure():
    """What a step tried again (CRL-313) writes: a phase entered again, in the same tick."""
    written = []
    tick = Tick("corelata", emit=written.append)
    with pytest.raises(OperationalError), tick.phase("queue_check"):
        raise database_error()
    with tick.phase("queue_check"):
        pass
    tick.finish("idle")
    events = [json.loads(w) for w in written]
    assert [(e["attempt"], e["outcome"], e["phase"]) for e in events] == [
        (1, "failed", "queue_check"),
        (2, "ok", "queue_check"),
        (2, "idle", None),
    ]


def test_a_sys_exit_is_a_failure():
    def check(phase):
        with phase("config_guard"):
            raise SystemExit(MARKER)

    with pytest.raises(CronFailed, match="^config_guard: SystemExit$"):
        run_tick(Tick("corelata", emit=lambda _: None), check, mock.Mock())


def _chained(error, **links):
    for name, value in links.items():
        setattr(error, name, value)
    return error


def _loop():
    a, b = RuntimeError(), RuntimeError()
    a.__cause__, b.__cause__ = b, a
    return a


@pytest.mark.parametrize(
    ("error", "name"),
    [
        (database_error(), "ConnectionTimeout"),
        (OperationalError("q", {}, ConnectionTimeout()), "ConnectionTimeout"),  # only `orig`
        (_chained(RuntimeError(), __context__=ConnectionTimeout()), "ConnectionTimeout"),
        (ExceptionGroup("g", [KeyError(), ConnectionTimeout()]), "ConnectionTimeout"),
        (type("PasswordOfACustomer", (Exception,), {})(), "other"),
        (type("MyTimeout", (TimeoutError,), {})(), "TimeoutError"),  # a base it knows
        (_loop(), "RuntimeError"),
    ],
)
def test_the_named_class_is_the_most_telling_safe_one(error, name):
    assert safe_error(error) == name
    assert name in (*ticks.SAFE_ERRORS, "other")
