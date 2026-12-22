"""FastAPI application factory, error envelope and static dashboard (API_SPECIFICATION.md §1, §3.4, §4.8).

The app is created with the effective :class:`~resmon.config.Config` and, when it shares a
process with the collector (``resmon run``), that collector's :class:`CollectorStatus`. In
``resmon serve`` mode there is no collector, and ``/health`` reports ``collector.state = stopped``
without raising an alarm.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import psutil
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from resmon import __version__
from resmon.alerts import AlertService, AlertTestLimiter
from resmon.api.auth import (
    CSRF_HEADER,
    AuthManager,
    request_mode,
    session_cookie,
)
from resmon.api.demo import DemoData
from resmon.api.metrics import router as metrics_router
from resmon.api.metrics import token_from_env
from resmon.api.multihost import INGEST_PATH
from resmon.api.multihost import router as multihost_router
from resmon.api.routes import ApiError, router
from resmon.collector.breakdowns import BreakdownMonitor
from resmon.collector.container import ContainerState
from resmon.collector.processes import ProcessMonitor
from resmon.collector.runner import CollectorStatus, host_facts
from resmon.config import Config
from resmon.hosts import HostRegistry
from resmon.thresholds import ThresholdManager

log = logging.getLogger("resmon.api")

STATIC_DIR = Path(__file__).parent / "static"


def error_response(
    status: int,
    code: str,
    message: str,
    details: Any = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """The single error envelope (§3.4): ``{"error": {"code", "message", "details"}}``."""
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message, "details": details}},
        headers=headers,
    )


def _volumes() -> list[dict[str, Any]]:
    volumes: list[dict[str, Any]] = []
    try:
        partitions = psutil.disk_partitions(all=False)
    except (OSError, psutil.Error):
        return volumes
    for part in partitions:
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except (OSError, psutil.Error):
            continue  # e.g. an empty card reader or optical drive
        volumes.append({
            "device": part.mountpoint,
            "fstype": part.fstype or None,
            "total_bytes": usage.total,
            "used_bytes": usage.used,
        })
    return volumes


def system_facts(config: Config) -> dict[str, Any]:
    """Static host facts captured once at startup (§4.2): no psutil work per request."""
    facts = host_facts()
    try:
        interfaces = sorted(psutil.net_if_addrs().keys())
    except (OSError, psutil.Error):
        interfaces = []
    return {
        "host": facts["host"],
        "platform": facts["platform"],
        "python_version": facts["python_version"],
        "psutil_version": facts["psutil_version"],
        "app_version": __version__,
        "boot_time_ms": int(psutil.boot_time() * 1000),
        "ui_refresh_ms": config.api.ui_refresh_ms,
        "interval_ms": config.collector.interval_ms,
        "cpu": {"logical": psutil.cpu_count(logical=True),
                "physical": psutil.cpu_count(logical=False)},
        "mem_total_bytes": psutil.virtual_memory().total,
        "swap_total_bytes": psutil.swap_memory().total,
        "volumes": _volumes(),
        "interfaces": interfaces,
        "monitored_disk_space_path": config.effective_disk_space_path,
    }


def create_app(
    config: Config | None = None,
    *,
    collector: CollectorStatus | None = None,
    processes: ProcessMonitor | None = None,
    static_dir: Path | str | None = None,
    auth: AuthManager | None = None,
    demo: DemoData | None = None,
    alerts: AlertService | None = None,
    alert_test_limiter: AlertTestLimiter | None = None,
    thresholds: ThresholdManager | None = None,
    metrics_token: str | None = None,
    breakdowns: BreakdownMonitor | None = None,
    container: ContainerState | None = None,
    hosts: HostRegistry | None = None,
) -> FastAPI:
    config = config or Config()
    auth = auth if auth is not None else AuthManager.from_env()
    alert_service = alerts if alerts is not None else AlertService(config)
    threshold_manager = thresholds if thresholds is not None else ThresholdManager(config)
    demo_enabled = bool(auth.enabled and config.api.public_demo == "sample")
    demo_obj = demo if demo is not None else (DemoData(config) if demo_enabled else None)
    docs = config.api.docs_enabled

    @asynccontextmanager
    async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
        # Lifespan replaces the shutdown event hook that Starlette 1.x removed.
        try:
            yield
        finally:
            if demo_obj is not None:
                demo_obj.cleanup()

    app = FastAPI(
        lifespan=_lifespan,
        title="resmon - Real-Time System Resource Monitoring",
        version=__version__,
        description="Read-only API of the resmon system resource monitor (contract v1).",
        docs_url="/api/docs" if docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.config = config
    app.state.collector = collector or CollectorStatus()
    app.state.started_monotonic = time.monotonic()
    app.state.processes = processes
    # Live per-volume / per-adapter snapshots (v2 Phase 5); None in serve mode.
    app.state.breakdowns = breakdowns
    app.state.auth = auth
    app.state.alerts = alert_service
    app.state.thresholds = threshold_manager
    app.state.alert_test_limiter = alert_test_limiter or AlertTestLimiter(
        clock=lambda: alert_service.now_ms() / 1000.0
    )
    app.state.demo_enabled = demo_enabled
    # Secret bearer token for /metrics (v2 Phase 4); None means no token is configured.
    app.state.metrics_token = metrics_token if metrics_token else token_from_env()
    app.state.demo = demo_obj
    app.state.system = {**system_facts(config), "processes_enabled": processes is not None}
    # v2 Phase 9: live, because a cgroup read failure can switch a metric back to the host view.
    app.state.container = container
    # v2 Phase 10: registered agent hosts, one database each; "local" is config.storage.path.
    app.state.hosts = hosts if hosts is not None else HostRegistry(config.server.hosts_dir,
                                                                   config.storage.path)
    app.state.host_pruned_at = {}

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status, exc.code, exc.message, exc.details, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"loc": [str(p) for p in err.get("loc", ())], "msg": err.get("msg")}
            for err in exc.errors()
        ]
        return error_response(422, "invalid_parameter", "request validation failed", details)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "not_found" if exc.status_code == 404 else "http_error"
        return error_response(exc.status_code, code, str(exc.detail))

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled API error")  # the traceback stays in the log, never the body
        return error_response(500, "internal_error", "internal server error")

    @app.middleware("http")
    async def _auth_gate(request: Request, call_next):  # type: ignore[no-untyped-def]
        """Reject guests before routes, and enforce CSRF for authenticated writes."""
        if not auth.enabled:
            return await call_next(request)
        path = request.url.path
        mode = request_mode(request)
        if path == "/api/v1" or path.startswith("/api/v1/"):
            if path in ("/api/v1/auth/session", "/api/v1/auth/login", "/api/v1/health",
                        INGEST_PATH):
                # /ingest authenticates agents with a host token in the route itself.
                return await call_next(request)
            if path.startswith("/api/v1/alerts") and mode != "owner":
                return error_response(401, "unauthorized", "login required")
            if mode == "locked":
                return error_response(401, "unauthorized", "login required")
            if mode == "demo" and request.method not in ("GET", "HEAD"):
                return error_response(401, "unauthorized", "login required to change data")
            if (
                mode == "owner"
                and request.method not in ("GET", "HEAD", "OPTIONS")
                and not auth.csrf_matches(session_cookie(request), request.headers.get(CSRF_HEADER))
            ):
                return error_response(403, "forbidden", "CSRF check failed")
            return await call_next(request)
        if (path == "/openapi.json" or path.startswith("/api/docs")) and mode != "owner":
            if path.startswith("/api/docs") and request.method in ("GET", "HEAD"):
                return RedirectResponse("/login?next=/api/docs", status_code=303)
            return error_response(401, "unauthorized", "login required")
        return await call_next(request)

    @app.middleware("http")
    async def _cache_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        if request.url.path.startswith("/static/vendor/"):
            response.headers["Cache-Control"] = "public, max-age=86400"
        else:
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    app.add_middleware(GZipMiddleware, minimum_size=500)
    app.include_router(router)
    app.include_router(multihost_router)
    app.include_router(metrics_router)

    assets = Path(static_dir) if static_dir else STATIC_DIR
    if assets.is_dir():
        app.mount("/static", StaticFiles(directory=str(assets)), name="static")

        @app.get("/", include_in_schema=False)
        def landing() -> FileResponse:
            return FileResponse(assets / "landing.html", media_type="text/html")

        @app.get("/dashboard", include_in_schema=False)
        def dashboard(request: Request):  # type: ignore[no-untyped-def]
            if request_mode(request) == "locked":
                return RedirectResponse("/login?next=/dashboard", status_code=302)
            return FileResponse(assets / "index.html", media_type="text/html")

        @app.get("/login", include_in_schema=False)
        def login_page(request: Request):  # type: ignore[no-untyped-def]
            if request_mode(request) in ("open", "owner"):
                return RedirectResponse("/dashboard", status_code=302)
            return FileResponse(assets / "login.html", media_type="text/html")

        @app.get("/docs", include_in_schema=False)
        def documentation() -> FileResponse:
            return FileResponse(assets / "docs.html", media_type="text/html")

    return app
