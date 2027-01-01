"""The access audit for the API (CRL-216): one event on the `corelata.audit` logger
(`corelata.audit_log`) for every request to an /api route a person makes, and for every request
refused for want of a signed-in user. A pure ASGI middleware, so streamed responses pass through
unbuffered; the event is logged when the response starts (a progress stream is recorded when it
opens, not when it closes), and never fails or holds up the request beyond one cached lookup of
a run's project (an id with no run is remembered for `MISSING_TTL_S`, so repeating it costs no
query: CRL-255).

What a line carries is in `corelata.audit_log`: the user (the trusted header's, `anonymous`
with `auth.mode: none`, null when refused), the action named below, the outcome from the HTTP
status, and the project, run and source ids from the path, from what the route noted
(`AuditNote`), or, for a run or a discovery, from the database. No body, query text or header
but the user name is ever read into it."""

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from typing import Annotated, Any

from corelata import service
from corelata.audit_log import ANONYMOUS, Outcome, emit, outcome_of, token, uuid_or_none
from corelata.config import AuthConfig
from fastapi import APIRouter, Depends, Request
from fastapi.routing import APIRoute
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from corelata_api.auth import header_user

log = logging.getLogger("corelata.api")

# (method, route path) -> action. A route missing here records nothing, and
# api/tests/test_audit.py fails for it.
ACTIONS: dict[tuple[str, str], str] = {
    ("GET", "/api/system/info"): "system.info",
    ("GET", "/api/system/doctor"): "system.doctor",
    ("GET", "/api/projects"): "project.list",
    ("POST", "/api/projects"): "project.create",
    ("GET", "/api/projects/{project_id}"): "project.view",
    ("GET", "/api/projects/{project_id}/sources"): "source.list",
    ("POST", "/api/projects/{project_id}/sources"): "source.upload",
    ("POST", "/api/projects/{project_id}/sources/from-coglossa"): "source.import",
    ("PATCH", "/api/projects/{project_id}/sources/{source_id}"): "source.edit",
    ("POST", "/api/discoveries"): "discovery.start",
    ("GET", "/api/discoveries/{discovery_id}"): "discovery.view",
    ("GET", "/api/runs"): "run.list",
    ("POST", "/api/runs"): "run.start",
    ("GET", "/api/runs/{run_id}"): "run.view",
    ("GET", "/api/runs/{run_id}/events"): "run.watch",
    ("POST", "/api/runs/{run_id}/cancel"): "run.cancel",
    ("POST", "/api/runs/{run_id}/review"): "run.review",
    # report.view, or report.download when the file is an attachment (the route notes which)
    ("GET", "/api/runs/{run_id}/report"): "report.view",
    ("GET", "/api/runs/{run_id}/exports/{name}"): "export.download",
    ("GET", "/api/runs/{run_id}/trace"): "trace.view",
    ("GET", "/api/runs/{run_id}/findings"): "findings.view",
    ("GET", "/api/runs/{run_id}/claims/{claim_id}"): "claim.view",
    ("GET", "/api/runs/{run_id}/sources/{source_id}/passages"): "source.passages",
    (
        "GET",
        "/api/runs/{run_id}/sources/{source_id}/passages/{unit_id}/context",
    ): "source.context",
    ("GET", "/api/runs/{run_id}/changes"): "changes.view",
    ("GET", "/api/runs/{run_id}/marks"): "marks.view",
    ("PUT", "/api/runs/{run_id}/marks/{claim_id}"): "claim.mark",
    ("GET", "/api/packs"): "pack.list",
    ("GET", "/api/packs/{name}/resolved"): "pack.view",
    ("GET", "/api/packs/{name}/validate"): "pack.validate",
}
REFUSED = "auth.refused"  # a 401: no signed-in user (or no proxy secret); `attempted` names what

NOTE_KEY = "corelata.audit"
LOOKUP_TIMEOUT_S = 2.0  # a slow database never holds a response back for longer
MISSING_TTL_S = 30.0  # an id found to name no run or discovery is not looked up again for this long
_IDS = ("project", "run", "source", "discovery")


def audit_note(request: Request) -> dict[str, Any]:
    """What the route knows for its audit event and the path does not say: the project and run
    a POST created, a review's decision, a report's format. Ids, names and numbers only."""
    return request.scope.setdefault(NOTE_KEY, {})


AuditNote = Annotated[dict[str, Any], Depends(audit_note)]

ROUTE_KEY = "_route"  # the matched route's endpoint and path parameters, in the note
Routes = dict[tuple[Callable[..., Any], str], tuple[str, str]]


def route_actions(prefix: str, routers: Iterable[APIRouter]) -> Routes:
    """(endpoint, method) -> (route path, action) for each route of `routers`, mounted under
    `prefix`, that ACTIONS names. A router's own routes carry their paths without the prefix
    they are mounted under, so the event finds its route by its endpoint."""
    found: Routes = {}
    for router in routers:
        for route in router.routes:
            assert isinstance(route, APIRoute)  # a router of ROUTERS holds API routes only
            path = prefix + route.path
            for method in route.methods:
                if (action := ACTIONS.get((method, path))) is not None:
                    found[(route.endpoint, method)] = (path, action)
    return found


def audit_route(request: Request) -> None:
    """The first dependency of every /api route behind auth: notes the matched route and its
    path parameters for the event, before the user check can refuse the request."""
    route = request.scope.get("route")
    audit_note(request)[ROUTE_KEY] = (
        getattr(route, "endpoint", None),
        dict(request.path_params),
    )


class ProjectCache:
    """Each run's and discovery's project, looked up once: neither ever moves. An id that names
    none is remembered for `missing_ttl_s`, so a client repeating it costs no query each time.
    Both are bounded, the oldest going first; the event loop is the only thread that uses them."""

    def __init__(
        self, size: int = 4096, missing_size: int = 4096, missing_ttl_s: float = MISSING_TTL_S
    ) -> None:
        self.size = size
        self.missing_size = missing_size
        self.missing_ttl_s = missing_ttl_s
        self._known: OrderedDict[tuple[str, str], str] = OrderedDict()
        # (kind, id) -> when to look it up again (time.monotonic); one TTL, so oldest first
        self._missing: OrderedDict[tuple[str, str], float] = OrderedDict()

    async def project(self, scope: Scope, kind: str, key: str) -> str | None:
        found = self._known.get((kind, key))
        if found is not None:
            self._known.move_to_end((kind, key))
            return found
        until = self._missing.get((kind, key))
        if until is not None:
            if time.monotonic() < until:
                return None
            del self._missing[(kind, key)]
        ctx = getattr(scope["app"].state, "ctx", None)
        if ctx is None:
            return None
        ids = {"run_id" if kind == "run" else "discovery_id": uuid_or_none(key)}
        try:
            project = await asyncio.wait_for(
                service.project_of(ctx.db, **ids),  # type: ignore[arg-type]
                LOOKUP_TIMEOUT_S,
            )
        except Exception as e:  # noqa: BLE001 - the event goes out without its project
            log.warning("audit: the project of %s %s was not looked up: %s", kind, key, e)
            return None
        if project is None:
            self._missing[(kind, key)] = time.monotonic() + self.missing_ttl_s
            while len(self._missing) > self.missing_size:
                self._missing.popitem(last=False)
            return None
        self._known[(kind, key)] = str(project)
        while len(self._known) > self.size:
            self._known.popitem(last=False)
        return str(project)


class AuditMiddleware:
    def __init__(self, app: ASGIApp, auth: AuthConfig, routes: Routes) -> None:
        self.app = app
        self.auth = auth
        self.routes = routes  # route_actions
        self.projects = ProjectCache()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path == "/api" or path.startswith("/api/")):
            await self.app(scope, receive, send)
            return
        scope[NOTE_KEY] = {}
        recorded = False

        async def send_and_record(message: Message) -> None:
            nonlocal recorded
            if message["type"] == "http.response.start" and not recorded:
                recorded = True
                await self._record(scope, message["status"], lookup=True)
            await send(message)

        try:
            await self.app(scope, receive, send_and_record)
        except asyncio.CancelledError:
            if not recorded:  # the client went away: no answer, and no server error
                recorded = True
                await self._record(scope, None, lookup=False)
            raise
        except BaseException:
            if not recorded:  # ServerErrorMiddleware, outside, answers 500
                recorded = True
                await self._record(scope, 500, lookup=False)
            raise

    def _user(self, scope: Scope) -> str | None:
        if self.auth.mode == "none":
            return ANONYMOUS
        return header_user(Headers(scope=scope).get(self.auth.header)) or None

    async def _record(self, scope: Scope, status: int | None, *, lookup: bool) -> None:
        """Log the request's event; never raises."""
        try:
            await self._emit(scope, status, lookup=lookup)
        except Exception:  # noqa: BLE001 - the audit never fails a request
            log.warning("audit event not recorded", exc_info=True)

    async def _emit(self, scope: Scope, status: int | None, *, lookup: bool) -> None:
        """`status` None: the client went away before an answer started."""
        note: dict[str, Any] = dict(scope.get(NOTE_KEY) or {})
        # A request answered before the dependencies run (an upload's 413, a body that does not
        # parse) has no note of its route: the router's own record of it stands in.
        routed = scope.get("route")
        endpoint, params = note.pop(
            ROUTE_KEY,
            (
                getattr(routed, "endpoint", None) or scope.get("endpoint"),
                scope.get("path_params") or {},
            ),
        )
        route_path, action = self.routes.get((endpoint, scope["method"]), (None, None))
        if action is not None:
            action = note.pop("action", action)
        refused = status == 401
        if action is None and not refused:
            return  # not a route a person uses (openapi.json, an unknown path)
        ids = {
            "project": uuid_or_none(params.get("project_id")),
            "run": uuid_or_none(params.get("run_id")),
            "source": token(params.get("source_id")),
            "discovery": uuid_or_none(params.get("discovery_id")),
        }
        for name in _IDS:
            ids[name] = ids[name] or note.pop(name, None)
            note.pop(name, None)
        fields: dict[str, Any] = {"status": status, "claim": token(params.get("claim_id"))}
        if "name" in params:
            on_packs = route_path is not None and route_path.startswith("/api/packs")
            fields["pack" if on_packs else "format"] = token(params["name"])
        fields |= note
        outcome = Outcome.CANCELLED if status is None else outcome_of(status)
        if refused:
            fields["attempted"] = action
        elif lookup and ids["project"] is None and outcome is not Outcome.ERROR:
            if ids["run"] is not None:
                ids["project"] = await self.projects.project(scope, "run", ids["run"])
            elif ids["discovery"] is not None:
                ids["project"] = await self.projects.project(scope, "discovery", ids["discovery"])
        emit(
            REFUSED if refused else str(action),
            user=None if refused else self._user(scope),
            outcome=outcome,
            **ids,
            **fields,
        )
