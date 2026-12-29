"""CRL-214: project groups. With `auth.groups_header` set, a project that names groups is read only
by callers the sign-in proxy puts in one of them, and by `auth.admin_groups`; every other caller
gets the 404 an unknown id gets, from every route that names the project, its sources, runs,
reports, traces, claims, marks, events or discoveries. Unset, nothing changes."""

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from corelata import service
from corelata.store import runs
from fastapi.routing import iter_route_contexts
from sqlalchemy import text

from corelata_api import access
from tests.conftest import STATEMENT, Api, coglossa_export, complete_queued
from tests.test_passages import LONG, PAGE

GROUPS_HEADER = "X-Forwarded-Groups"
ON = {"mode": "trusted_header", "groups_header": GROUPS_HEADER, "admin_groups": ["ops"]}
COGLOSSA = {"coglossa": {"base_url": "http://coglossa.test"}}
USER = {"X-Remote-User": "ana"}


def as_(*groups: str) -> dict[str, str]:
    return {**USER, GROUPS_HEADER: ", ".join(groups)}


RED, OPS = as_("red"), as_("ops")
# callers who cannot read `red`: in another group, with no groups header, with an empty one
HIDDEN_CALLERS = {
    "blue": as_("blue"),
    "no header": USER,
    "empty header": {**USER, GROUPS_HEADER: ""},
}
BLUE = HIDDEN_CALLERS["blue"]


# ---------------------------------------------------------------- the routes, classified


@dataclass
class Case:
    """A request against project `red`. Strings in it name ids as {project}, {run} (a completed
    report run), {queued} (a run not started), {discovery}, {claim}, {sid} (a source id)."""

    method: str
    url: str
    json: Any = None
    params: dict[str, str] | None = None
    upload: bool = False
    bad: dict[str, Any] | None = None  # the same request with an invalid body, query or path
    member: int = 200  # what a member of `red` gets
    admin: int | None = None  # what an admin gets after the member's request; None: `member`


PASSAGES = "/api/runs/{run}/sources/src1/passages"
ROUTE_CASES: dict[tuple[str, str], Case] = {
    ("GET", "/api/projects/{project_id}"): Case("GET", "/api/projects/{project}"),
    ("GET", "/api/projects/{project_id}/sources"): Case("GET", "/api/projects/{project}/sources"),
    ("POST", "/api/projects/{project_id}/sources"): Case(
        "POST",
        "/api/projects/{project}/sources",
        upload=True,
        bad={"data": {"access": "a term no lexicon has"}},  # the statement check's 422
        member=201,
    ),
    ("POST", "/api/projects/{project_id}/sources/from-coglossa"): Case(
        "POST",
        "/api/projects/{project}/sources/from-coglossa",
        json={"run_id": "run-42"},
        bad={"json": {"run_id": ""}},
        member=201,
        admin=200,  # the project has that export already
    ),
    ("PATCH", "/api/projects/{project_id}/sources/{source_id}"): Case(
        "PATCH",
        "/api/projects/{project}/sources/{sid}",
        json={"origin": "Varna Daily"},
        bad={"json": {"origin": "x" * 100_000}},
    ),
    ("POST", "/api/discoveries"): Case(
        "POST",
        "/api/discoveries",
        json={"project_id": "{project}", "source_ids": ["{sid}"]},
        bad={"json": {"project_id": "{project}", "source_ids": []}},
        member=202,
    ),
    ("GET", "/api/discoveries/{discovery_id}"): Case("GET", "/api/discoveries/{discovery}"),
    ("GET", "/api/runs"): Case(
        "GET",
        "/api/runs",
        params={"project_id": "{project}"},
        bad={"params": {"project_id": "{project}", "before": "not a cursor"}},
    ),
    ("POST", "/api/runs"): Case(
        "POST",
        "/api/runs",
        json={"project_id": "{project}", "source_ids": ["{sid}"], "value_statement": STATEMENT},
        bad={"json": {"project_id": "{project}", "kind": "check"}},  # _validate's 422
        member=202,
    ),
    ("GET", "/api/runs/{run_id}"): Case("GET", "/api/runs/{run}"),
    ("GET", "/api/runs/{run_id}/events"): Case("GET", "/api/runs/{run}/events"),
    ("POST", "/api/runs/{run_id}/cancel"): Case(
        "POST", "/api/runs/{queued}/cancel", admin=409
    ),  # the member's request ended it
    ("POST", "/api/runs/{run_id}/review"): Case(
        "POST",
        "/api/runs/{run}/review",
        json={"action": "accept"},
        bad={"json": {"action": "approve"}},
    ),
    ("GET", "/api/runs/{run_id}/report"): Case(
        "GET",
        "/api/runs/{run}/report",
        params={"format": "html"},
        bad={"params": {"format": "exe"}},
    ),
    ("GET", "/api/runs/{run_id}/exports/{name}"): Case(
        "GET", "/api/runs/{run}/exports/trace.json", bad={"url": "/api/runs/{run}/exports/x.exe"}
    ),
    ("GET", "/api/runs/{run_id}/trace"): Case("GET", "/api/runs/{run}/trace"),
    ("GET", "/api/runs/{run_id}/findings"): Case("GET", "/api/runs/{run}/findings"),
    ("GET", "/api/runs/{run_id}/claims/{claim_id}"): Case("GET", "/api/runs/{run}/claims/{claim}"),
    ("GET", "/api/runs/{run_id}/sources/{source_id}/passages"): Case(
        "GET", PASSAGES, params={"which": "read"}, bad={"params": {"limit": "0"}}
    ),
    ("GET", "/api/runs/{run_id}/sources/{source_id}/passages/{unit_id}/context"): Case(
        "GET", f"{PASSAGES}/u1/context", bad={"params": {"before": "21"}}
    ),
    ("GET", "/api/runs/{run_id}/changes"): Case("GET", "/api/runs/{run}/changes"),
    ("GET", "/api/runs/{run_id}/marks"): Case("GET", "/api/runs/{run}/marks"),
    ("PUT", "/api/runs/{run_id}/marks/{claim_id}"): Case(
        "PUT",
        "/api/runs/{run}/marks/{claim}",
        json={"mark": "checked", "comment": ""},
        bad={"json": {"mark": "approved"}},
        admin=409,  # final once the member accepted the run
    ),
}
# The member's requests run in this order: marks before the review that makes them final.
_LAST = [("POST", "/api/runs/{run_id}/review")]
# Routes that name no project, run, source or discovery.
UNSCOPED = {
    ("GET", "/api/health"),
    ("GET", "/api/system/info"),
    ("GET", "/api/system/doctor"),
    ("GET", "/api/packs"),
    ("GET", "/api/packs/{name}/resolved"),
    ("GET", "/api/packs/{name}/validate"),
}
# Routes over every project, tested on their own below: the list leaves out what the caller
# cannot read, and a new project takes only the creator's groups.
FILTERED = {("GET", "/api/projects"), ("POST", "/api/projects")}
# Served, and left out of the OpenAPI document: none names a project.
UNPUBLISHED = {
    ("GET", "/api/openapi.json"),
    ("HEAD", "/api/health"),
    ("GET", "/{path:path}"),  # the web app
    ("HEAD", "/{path:path}"),
}
SCOPING_NAMES = {"project_id", "run_id", "discovery_id", "source_id"}


def _operations(document: dict) -> set[tuple[str, str]]:
    return {(m.upper(), path) for path, ops in document["paths"].items() for m in ops}


def _served(api: Api) -> set[tuple[str, str]]:
    found = set()
    for context in iter_route_contexts(api.app.routes):
        methods = getattr(context.original_route, "methods", None) or set()
        found |= {(method, context.path or "") for method in methods}
    return found


def _names(document: dict, method: str, path: str) -> set[str]:
    """The names of an operation's path and query parameters and of its body's fields."""
    op = document["paths"][path][method.lower()]
    names = {p["name"] for p in op.get("parameters", [])}
    for content in op.get("requestBody", {}).get("content", {}).values():
        ref = content["schema"]["$ref"].rsplit("/", 1)[1]
        names |= set(document["components"]["schemas"][ref]["properties"])
    return names


@pytest.fixture
def web_dir(tmp_path):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<!doctype html><title>Corelata</title>", encoding="utf-8")
    return web


async def test_every_route_that_names_a_project_is_walked(make_api, web_dir):
    """A new route fails here until it is classified: walked below, or shown to name no
    project. A route left out of the OpenAPI document is no way around it."""
    async with make_api(auth=ON, api={"web_dir": str(web_dir)}) as api:
        document = api.app.openapi()
        served = _served(api)
    operations = _operations(document)
    assert operations == set(ROUTE_CASES) | UNSCOPED | FILTERED
    assert not set(ROUTE_CASES) & (UNSCOPED | FILTERED)
    assert served - operations == UNPUBLISHED
    for method, path in UNSCOPED | FILTERED:
        assert not _names(document, method, path) & SCOPING_NAMES, (method, path)
    for method, path in ROUTE_CASES:
        assert _names(document, method, path) & SCOPING_NAMES, (method, path)


# ---------------------------------------------------------------- the world the walk reads


@dataclass
class World:
    api: Api
    ids: dict[str, str]  # {project}, {run}, {queued}, {discovery}, {claim}, {sid} of `red`
    open_project: str  # a project with no groups
    open_source: str
    open_run: str  # a completed report run of the open project
    uploads: int = field(default=0)

    def fill(self, value: Any, ids: dict[str, str]) -> Any:
        if isinstance(value, str):
            return value.format(**ids)
        if isinstance(value, list):
            return [self.fill(v, ids) for v in value]
        if isinstance(value, dict):
            return {k: self.fill(v, ids) for k, v in value.items()}
        return value

    async def send(
        self, case: Case, headers: dict[str, str], ids: dict[str, str], *, bad: bool = False
    ) -> httpx.Response:
        given = {"url": case.url, "json": case.json, "params": case.params, "data": None}
        if bad:
            assert case.bad is not None
            given |= case.bad
        kwargs: dict[str, Any] = {"headers": headers, "params": self.fill(given["params"], ids)}
        if case.upload:
            self.uploads += 1  # a new file each time: an upload that lands is a 201
            body = f"Upload {self.uploads}: Varna port capacity matters to shippers.".encode()
            kwargs["files"] = {"file": (f"note{self.uploads}.txt", body, "text/plain")}
            kwargs["data"] = given["data"]
        elif given["json"] is not None:
            kwargs["json"] = self.fill(given["json"], ids)
        return await self.api.client.request(case.method, self.fill(given["url"], ids), **kwargs)


def unknown_ids(ids: dict[str, str]) -> dict[str, str]:
    """Fresh ids in place of each id of `red` (the claim id is a name within a report)."""
    return {k: v if k == "claim" else str(uuid.uuid4()) for k, v in ids.items()}


def blank(response: httpx.Response, ids: dict[str, str]) -> str:
    """The body with each id replaced by its name, to compare a hidden id's answer with an
    unknown one's."""
    body = response.text
    for name, value in ids.items():
        if name != "claim":  # the same in both, and short enough to occur inside an id
            body = body.replace(value, f"<{name}>")
    return body


async def _upload(api: Api, pid: str, name: str, data: str, media: str, headers) -> str:
    upload = await api.client.post(
        f"/api/projects/{pid}/sources",
        files={"file": (name, data.encode(), media)},
        headers=headers,
    )
    assert upload.status_code == 201, upload.text
    return upload.json()[0]["id"]


async def _post(api: Api, url: str, body: dict, headers, status: int = 202) -> dict:
    response = await api.client.post(url, json=body, headers=headers)
    assert response.status_code == status, response.text
    return response.json()


async def build_world(api: Api) -> World:
    red = await _post(api, "/api/projects", {"name": "red", "groups": ["red"]}, RED, 201)
    assert red["groups"] == ["red"]
    page = await _upload(api, red["id"], "port.html", PAGE, "text/html", RED)
    long = await _upload(api, red["id"], "rail.txt", LONG, "text/plain", RED)
    opened = await _post(api, "/api/projects", {"name": "open"}, USER, 201)
    assert "groups" not in opened
    open_source = await _upload(api, opened["id"], "port.html", PAGE, "text/html", USER)
    run = await _post(
        api,
        "/api/runs",
        {"project_id": red["id"], "source_ids": [page, long], "value_statement": STATEMENT},
        RED,
    )
    open_run = await _post(
        api,
        "/api/runs",
        {"project_id": opened["id"], "source_ids": [open_source], "value_statement": STATEMENT},
        USER,
    )
    assert await complete_queued(api) == 2
    report = await api.client.get(f"/api/runs/{run['run_id']}/exports/report.json", headers=RED)
    claim = json.loads(report.content)["claims"][0]["id"]
    discovery = await _post(
        api, "/api/discoveries", {"project_id": red["id"], "source_ids": [page]}, RED
    )
    queued = await _post(
        api,
        "/api/runs",
        {"project_id": red["id"], "source_ids": [page], "value_statement": STATEMENT},
        RED,
    )
    return World(
        api=api,
        ids={
            "project": red["id"],
            "run": run["run_id"],
            "queued": queued["run_id"],
            "discovery": discovery["discovery_id"],
            "claim": claim,
            "sid": page,
        },
        open_project=opened["id"],
        open_source=open_source,
        open_run=open_run["run_id"],
    )


@pytest.fixture
async def world(make_api) -> AsyncIterator[World]:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=coglossa_export()))
    async with make_api(
        auth=ON,
        api={"progress_poll_s": 0.02},
        integrations=COGLOSSA,
        coglossa_transport=transport,
    ) as api:
        yield await build_world(api)


async def _red_state(world: World) -> dict[str, Any]:
    """What a refused request must not change: both runs' state and review, the marks, the
    sources and what is stated about them, the discoveries."""
    ids, client = world.ids, world.api.client
    run = (await client.get(f"/api/runs/{ids['run']}", headers=RED)).json()
    queued = (await client.get(f"/api/runs/{ids['queued']}", headers=RED)).json()
    marks = (await client.get(f"/api/runs/{ids['run']}/marks", headers=RED)).json()
    sources = (await client.get(f"/api/projects/{ids['project']}/sources", headers=RED)).json()
    runs_ = await client.get("/api/runs", params={"project_id": ids["project"]}, headers=RED)
    async with world.api.db.session() as s:
        discoveries = (await s.execute(text("SELECT count(*) FROM discovery"))).scalar_one()
    return {
        "run": (run["state"], run["review"], run["cancel_requested"]),
        "queued": (queued["state"], queued["cancel_requested"]),
        "marks": marks,
        "sources": sources,
        "runs": [r["run_id"] for r in runs_.json()["runs"]],
        "discoveries": discoveries,
    }


async def test_a_caller_outside_the_groups_gets_an_unknown_ids_answer_from_every_route(world):
    """AC3, AC6: for every route, each caller who cannot read `red` gets exactly the answer an
    unknown id gets, with an otherwise valid request and with an invalid one, and changes
    nothing; a member and an admin get the route's own answer, never a 404."""
    before = await _red_state(world)
    for who, headers in HIDDEN_CALLERS.items():
        for key, case in ROUTE_CASES.items():
            for bad in (False, True) if case.bad else (False,):
                unknown = unknown_ids(world.ids)
                hidden = await world.send(case, headers, world.ids, bad=bad)
                other = await world.send(case, headers, unknown, bad=bad)
                where = (who, key, "invalid" if bad else "valid")
                assert hidden.status_code == other.status_code, (where, hidden.text, other.text)
                assert blank(hidden, world.ids) == blank(other, unknown), where
                if not bad:
                    assert hidden.status_code == 404, (where, hidden.text)
    assert await _red_state(world) == before  # nothing a refused request asked for happened
    order = [k for k in ROUTE_CASES if k not in _LAST] + _LAST
    for headers, role in ((RED, "member"), (OPS, "admin")):
        for key in order:
            case = ROUTE_CASES[key]
            expected = case.member if role == "member" else (case.admin or case.member)
            response = await world.send(case, headers, world.ids)
            assert response.status_code == expected, (role, key, response.text)
            if case.bad and role == "member":
                invalid = await world.send(case, headers, world.ids, bad=True)
                assert invalid.status_code in (400, 422), (key, invalid.text)


async def test_the_lists_leave_out_what_the_caller_cannot_read(world):
    client, red = world.api.client, world.ids["project"]

    async def names(headers) -> list[str]:
        response = await client.get("/api/projects", headers=headers)
        assert response.status_code == 200
        return [p["name"] for p in response.json()]

    assert await names(RED) == ["red", "open"]
    assert await names(OPS) == ["red", "open"]
    for headers in HIDDEN_CALLERS.values():
        assert await names(headers) == ["open"]
    # header details (R-CRL214-3): the name lower case, several lines, spaces, case of a group
    assert await names({**USER, GROUPS_HEADER.lower(): "red"}) == ["red", "open"]
    lines = [*USER.items(), (GROUPS_HEADER, "blue"), (GROUPS_HEADER, " red ,,")]
    assert await names(lines) == ["red", "open"]
    assert await names(as_("Red")) == ["open"]
    # a line that is not UTF-8 is ignored whole: no error, and nothing read from it
    assert await names({**USER, GROUPS_HEADER: b"red,\xff"}) == ["open"]
    garbled = [*USER.items(), (GROUPS_HEADER, b"\xffblue"), (GROUPS_HEADER, "red")]
    assert await names(garbled) == ["red", "open"]
    assert await names({**USER, GROUPS_HEADER: "équipe, red".encode()}) == ["red", "open"]
    # the project as stored, for a reader
    shown = (await client.get(f"/api/projects/{red}", headers=RED)).json()
    assert shown["groups"] == ["red"]


async def test_body_ids_of_a_hidden_project_answer_as_unknown_ones_in_a_readable_project(world):
    """In a project the caller reads, naming `red`'s source, report source, parent run or
    edited-report run answers as an unknown id does (plan check note 1, 7d); an admin, who reads
    both, gets today's 422 for another project's run."""
    client, ids = world.api.client, world.ids
    project, source = world.open_project, world.open_source
    report = {"project_id": project, "value_statement": STATEMENT}
    check = {"project_id": project, "kind": "check"}
    cases: list[tuple[str, str, dict[str, Any]]] = [
        ("POST", "/api/runs", {**report, "source_ids": ["{sid}"]}),
        ("POST", "/api/runs", {**check, "source_ids": [source], "report_source_id": "{sid}"}),
        ("POST", "/api/runs", {**report, "source_ids": [source], "parent_run_id": "{run}"}),
        (
            "POST",
            "/api/runs",
            {**check, "report_source_id": source, "derived_from_run_id": "{run}"},
        ),
        (
            "POST",
            "/api/runs",
            {**report, "source_ids": [source], "change_check_id": "{discovery}"},
        ),
        ("POST", "/api/discoveries", {"project_id": project, "source_ids": ["{sid}"]}),
        ("PATCH", f"/api/projects/{project}/sources/{{sid}}", {"origin": "Varna Daily"}),
    ]
    for headers in HIDDEN_CALLERS.values():
        for method, url, body in cases:
            unknown = unknown_ids(ids)
            hidden = await client.request(
                method, world.fill(url, ids), json=world.fill(body, ids), headers=headers
            )
            other = await client.request(
                method, world.fill(url, unknown), json=world.fill(body, unknown), headers=headers
            )
            assert hidden.status_code == other.status_code == 404, (url, body, hidden.text)
            assert blank(hidden, ids) == blank(other, unknown), (url, body)
    parent = {**report, "source_ids": [source], "parent_run_id": ids["run"]}
    refused = await client.post("/api/runs", json=parent, headers=OPS)
    assert refused.status_code == 422 and "belongs to another project" in refused.text
    update = {**report, "source_ids": [source], "change_check_id": ids["discovery"]}
    refused = await client.post("/api/runs", json=update, headers=OPS)
    assert refused.status_code == 422 and "belongs to another project" in refused.text
    edited = {**check, "report_source_id": source, "derived_from_run_id": ids["run"]}
    refused = await client.post("/api/runs", json=edited, headers=OPS)
    assert refused.status_code == 422 and "belongs to another project" in refused.text

    # AC5: project memory reads the run's own project only, whatever else is accepted
    for run_id, headers in ((ids["run"], RED), (world.open_run, USER)):
        accepted = await client.post(
            f"/api/runs/{run_id}/review", json={"action": "accept"}, headers=headers
        )
        assert accepted.status_code == 200, accepted.text
    async with world.api.db.session() as s:
        memory = await runs.accepted_reports(s, uuid.UUID(project), limit=10)
    assert [m.run_id for m in memory] == [world.open_run]


# ---------------------------------------------------------------- creating a project


async def test_a_new_project_takes_only_the_creators_groups(make_api):
    """AC2, AC4: a member restricts a project to groups they are in; an admin to any."""
    async with make_api(auth=ON) as api:
        client = api.client

        async def create(name: str, headers, groups) -> httpx.Response:
            return await client.post(
                "/api/projects", json={"name": name, "groups": groups}, headers=headers
            )

        made = await create("a", as_("red", "blue"), [" red", "blue", "red"])
        assert made.status_code == 201 and made.json()["groups"] == ["blue", "red"]
        refused = await create("b", RED, ["red", "blue"])
        assert refused.status_code == 422
        assert refused.json() == {"detail": "groups: you are not in blue"}
        assert (await create("c", OPS, ["blue", "green"])).json()["groups"] == ["blue", "green"]
        refused = await create("d", RED, ["red,blue"])
        assert refused.status_code == 422 and "contains the delimiter" in refused.text
        opened = await create("e", BLUE, [])
        assert opened.status_code == 201 and "groups" not in opened.json()
        # the creator reads what they made; another group does not
        url = f"/api/projects/{made.json()['id']}"
        assert (await client.get(url, headers=RED)).status_code == 200
        assert (await client.get(url, headers=as_("green"))).status_code == 404


async def test_info_names_the_callers_own_groups_for_the_picker(make_api):
    """CRL-253: with groups on, system/info says so and names the caller's groups (only those a
    project could be restricted to, sorted) and whether they may name any group; never the admin
    groups' names or the delimiter. Off, the field is left out."""
    async with make_api(auth=ON) as api:

        async def info(headers) -> dict:
            response = await api.client.get("/api/system/info", headers=headers)
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            return response.json()

        long = "x" * 101  # longer than a project's group may be: not offered
        shown = await info(as_("red", "blue", long, "red"))
        assert shown["project_groups"] == {"groups": ["blue", "red"], "admin": False}
        assert (await info(OPS))["project_groups"] == {"groups": ["ops"], "admin": True}
        for headers in (HIDDEN_CALLERS["no header"], HIDDEN_CALLERS["empty header"]):
            assert (await info(headers))["project_groups"] == {"groups": [], "admin": False}
    async with make_api(auth={"mode": "trusted_header"}) as api:
        response = await api.client.get("/api/system/info", headers=RED)
        assert "project_groups" not in response.json()


async def test_info_offers_at_most_200_groups(make_api):
    """CRL-253 plan check note 4: the header has no count limit, so the list is capped after the
    names a project cannot take are left out; the first 200 in sorted order are offered."""
    names = [f"g{i:03d}" for i in range(250)]
    async with make_api(auth=ON) as api:
        # sorts first: capping before leaving it out would offer 199
        headers = as_(*reversed(names), "a" * 101)
        shown = (await api.client.get("/api/system/info", headers=headers)).json()
    assert shown["project_groups"]["groups"] == names[:200]


async def test_a_stored_value_that_is_not_a_list_of_names_is_read_by_admins_alone(make_api):
    """Plan check note 4: fail closed on stored data."""
    async with make_api(auth=ON) as api:
        made = await api.client.post("/api/projects", json={"name": "p"}, headers=USER)
        pid = made.json()["id"]
        for stored in ('"red"', '[""]', '["red", 7]', '{"red": true}', "7"):
            async with api.db.session() as s, s.begin():
                await s.execute(
                    text(f"UPDATE project SET groups = '{stored}'::jsonb WHERE id = :id"),
                    {"id": pid},
                )
            for headers in (RED, as_("r", "e", "d"), {**USER, GROUPS_HEADER: ""}, USER):
                response = await api.client.get(f"/api/projects/{pid}", headers=headers)
                assert response.status_code == 404, (stored, headers)
            assert (await api.client.get(f"/api/projects/{pid}", headers=OPS)).status_code == 200


# ---------------------------------------------------------------- off: as before


async def test_off_nothing_reads_the_groups_header_or_the_database(make_api, monkeypatch):
    """AC1, plan check note 2: without groups_header no route looks an id up for access, a
    request with a groups header gets the bytes one without gets, and a project with groups
    set by the operator is still read by everyone."""

    async def looked_up(*args, **kwargs):
        raise AssertionError("an access lookup with project groups off")

    monkeypatch.setattr(access.service, "access_of", looked_up)
    async with make_api(auth={"mode": "trusted_header"}) as api:
        client = api.client
        made = await client.post("/api/projects", json={"name": "p"}, headers=USER)
        assert made.status_code == 201 and "groups" not in made.json()
        assert (
            await client.post("/api/projects", json={"name": "q", "groups": None}, headers=USER)
        ).status_code == 201
        refused = await client.post(
            "/api/projects", json={"name": "r", "groups": ["red"]}, headers=USER
        )
        assert refused.status_code == 422 and "auth.groups_header is not set" in refused.text
        pid = made.json()["id"]
        changed = await service.set_project_groups(api.db, "p", ["red"], ",")
        assert (str(changed.project_id), changed.before, changed.after) == (pid, [], ["red"])
        for url in (
            "/api/projects",
            f"/api/projects/{pid}",
            f"/api/projects/{pid}/sources",
            "/api/system/info",  # CRL-253: no project_groups while off
        ):
            plain = await client.get(url, headers=USER)
            with_groups = await client.get(url, headers=as_("blue"))
            assert plain.status_code == 200 and plain.content == with_groups.content
        shown = (await client.get(f"/api/projects/{pid}", headers=USER)).json()
        assert shown["groups"] == ["red"]  # stored, shown, not enforced
        run = await client.get(f"/api/runs/{uuid.uuid4()}", headers=as_("blue"))
        assert run.status_code == 404


async def test_off_unknown_ids_answer_as_they_did_before_crl_214(api):
    """Plan check note 2: with project groups off, an unknown id with an invalid body, and a
    POST naming an unknown project, keep the answers they had before CRL-214 (checked against
    main before the change)."""
    client = api.client
    pid, sid, rid = (str(uuid.uuid4()) for _ in range(3))

    def body(response: httpx.Response) -> Any:
        detail = response.json()["detail"]
        if isinstance(detail, str):
            return detail.replace(pid, "<pid>").replace(sid, "<sid>").replace(rid, "<rid>")
        return [(e["type"], e["loc"]) for e in detail]

    answers = [
        await client.patch(f"/api/projects/{pid}/sources/{sid}", json={"origin": "x" * 100_000}),
        await client.patch(f"/api/projects/{pid}/sources/{sid}", json={"origin": "Varna"}),
        await client.post(
            "/api/runs",
            json={"project_id": pid, "source_ids": [sid], "value_statement": STATEMENT},
        ),
        await client.post("/api/runs", json={"project_id": pid, "kind": "check"}),
        await client.post("/api/discoveries", json={"project_id": pid, "source_ids": [sid]}),
        await client.post("/api/discoveries", json={"project_id": pid, "source_ids": []}),
        await client.get("/api/runs", params={"project_id": pid, "before": "not a cursor"}),
        await client.get(f"/api/runs/{rid}/report", params={"format": "exe"}),
        await client.put(f"/api/runs/{rid}/marks/c1", json={"mark": "approved"}),
        await client.post(f"/api/runs/{rid}/review", json={"action": "approve"}),
        await client.get(f"/api/runs/{rid}/sources/src1/passages", params={"limit": "0"}),
        await client.get(f"/api/runs/{rid}/exports/x.exe"),
        await client.post(f"/api/projects/{pid}/sources/from-coglossa", json={"run_id": "x"}),
        await client.post(
            f"/api/projects/{pid}/sources",
            files={"file": ("a.txt", b"Varna", "text/plain")},
            data={"access": "a term no lexicon has"},
        ),
        await client.get(f"/api/discoveries/{rid}"),
    ]
    assert [(r.status_code, body(r)) for r in answers] == [
        (422, [("string_too_long", ["body", "origin"])]),
        (404, "source <sid> not found"),
        (404, "source <sid> not in project <pid>"),
        (422, "a check needs report_source_id, the report to check"),
        (404, "source <sid> not in project <pid>"),
        (422, [("too_short", ["body", "source_ids"])]),
        (422, "invalid cursor 'before': pass the next_before of the previous page"),
        (422, [("literal_error", ["query", "format"])]),
        (422, [("enum", ["body", "mark"])]),
        (422, [("enum", ["body", "action"])]),
        (422, [("greater_than_equal", ["query", "limit"])]),
        (422, [("literal_error", ["path", "name"])]),
        (409, "integrations.coglossa is not configured"),
        (404, "project <pid> not found"),
        (404, "discovery <rid> not found"),
    ]
    made = await client.post("/api/projects", json={"name": "p"})
    upload = await client.post(
        f"/api/projects/{made.json()['id']}/sources",
        files={"file": ("a.txt", b"Varna port capacity", "text/plain")},
    )
    parent = await client.post(
        "/api/runs",
        json={
            "project_id": made.json()["id"],
            "source_ids": [upload.json()[0]["id"]],
            "value_statement": STATEMENT,
            "parent_run_id": rid,
        },
    )
    assert (parent.status_code, body(parent)) == (404, "run <rid> not found")
