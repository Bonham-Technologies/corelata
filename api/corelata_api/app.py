"""The FastAPI application (spec §10.1): one ApiContext per process, every /api route behind
current_user except health, openapi.json served behind auth. Copied from Coglossa."""

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

import corelata
import httpx
from corelata import service
from corelata.audit_log import start_audit_log
from corelata.config import CorelataConfig
from corelata.ingest.pool import ParsePool
from corelata.integrations.coglossa import MAX_EXPORT_BYTES, CoglossaClient
from corelata.prompts.library import PromptLibrary
from corelata.service import JobQueue
from corelata.storage import build_storage
from corelata.store.db import Database, database_url
from corelata.tls import ssl_context
from corelata.version import build_version
from corelata.worker.app import ProcrastinateQueue, open_app
from corelata.worker.kick import KickingQueue, build_kicker
from fastapi import APIRouter, Depends, FastAPI, Request, Response

from corelata_api.audit import AuditMiddleware, audit_route, route_actions
from corelata_api.auth import current_user
from corelata_api.context import ApiContext
from corelata_api.doctor_cache import DoctorCache
from corelata_api.errors import ErrorBody, install_error_handlers
from corelata_api.headers import SecurityHeadersMiddleware
from corelata_api.pack_index import PackIndex
from corelata_api.progress_feed import ProgressFeed
from corelata_api.proxy import ProxySecretMiddleware
from corelata_api.render_cache import RenderCache
from corelata_api.routes import ROUTERS
from corelata_api.run_listener import Connect, RunListener, listen_connection
from corelata_api.web import mount_web

log = logging.getLogger("corelata.api")

QueueOpener = Callable[[str], AbstractAsyncContextManager[JobQueue]]
ListenerConnect = Callable[[str], Connect]


@contextlib.asynccontextmanager
async def procrastinate_queue(url: str) -> AsyncIterator[JobQueue]:
    """The job queue. open_app swaps the connector of procrastinate's shared app, so a process
    opens it once, here for the app's lifetime; any other opening (a worker in the same
    process, in tests) nests inside this one and is closed first."""
    async with open_app(url) as opened:
        yield ProcrastinateQueue(opened)


async def stop_listener(listener: asyncio.Task[None]) -> None:
    """Cancel the LISTEN task and wait for it to end (CRL-37). Its own cancellation is the
    expected end; a cancellation of the task stopping it (the lifespan, cancelled while it
    waits) is not ours to swallow and propagates. A listener that had died of an error is
    logged, so the rest of the shutdown still runs."""
    listener.cancel()
    try:
        await listener
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
    except Exception:
        log.exception("progress listener had stopped with an error")


health = APIRouter(prefix="/api", tags=["system"])
documents = APIRouter()


@documents.get("/openapi.json", include_in_schema=False)
async def get_openapi(request: Request) -> dict[str, Any]:
    return request.app.openapi()


@health.get("/health")
async def get_health() -> dict[str, str]:
    """Liveness: answers without the database and without a signed-in user."""
    # The bundle's version when the image carries one (spec §12); the docstring is the OpenAPI text.
    return {"status": "ok", "version": build_version()}


@health.head("/health", include_in_schema=False)
async def head_health() -> Response:
    """HEAD for uptime monitors and load balancers (CRL-116): the status line, no body."""
    return Response(status_code=200)


def create_app(
    cfg: CorelataConfig,
    config_path: Path,
    *,
    open_queue: QueueOpener = procrastinate_queue,
    coglossa_transport: httpx.AsyncBaseTransport | None = None,
    listener_connect: ListenerConnect = listen_connection,
) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        audit = start_audit_log(cfg)  # the access audit's sink (CRL-216); None when off
        try:
            async with _serving(app):
                yield
        finally:
            if audit is not None:
                audit.stop()

    @contextlib.asynccontextmanager
    async def _serving(app: FastAPI) -> AsyncIterator[None]:
        db = Database(database_url(cfg))
        stalled_after_s = cfg.worker.stalled_after_s
        feed = ProgressFeed(
            lambda run_id: service.run_progress(db, run_id, stalled_after_s=stalled_after_s),
            cfg.api.progress_poll_s,
        )
        parsers = ParsePool(cfg.api.parse_slots, cfg.api.parse_wait_s)
        # One LISTEN connection for the process; the feed polls until it connects (CRL-22).
        listener = asyncio.create_task(RunListener(listener_connect(db.url), feed).run())
        try:
            async with open_queue(db.url) as queue:
                # CRL-276: the site-wide TLS context (public CAs and tls.ca_file) for Coglossa
                # and the kick, built once: it reads every CA file
                site_tls = (
                    await asyncio.to_thread(ssl_context, cfg.tls.ca_file)
                    if cfg.worker.kick_url is not None or cfg.integrations.coglossa is not None
                    else None
                )
                # the hosted demo: each queued job also starts an on-demand worker (M19)
                kicker = build_kicker(cfg.worker, verify=site_tls)
                if kicker is not None:
                    queue = KickingQueue(queue, kicker)
                try:
                    app.state.ctx = ApiContext(
                        cfg=cfg,
                        config_path=config_path,
                        db=db,
                        storage=build_storage(cfg.storage),
                        prompts=PromptLibrary(cfg.prompts_dir),
                        queue=queue,
                        coglossa=(
                            CoglossaClient(
                                cfg.integrations.coglossa,
                                transport=coglossa_transport,
                                verify=site_tls,
                                # an import is an upload by another route (CRL-114)
                                max_bytes=min(
                                    MAX_EXPORT_BYTES, cfg.api.max_upload_mb * 1024 * 1024
                                ),
                            )
                            if cfg.integrations.coglossa is not None
                            else None
                        ),
                        renders=RenderCache(max_bytes=cfg.api.render_cache_mb * 1024 * 1024),
                        progress=feed,
                        packs=PackIndex(cfg.standards.packs_dir),
                        doctor=DoctorCache(),
                        parsers=parsers,
                    )
                except BaseException:
                    if kicker is not None:  # nothing else would close its HTTP client
                        await kicker.aclose()
                    raise
                try:
                    yield
                finally:
                    if kicker is not None:
                        await kicker.aclose()
        finally:
            try:
                await stop_listener(listener)
            finally:
                parsers.close()
                await feed.close()
                await db.dispose()

    app = FastAPI(
        title="Corelata",
        version=corelata.__version__,
        summary="Standards-enforced intelligence report production with a full trace.",
        lifespan=lifespan,
        openapi_url=None,  # served below, behind auth
        docs_url=None,  # Swagger UI loads its assets from a CDN: blank on an air-gapped site
        redoc_url=None,
    )
    install_error_handlers(app)
    if cfg.auth.proxy_secret_env is not None:
        # validate_config refused an unset variable; the middleware refuses an empty one anyway
        secret = os.environ.get(cfg.auth.proxy_secret_env, "")
        app.add_middleware(ProxySecretMiddleware, secret=secret)
    if cfg.audit.events:
        # outside the proxy-secret check, so a request it refuses is recorded too (CRL-216)
        routes = route_actions("/api", ROUTERS)
        app.add_middleware(AuditMiddleware, auth=cfg.auth, routes=routes)
    # added last, so outermost: a refused request's 401 carries the headers too
    app.add_middleware(SecurityHeadersMiddleware)
    app.include_router(health)
    protected = APIRouter(
        prefix="/api",
        # audit_route first: a request current_user refuses is recorded with its route (CRL-216)
        dependencies=[Depends(audit_route), Depends(current_user)],
        responses={
            401: {"model": ErrorBody, "description": "missing trusted header"},
            404: {"model": ErrorBody, "description": "not found"},
            409: {"model": ErrorBody, "description": "conflicts with the current data"},
            413: {"model": ErrorBody, "description": "upload too large"},
            422: {"description": "invalid request"},
            503: {"model": ErrorBody, "description": "the database or job queue is unavailable"},
        },
    )
    for router in [documents, *ROUTERS]:
        protected.include_router(router)
    app.include_router(protected)
    if cfg.api.web_dir is not None:
        mount_web(app, cfg.api.web_dir)
    return app
