"""Project groups (CRL-214): who may read which project. With `auth.groups_header` set, a project
that names groups is read only by a caller the sign-in proxy puts in one of them, or in one of
`auth.admin_groups`; a project with none is open to every signed-in user. Unset, nothing here reads
a header or the database, and every route answers exactly as before.

Every route that names a project, run or discovery takes its id through `ReadableProject`,
`ReadableRun` or `ReadableDiscovery`, which run before the route's own code; a body id goes through
`require_project`, `require_run` or `require_discovery` first thing in the route. A project the
caller cannot read answers 404 with the text an unknown id gets, raised from the same line, so an
answer never says that a hidden project, run or discovery exists.
`api/tests/test_project_access.py` walks every route."""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any

from corelata import service
from corelata.groups import parse_groups_header, stored_groups
from corelata.store.runs import NotFoundError, ProjectAccess
from fastapi import Depends, Request

from corelata_api.auth import header_text
from corelata_api.context import ApiContext, Ctx, get_context


@dataclass(frozen=True)
class Caller:
    """`groups` None: project groups are off, and the caller reads every project."""

    groups: frozenset[str] | None
    admin: bool = False

    @property
    def enforced(self) -> bool:
        return self.groups is not None


OFF = Caller(groups=None)


def caller(request: Request) -> Caller:
    """The caller's groups from `auth.groups_header`: every line of it, each decoded as UTF-8
    (a line that is not is ignored), split on `auth.groups_delimiter`. A missing header is no
    groups (open projects only), not a 401: a proxy sends none for a user in no group."""
    auth = get_context(request).cfg.auth
    if auth.groups_header is None:
        return OFF
    lines = [
        text
        for raw in request.headers.getlist(auth.groups_header)
        if (text := header_text(raw)) is not None
    ]
    groups = parse_groups_header(lines, auth.groups_delimiter)
    return Caller(groups=groups, admin=not groups.isdisjoint(auth.admin_groups))


Who = Annotated[Caller, Depends(caller)]


def can_read(who: Caller, project_groups: Any) -> bool:
    """Off, an admin, or a project open to everyone: True. Otherwise the caller must be in one of
    the project's groups. A stored value that is not a list of group names is read by admins
    alone (fails closed)."""
    if who.groups is None or who.admin:
        return True
    restricted = stored_groups(project_groups)
    if restricted is None:
        return False
    return not restricted or not restricted.isdisjoint(who.groups)


Lookup = Callable[[], Awaitable[ProjectAccess | None]]


async def _require(who: Caller, lookup: Lookup, unknown: str) -> None:
    """Off: nothing at all, not even a database read. On: an unknown id and an unreadable one
    raise from the one line below, with the same text."""
    if not who.enforced:
        return
    found = await lookup()
    if found is None or not can_read(who, found.groups):
        raise NotFoundError(unknown)


async def require_project(ctx: ApiContext, who: Caller, project_id: uuid.UUID) -> None:
    await _require(
        who,
        lambda: service.access_of(ctx.db, project_id=project_id),
        f"project {project_id} not found",
    )


async def require_run(ctx: ApiContext, who: Caller, run_id: uuid.UUID) -> None:
    await _require(who, lambda: service.access_of(ctx.db, run_id=run_id), f"run {run_id} not found")


async def require_discovery(ctx: ApiContext, who: Caller, discovery_id: uuid.UUID) -> None:
    await _require(
        who,
        lambda: service.access_of(ctx.db, discovery_id=discovery_id),
        f"discovery {discovery_id} not found",
    )


async def readable_project(project_id: uuid.UUID, ctx: Ctx, who: Who) -> uuid.UUID:
    await require_project(ctx, who, project_id)
    return project_id


async def readable_run(run_id: uuid.UUID, ctx: Ctx, who: Who) -> uuid.UUID:
    await require_run(ctx, who, run_id)
    return run_id


async def readable_discovery(discovery_id: uuid.UUID, ctx: Ctx, who: Who) -> uuid.UUID:
    await require_discovery(ctx, who, discovery_id)
    return discovery_id


# A path (or, on GET /runs, query) id the caller may read; anything else is a 404.
ReadableProject = Annotated[uuid.UUID, Depends(readable_project)]
ReadableRun = Annotated[uuid.UUID, Depends(readable_run)]
ReadableDiscovery = Annotated[uuid.UUID, Depends(readable_discovery)]
