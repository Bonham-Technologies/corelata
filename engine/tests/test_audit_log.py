"""CRL-216: the access audit's events, sinks, settings and reader."""

import json
import logging
import threading
from datetime import UTC, datetime
from logging.handlers import QueueHandler
from pathlib import Path

import pytest
import yaml

from corelata import audit_log
from corelata.audit_log import (
    ANONYMOUS,
    INVALID,
    Outcome,
    Selection,
    append_line,
    check_audit_file,
    emit,
    event_line,
    format_event,
    outcome_of,
    read_events,
    start_audit_log,
    token,
    uuid_or_none,
)
from corelata.config import (
    _HASH_EXCLUDE,
    AUDIT_FILE,
    ConfigError,
    audit_file,
    config_hash,
    load_config,
    validate_config,
)
from tests.conftest import BASE_CONFIG

RUN = "5b0f3c1e-8a52-4d0e-9c41-0d2e7f6a9b13"
PROJECT = "0e7d2a64-1f3b-4c58-a9e0-6b4d8c2f1a57"


@pytest.fixture
def stop_audit():
    started: list[audit_log.AuditLog] = []
    yield started
    for one in started:
        one.stop()


def _start(cfg, stop_audit, stream=None) -> audit_log.AuditLog:
    started = start_audit_log(cfg, stream)
    assert started is not None
    stop_audit.append(started)
    return started


def test_an_event_is_one_json_line_of_ids_and_never_text():
    line = event_line(
        "report.view",
        user="ana",
        outcome=Outcome.ALLOWED,
        project=PROJECT,
        run=RUN,
        format="pdf",
        status=200,
        sources=[RUN, "the port of Varna handles grain"],
        claim="The port of Varna handles grain.",
        when=datetime(2026, 12, 15, 9, 30, tzinfo=UTC),
        skipped=None,
        **{"ts": "forged"},  # an extra never replaces a fixed field
    )
    assert "\n" not in line
    event = json.loads(line)
    assert list(event)[:8] == [
        "ts",
        "logger",
        "user",
        "action",
        "outcome",
        "project",
        "run",
        "source",
    ]
    assert event["ts"] == "2026-12-15T09:30:00+00:00" and event["logger"] == "corelata.audit"
    assert (event["user"], event["action"], event["outcome"]) == ("ana", "report.view", "allowed")
    assert (event["project"], event["run"], event["source"]) == (PROJECT, RUN, None)
    assert event["format"] == "pdf" and event["status"] == 200
    assert event["sources"] == [RUN, INVALID] and event["claim"] == INVALID
    assert "skipped" not in event and "Varna" not in line


def test_values_and_outcomes():
    assert token(None) is None and token("src12") == "src12" and token("a b") == INVALID
    assert token("x" * 81) == INVALID and token(42) == "42"
    assert uuid_or_none(RUN.upper()) == RUN and uuid_or_none("nope") is None
    assert uuid_or_none(None) is None
    assert [outcome_of(s) for s in (200, 202, 304, 401, 404, 409, 422, 500, 503)] == [
        "allowed",
        "allowed",
        "allowed",
        "refused",
        "not_found",
        "refused",
        "refused",
        "error",
        "error",
    ]


def test_settings_default_on_to_stderr_and_stay_out_of_the_config_hash(make_config, tmp_path):
    cfg = make_config()
    assert (cfg.audit.events, cfg.audit.sink, cfg.audit.path) == (True, "stderr", None)
    # the hashed dump is the one from before CRL-216: runs keep their config hash
    assert '"audit":{"store_llm_io":true}' in cfg.model_dump_json(exclude=_HASH_EXCLUDE)
    other = make_config(audit={"events": False, "sink": "file", "path": str(tmp_path / "a")})
    assert config_hash(other) == config_hash(cfg)
    assert config_hash(make_config(audit={"store_llm_io": False})) != config_hash(cfg)
    assert (
        audit_file(cfg) == cfg.storage.path / AUDIT_FILE == Path("/data/files/audit/events.jsonl")
    )
    assert audit_file(other) == tmp_path / "a"


def test_the_file_sink_needs_a_path_without_a_files_volume(make_config, monkeypatch):
    for var in ("CORELATA_S3_ACCESS_KEY_ID", "CORELATA_S3_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(var, "x")
    s3 = {"kind": "s3", "bucket": "bkt"}
    cfg = make_config(storage=s3, audit={"sink": "file"})
    assert audit_file(cfg) is None
    [issue] = validate_config(cfg)
    assert issue.level == "error" and issue.message.startswith("audit.path: set it")
    assert validate_config(make_config(storage=s3, audit={"sink": "file", "path": "/a"})) == []
    assert validate_config(make_config(storage=s3, audit={"sink": "file", "events": False})) == []
    [warning] = validate_config(make_config(audit={"path": "/a"}))
    assert warning.level == "warning" and "audit.sink is stderr" in warning.message


def test_a_relative_audit_path_is_relative_to_the_config_file(tmp_path):
    path = tmp_path / "corelata.yaml"
    data = {**BASE_CONFIG, "audit": {"sink": "file", "path": "logs/audit.jsonl"}}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    cfg, _ = load_config(path)
    assert audit_file(cfg) == tmp_path / "logs" / "audit.jsonl"
    data["audit"] = {"sink": "syslog"}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ConfigError, match="audit.sink"):
        load_config(path)


def test_off_means_no_sink(make_config):
    assert start_audit_log(make_config(audit={"events": False})) is None


def test_the_file_sink_appends_one_line_per_event_from_a_thread(make_config, tmp_path, stop_audit):
    path = tmp_path / "volume" / "audit" / "events.jsonl"  # its directory does not exist yet
    cfg = make_config(audit={"sink": "file", "path": str(path)})
    started = _start(cfg, stop_audit)
    emit("project.create", user="ana", outcome=Outcome.ALLOWED, project=PROJECT)
    emit("auth.refused", user=None, outcome=Outcome.REFUSED, status=401)
    started.flush()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["action"] for line in lines] == ["project.create", "auth.refused"]
    assert path.stat().st_mode & 0o777 == 0o640
    assert path.parent.stat().st_mode & 0o777 == 0o750  # with the usual umask 022


def test_the_stderr_sink_and_replacing_an_earlier_one(make_config, stop_audit, tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    _start(make_config(audit={"sink": "file", "path": str(first)}), stop_audit)
    with second.open("w", encoding="utf-8") as stream:
        started = _start(make_config(), stop_audit, stream)
        emit("run.view", user=ANONYMOUS, outcome=Outcome.ALLOWED, run=RUN)
        started.flush()
    assert json.loads(second.read_text(encoding="utf-8"))["user"] == ANONYMOUS
    assert not first.exists()  # the earlier sink was detached
    handlers = logging.getLogger("corelata.audit").handlers
    assert [h for h in handlers if isinstance(h, QueueHandler)] == [started.handler]


def test_lines_from_several_writers_never_interleave(tmp_path):
    """O_APPEND and one write per line: what several API workers rely on."""
    path = tmp_path / "events.jsonl"
    line = event_line("trace.view", user="u" * 300, outcome=Outcome.ALLOWED, run=RUN)

    def write() -> None:
        for _ in range(200):
            append_line(path, (line + "\n").encode())

    threads = [threading.Thread(target=write) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1200 and set(lines) == {line}


def test_a_sink_that_fails_is_a_warning_never_an_error(make_config, tmp_path, stop_audit, caplog):
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("", encoding="utf-8")
    cfg = make_config(audit={"sink": "file", "path": str(blocked / "events.jsonl")})
    started = _start(cfg, stop_audit)
    with caplog.at_level(logging.WARNING, logger="corelata.audit_sink"):
        emit("run.view", user="ana", outcome=Outcome.ALLOWED, run=RUN)
        started.flush()
        emit("run.view", user="ana", outcome="sideways")  # type: ignore[arg-type]
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("audit event not written to") for m in messages)
    assert "audit event run.view not recorded" in messages
    with pytest.raises(OSError):
        check_audit_file(blocked / "events.jsonl")
    check_audit_file(tmp_path / "new" / "events.jsonl")
    assert (tmp_path / "new" / "events.jsonl").read_bytes() == b""


def test_the_stderr_sink_reports_a_closed_stream(make_config, stop_audit, tmp_path, caplog):
    stream = (tmp_path / "s").open("w", encoding="utf-8")
    started = _start(make_config(), stop_audit, stream)
    stream.close()
    with caplog.at_level(logging.WARNING, logger="corelata.audit_sink"):
        emit("run.view", user="ana", outcome=Outcome.ALLOWED, run=RUN)
        started.flush()
    assert "audit event not written to stderr" in [r.getMessage() for r in caplog.records]


class _StuckStream:
    """A stream whose writes wait until it is let go: a full disk, a blocked pipe."""

    def __init__(self) -> None:
        self.writing = threading.Event()
        self.go = threading.Event()
        self.lines: list[str] = []

    def write(self, text: str) -> None:
        self.writing.set()
        assert self.go.wait(10)
        self.lines.append(text)

    def flush(self) -> None:
        pass


def _sink_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "corelata.audit_sink"]


def test_a_full_queue_drops_and_counts_events_and_never_waits(
    make_config, stop_audit, monkeypatch, caplog
):
    """CRL-255: a stuck sink fills the queue; an event that finds it full is dropped at once,
    counted and reported, and the queue takes events again once the sink moves."""
    monkeypatch.setattr(audit_log, "QUEUE_SIZE", 2)
    monkeypatch.setattr(audit_log, "DROP_WARN_EVERY", 2)
    stream = _StuckStream()
    started = _start(make_config(), stop_audit, stream)
    with caplog.at_level(logging.WARNING, logger="corelata.audit_sink"):
        emit("run.view", user="ana", outcome=Outcome.ALLOWED, run=RUN)
        assert stream.writing.wait(10)  # the writer holds the first event, stuck
        for _ in range(2):  # the queue's room
            emit("run.view", user="ana", outcome=Outcome.ALLOWED, run=RUN)
        assert started.dropped == 0 and _sink_warnings(caplog) == []
        for _ in range(3):
            emit("run.view", user="ana", outcome=Outcome.ALLOWED, run=RUN)
        assert started.dropped == 3
        assert _sink_warnings(caplog) == [
            "audit queue full (2 events): 1 events dropped (1 since it started)",
            "audit queue full (2 events): 2 events dropped (2 since it started)",
        ]
        stream.go.set()
        started.flush()
        emit("trace.view", user="ana", outcome=Outcome.ALLOWED, run=RUN)
        started.flush()
        assert _sink_warnings(caplog)[2:] == [
            "audit queue taking events again after dropping 3 (3 since it started)"
        ]
        started.stop()
        assert _sink_warnings(caplog)[3:] == ["audit sink stopped: 3 events were dropped"]
    actions = [json.loads(line)["action"] for line in "".join(stream.lines).splitlines()]
    assert actions == ["run.view"] * 3 + ["trace.view"]


def test_stopping_a_stuck_sink_gives_up_after_its_timeout(
    make_config, stop_audit, monkeypatch, caplog
):
    """CRL-255: shutdown writes what is queued, but never waits on a stuck sink for longer
    than STOP_TIMEOUT_S, whether the stop finds room in the queue or not."""
    monkeypatch.setattr(audit_log, "QUEUE_SIZE", 1)
    monkeypatch.setattr(audit_log, "STOP_TIMEOUT_S", 0.05)
    stream = _StuckStream()
    started = _start(make_config(), stop_audit, stream)
    with caplog.at_level(logging.WARNING, logger="corelata.audit_sink"):
        emit("run.view", user="ana", outcome=Outcome.ALLOWED, run=RUN)
        assert stream.writing.wait(10)
        emit("run.view", user="ana", outcome=Outcome.ALLOWED, run=RUN)  # the queue is full
        started.stop()  # no room for the stop
        assert _sink_warnings(caplog) == [
            "audit sink stopped with about 1 events not written after 0.05 s"
        ]
        assert started.writer.thread is not None and started.writer.thread.is_alive()
        caplog.clear()
        monkeypatch.setattr(audit_log, "STOP_TIMEOUT_S", 10.0)
        stream.go.set()
        started.stop()  # the sink moves: the queued event is written and the thread ends
        assert _sink_warnings(caplog) == []
    assert started.writer.thread is None
    assert len(stream.lines) == 2
    started.stop()  # stopping again does nothing


def test_stopping_waits_no_longer_than_its_timeout_for_the_writer(make_config, stop_audit):
    stream = _StuckStream()
    started = _start(make_config(), stop_audit, stream)
    emit("run.view", user="ana", outcome=Outcome.ALLOWED, run=RUN)
    assert stream.writing.wait(10)
    assert started.writer.stop(0.05) is False  # the stop is queued; the writer is stuck
    stream.go.set()
    assert started.writer.stop(10.0) is True  # without queueing a second stop
    assert started.queue.qsize() == 0


def test_reading_selects_by_time_user_and_project(tmp_path):
    path = tmp_path / "events.jsonl"
    rows = [
        event_line(
            "project.create",
            user="ana",
            outcome=Outcome.ALLOWED,
            project=PROJECT,
            when=datetime(2026, 12, 1, tzinfo=UTC),
        ),
        event_line(
            "report.download",
            user="bo",
            outcome=Outcome.ALLOWED,
            project=PROJECT,
            run=RUN,
            format="pdf",
            when=datetime(2026, 12, 10, tzinfo=UTC),
        ),
        "not json",
        "[1, 2]",
        "",
        json.dumps({"ts": "yesterday", "user": "bo"}),
        json.dumps({"ts": "2026-12-12T00:00:00", "user": "bo", "project": None}),
    ]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    everything = read_events(path, Selection())
    assert len(list(everything)) == 4 and everything.unreadable == 2
    assert len(list(everything)) == 4 and everything.unreadable == 2  # read again, not added up
    since = datetime(2026, 12, 5, tzinfo=UTC)
    assert [e["action"] for e in read_events(path, Selection(project=PROJECT))] == [
        "project.create",
        "report.download",
    ]
    by_bo = list(read_events(path, Selection(since=since, user="bo")))
    assert [e.get("action") for e in by_bo] == ["report.download", None]
    assert list(read_events(path, Selection(user="cy"))) == []
    assert format_event(by_bo[0]) == (
        f"2026-12-10T00:00:00+00:00  bo  report.download  allowed  project={PROJECT}  "
        f"run={RUN}  format=pdf"
    )
    assert format_event({"user": None}) == "-  -  -  -"
    with pytest.raises(FileNotFoundError):
        list(read_events(tmp_path / "none", Selection()))


def test_the_reader_gives_each_event_as_it_reads_it(tmp_path, monkeypatch):
    """CRL-297: `corelata audit` on a file of gigabytes holds one line at a time, not the file."""
    path = tmp_path / "events.jsonl"
    total = 50_000
    with path.open("w", encoding="utf-8") as f:
        for i in range(total):
            f.write(json.dumps({"ts": "2026-12-01T00:00:00+00:00", "user": "ana", "n": i}) + "\n")
    read: list[int] = []
    real_lines = audit_log._lines

    def counted(p):
        for line in real_lines(p):
            read.append(1)
            yield line

    monkeypatch.setattr(audit_log, "_lines", counted)
    reading = read_events(path, Selection(user="ana"))
    assert read == []  # nothing is read until it is iterated
    events = iter(reading)
    assert [next(events)["n"] for _ in range(3)] == [0, 1, 2]
    assert len(read) == 3
    assert sum(1 for _ in events) == total - 3 and len(read) == total
