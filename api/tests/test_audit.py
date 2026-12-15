"""The access audit over the API (CRL-216): one event per request to a route a person uses, with
who, what, which project, run and source, and the outcome; never a report's, a source's or a
statement's text."""

import json
import logging
import re
import uuid
from collections.abc import Iterator

import pytest
from corelata.audit_log import LOGGER_NAME
from corelata.config import AuthConfig
from fastapi import APIRouter

from corelata_api import audit
from corelata_api.audit import (
    ACTIONS,
    NOTE_KEY,
    ROUTE_KEY,
    AuditMiddleware,
    ProjectCache,
    route_actions,
)
from tests.conftest import STATEMENT, complete_queued, set_run_state, start_run

# The routes that record nothing, each for its reason. Every other route in the OpenAPI
# document, and every project, source, run, report, trace, claim, review and mark route with
# it, must record an event.
EXEMPT = {
    ("GET", "/api/health"),  # liveness, for load balancers: no user, no project
}


class Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())

    @property
    def events(self) -> list[dict]:
        return [json.loads(line) for line in self.lines]


@pytest.fixture
def events() -> Iterator[Collector]:
    collector = Collector()
    logger = logging.getLogger(LOGGER_NAME)
    logger.addHandler(collector)
    try:
        yield collector
    finally:
        logger.removeHandler(collector)


def _operations(api) -> list[tuple[str, str]]:
    paths = api.app.openapi()["paths"]
    return sorted((method.upper(), path) for path, ops in paths.items() for method in ops)


def _value(param: re.Match[str]) -> str:
    """A value for a path parameter: a fresh id, or a name an export route accepts."""
    return "trace.json" if param[0] == "{name}" else str(uuid.uuid4())


async def test_every_route_records_an_event(api, events):
    operations = _operations(api)
    assert set(ACTIONS) == set(operations) - EXEMPT, "a route without its audit action"
    for method, path in operations:
        before = len(events.lines)
        url = re.sub(r"\{[a-z_]+\}", _value, path)
        await api.client.request(method, url, json={} if method != "GET" else None)
        recorded = events.events[before:]
        if (method, path) in EXEMPT:
            assert recorded == [], path
            continue
        assert len(recorded) == 1, (method, path, recorded)
        [event] = recorded
        assert event["action"] == ACTIONS[(method, path)], (method, path)
        assert event["user"] == "anonymous" and event["outcome"] in (
            "allowed",
            "refused",
            "not_found",
        )


async def test_a_refused_sign_in_header_is_recorded_without_a_user(make_api, events):
    async with make_api(auth={"mode": "trusted_header"}) as api:
        run_id = str(uuid.uuid4())
        api.client.headers.update({"X-Remote-User": "   "})  # blank counts as missing
        refused = await api.client.get(f"/api/runs/{run_id}/report", params={"format": "pdf"})
        assert refused.status_code == 401
        del api.client.headers["X-Remote-User"]
        assert (await api.client.get("/api/projects")).status_code == 401
        assert (await api.client.get("/api/health")).status_code == 200
        api.client.headers.update({"X-Remote-User": "Zoë".encode()})  # UTF-8, as proxies send
        assert (await api.client.get("/api/projects")).status_code == 200
    first, second, allowed = events.events
    assert first["action"] == "auth.refused" and first["attempted"] == "report.view"
    assert (first["user"], first["outcome"], first["status"]) == (None, "refused", 401)
    assert first["run"] == run_id and first["project"] is None and "format" not in first
    assert (second["attempted"], second["user"]) == ("project.list", None)
    assert (allowed["action"], allowed["user"], allowed["outcome"]) == (
        "project.list",
        "Zoë",
        "allowed",
    )


async def test_a_request_refused_by_the_proxy_secret_is_recorded(make_api, events, monkeypatch):
    monkeypatch.setenv("CORELATA_PROXY_SECRET", "s3cret")
    async with make_api(
        auth={"mode": "trusted_header", "proxy_secret_env": "CORELATA_PROXY_SECRET"}
    ) as api:
        api.client.headers.update({"X-Remote-User": "ana", "X-Corelata-Proxy-Secret": "wrong"})
        assert (await api.client.get("/api/projects")).status_code == 401
        assert (await api.client.get("/")).status_code == 401  # not the API: not recorded
    [event] = events.events
    assert (event["action"], event["user"]) == ("auth.refused", None) and "attempted" not in event
    assert "s3cret" not in events.lines[0] and "wrong" not in events.lines[0]


async def test_a_report_session_names_who_did_what_and_never_the_text(make_api, events):
    async with make_api(auth={"mode": "trusted_header"}) as api:
        api.client.headers.update({"X-Remote-User": "ana"})
        run = await start_run(api)
        run_id, project_id = run["run_id"], run["project_id"]
        assert await complete_queued(api) == 1
        [source] = (await api.client.get(f"/api/projects/{project_id}/sources")).json()
        edited = await api.client.patch(
            f"/api/projects/{project_id}/sources/{source['id']}",
            json={"reliability_note": "Varna harbour master, reliable"},
        )
        assert edited.status_code == 200, edited.text
        base = f"/api/runs/{run_id}"
        assert (await api.client.get(f"{base}/report")).status_code == 200
        assert (
            await api.client.get(f"{base}/report", params={"download": True})
        ).status_code == 200
        assert (
            await api.client.get(f"{base}/report", params={"format": "docx"})
        ).status_code == 200
        assert (await api.client.get(f"{base}/exports/trace.json")).status_code == 200
        assert (await api.client.get(f"{base}/trace")).status_code == 200
        report = (await api.client.get(f"{base}/exports/report.json")).json()
        claim = report["claims"][0]["id"]
        assert (await api.client.get(f"{base}/claims/{claim}")).status_code == 200
        marked = await api.client.put(
            f"{base}/marks/{claim}", json={"mark": "disputed", "comment": "Varna is wrong"}
        )
        assert marked.status_code == 200, marked.text
        reviewed = await api.client.post(
            f"{base}/review", json={"action": "return", "note": "Say more about Varna"}
        )
        assert reviewed.status_code == 200, reviewed.text
        child = reviewed.json()["child"]["run_id"]
        assert (await api.client.post(f"/api/runs/{child}/cancel")).status_code == 200
        assert (await api.client.get(f"{base}/claims/no%20such%20claim")).status_code == 404
    for line in events.lines:
        assert "Varna" not in line and STATEMENT not in line and "port.txt" not in line
    assert all(e["user"] == "ana" for e in events.events)
    seen = [(e["action"], e.get("format"), e["outcome"]) for e in events.events]
    assert seen == [
        ("project.create", None, "allowed"),
        ("source.upload", None, "allowed"),
        ("run.start", None, "allowed"),
        ("source.list", None, "allowed"),
        ("source.edit", None, "allowed"),
        ("report.view", "html", "allowed"),
        ("report.download", "html", "allowed"),
        ("report.download", "docx", "allowed"),
        ("export.download", "trace.json", "allowed"),
        ("trace.view", None, "allowed"),
        ("export.download", "report.json", "allowed"),
        ("claim.view", None, "allowed"),
        ("claim.mark", None, "allowed"),
        ("run.review", None, "allowed"),
        ("run.cancel", None, "allowed"),
        ("claim.view", None, "not_found"),
    ]
    by_action = {e["action"]: e for e in events.events}
    assert [e["action"] for e in events.events if e["project"] != project_id] == []
    upload = by_action["source.upload"]
    assert upload["source"] == source["id"] and upload["already_in_project"] is False
    assert by_action["source.edit"]["source"] == source["id"]
    assert by_action["run.start"]["run"] == run_id and by_action["run.start"]["kind"] == "report"
    assert (
        by_action["claim.mark"]["claim"] == claim and by_action["claim.mark"]["mark"] == "disputed"
    )
    review = by_action["run.review"]
    assert (review["run"], review["decision"], review["child_run"]) == (run_id, "return", child)
    assert by_action["run.cancel"]["run"] == child
    assert events.events[-1]["claim"] == "invalid"


async def test_discoveries_and_run_lists_name_their_project(api, events):
    run = await start_run(api)
    project_id = run["project_id"]
    listed = await api.client.get("/api/runs", params={"project_id": project_id})
    assert listed.status_code == 200
    [source] = (await api.client.get(f"/api/projects/{project_id}/sources")).json()
    started = await api.client.post(
        "/api/discoveries", json={"project_id": project_id, "source_ids": [source["id"]]}
    )
    assert started.status_code == 202, started.text
    discovery_id = started.json()["discovery_id"]
    assert (await api.client.get(f"/api/discoveries/{discovery_id}")).status_code == 200
    await set_run_state(api.db, run["run_id"], "cancelled")  # the stream ends at once
    assert (await api.client.get(f"/api/runs/{run['run_id']}/events")).status_code == 200
    tail = {e["action"]: e for e in events.events[-5:]}
    assert tail["run.list"]["project"] == project_id
    assert tail["discovery.start"]["discovery"] == discovery_id
    assert tail["discovery.view"]["project"] == project_id
    assert tail["run.watch"]["project"] == project_id


async def test_off_records_nothing(make_api, events):
    async with make_api(audit={"events": False}) as api:
        assert (await api.client.get("/api/projects")).status_code == 200
        assert not any(
            isinstance(m.cls, type) and m.cls is AuditMiddleware for m in api.app.user_middleware
        )
    assert events.lines == []


async def test_the_file_sink_keeps_the_events(make_api, tmp_path):
    path = tmp_path / "audit" / "events.jsonl"
    async with make_api(audit={"sink": "file", "path": str(path)}) as api:
        assert (await api.client.post("/api/projects", json={"name": "x"})).status_code == 201
    [line] = path.read_text(encoding="utf-8").splitlines()  # written once the app has stopped
    assert json.loads(line)["action"] == "project.create"


async def test_an_internal_error_is_recorded_and_the_audit_never_fails_a_request(
    api, events, monkeypatch, caplog
):
    async def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("corelata.service.list_project_summaries", broken)
    assert (await api.client.get("/api/projects")).status_code == 500
    [error] = events.events
    assert (error["action"], error["outcome"], error["status"]) == ("project.list", "error", 500)

    async def lookup_fails(*args, **kwargs):
        raise OSError("database gone")

    monkeypatch.setattr("corelata.service.project_of", lookup_fails)
    with caplog.at_level(logging.WARNING, logger="corelata.api"):
        run_id = str(uuid.uuid4())
        assert (await api.client.get(f"/api/runs/{run_id}/trace")).status_code == 404
    lookup = events.events[-1]
    assert (lookup["action"], lookup["run"], lookup["project"]) == ("trace.view", run_id, None)
    assert any("was not looked up: database gone" in r.getMessage() for r in caplog.records)

    def unwritable(*args, **kwargs):
        raise TypeError("no")

    monkeypatch.setattr(audit, "emit", unwritable)
    with caplog.at_level(logging.WARNING, logger="corelata.api"):
        assert (await api.client.get("/api/packs")).status_code == 200
    assert "audit event not recorded" in [r.getMessage() for r in caplog.records]


async def test_the_project_cache_looks_each_run_up_once_and_stays_bounded(api, monkeypatch):
    run = await start_run(api)
    again = await api.client.post(
        "/api/runs",
        json={
            "project_id": run["project_id"],
            "source_ids": run["source_ids"],
            "value_statement": STATEMENT,
        },
    )
    assert again.status_code == 202, again.text
    calls: list[dict] = []
    real = audit.service.project_of

    async def counted(db, **ids):
        calls.append(ids)
        return await real(db, **ids)

    monkeypatch.setattr("corelata.service.project_of", counted)
    cache = ProjectCache(size=1)
    scope = {"app": api.app}
    for _ in range(2):
        assert await cache.project(scope, "run", run["run_id"]) == run["project_id"]
    assert len(calls) == 1
    assert await cache.project(scope, "run", again.json()["run_id"]) == run["project_id"]
    assert await cache.project(scope, "run", run["run_id"]) == run["project_id"]  # evicted
    assert len(calls) == 3
    assert await cache.project(scope, "run", str(uuid.uuid4())) is None
    assert await cache.project(scope, "discovery", str(uuid.uuid4())) is None
    no_context = {"app": type("App", (), {"state": object()})()}
    assert await cache.project(no_context, "run", again.json()["run_id"]) is None


def test_route_actions_skip_a_route_without_an_action():
    router = APIRouter()

    @router.get("/elsewhere")
    async def elsewhere() -> None: ...

    @router.get("/projects")
    async def projects() -> None: ...

    assert route_actions("/api", [router]) == {(projects, "GET"): ("/api/projects", "project.list")}


async def test_a_stream_that_fails_after_it_started_is_recorded_once(events):
    """The event goes out when the response starts; a failure after that adds none."""

    async def app(scope, receive, send):
        scope[NOTE_KEY][ROUTE_KEY] = (endpoint, {})
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("the stream broke")

    async def endpoint() -> None: ...

    middleware = AuditMiddleware(app, AuthConfig(), {(endpoint, "GET"): ("/api/x", "run.watch")})
    scope = {"type": "http", "method": "GET", "path": "/api/x", "headers": [], "app": None}
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    with pytest.raises(RuntimeError):
        await middleware(scope, None, send)
    [event] = events.events
    assert (event["action"], event["outcome"]) == ("run.watch", "allowed") and len(sent) == 1
