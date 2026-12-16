"""What a client needs to know about this deployment, and the deep health check."""

from typing import Literal

from corelata.doctor import run_doctor
from corelata.groups import group_name_error
from corelata.schema import DoctorReport
from corelata.version import build_version
from fastapi import APIRouter
from pydantic import BaseModel, Field

from corelata_api.access import Caller, Who
from corelata_api.auth import User
from corelata_api.context import Ctx

router = APIRouter(tags=["system"])


# The groups header has no count limit (`parse_groups_header`): the list the picker offers is
# capped, after the names a project cannot take are left out (CRL-253). A name past the cap is
# still accepted by `POST /api/projects`.
MAX_CALLER_GROUPS = 200


class CallerGroups(BaseModel):
    """What the new-project screen needs to offer a project's groups (CRL-253)."""

    groups: list[str] = Field(
        description=(
            "The caller's own groups, as the sign-in proxy names them in `auth.groups_header`, "
            f"that a project can be restricted to: sorted, at most {MAX_CALLER_GROUPS}."
        ),
    )
    admin: bool = Field(
        description=(
            "The caller is in one of `auth.admin_groups`, so may restrict a project to any group."
        ),
    )

    @classmethod
    def of(cls, who: Caller, delimiter: str) -> "CallerGroups | None":
        if who.groups is None:
            return None
        offered = sorted(g for g in who.groups if group_name_error(g, delimiter) is None)
        return cls(groups=offered[:MAX_CALLER_GROUPS], admin=who.admin)


class SystemInfo(BaseModel):
    version: str
    auth_mode: Literal["none", "trusted_header"]
    user: str | None  # who the proxy says is calling; None with auth.mode none
    coglossa: bool  # integrations.coglossa is configured: "Fetch from Coglossa" is available
    max_upload_mb: int
    default_pack: str
    default_profile: str | None
    max_iterations: int = Field(
        description=(
            "The audit loop's revision rounds (`pipeline.max_iterations`); the web app starts "
            "a run with this unless the analyst changes it."
        ),
    )
    logout_url: str | None = Field(
        None,
        description=(
            "The proxy's sign-out page (`auth.logout_url`); the web app shows Sign out only "
            "when it is set."
        ),
    )
    project_groups: CallerGroups | None = Field(
        None,
        description=(
            "Project groups are on (`auth.groups_header` is set, CRL-214): the caller's groups "
            "and whether they are an admin, for the new-project screen's group picker "
            "(CRL-253). Left out while project groups are off."
        ),
        exclude_if=lambda v: v is None,
    )


@router.get("/system/info")
async def get_info(ctx: Ctx, user: User, who: Who) -> SystemInfo:
    cfg = ctx.cfg
    return SystemInfo(
        version=build_version(),
        auth_mode=cfg.auth.mode,
        user=user,
        coglossa=cfg.integrations.coglossa is not None,
        max_upload_mb=cfg.api.max_upload_mb,
        default_pack=cfg.standards.default_pack,
        default_profile=cfg.standards.default_profile,
        max_iterations=cfg.pipeline.max_iterations,
        logout_url=cfg.auth.logout_url,
        project_groups=CallerGroups.of(who, cfg.auth.groups_delimiter),
    )


@router.get("/system/doctor")
async def get_doctor(ctx: Ctx, probe: bool = False) -> DoctorReport:
    """The checks `corelata doctor` runs, from the API's own config file. The one route that
    talks to the model servers (spec §10.1): it lists their models on every call, and sends a
    test completion per model only with `probe=true`. Probing runs are shared by concurrent
    callers and reused for 30 s (CRL-112), so repeated calls do not spend tokens."""
    if not probe:
        return await run_doctor(ctx.config_path, probe=False)
    return await ctx.doctor.get(lambda: run_doctor(ctx.config_path, probe=True))
