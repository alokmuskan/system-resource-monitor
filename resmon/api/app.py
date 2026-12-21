"""FastAPI application factory, error envelope and static dashboard (API_SPECIFICATION.md §1, §3.4, §4.8).

The app is created with the effective :class:`~resmon.config.Config` and, when it shares a
process with the collector (``resmon run``), that collector's :class:`CollectorStatus`. In
``resmon serve`` mode there is no collector, and ``/health`` reports ``collector.state = stopped``
without raising an alarm.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

import psutil
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from resmon import __version__
from resmon.api.routes import ApiError, router
from resmon.collector.processes import ProcessMonitor
from resmon.collector.runner import CollectorStatus, host_facts
from resmon.config import Config

log = logging.getLogger("resmon.api")

STATIC_DIR = Path(__file__).parent / "static"


def error_response(status: int, code: str, message: str, details: Any = None) -> JSONResponse:
    """The single error envelope (§3.4): ``{"error": {"code", "message", "details"}}``."""
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message, "details": details}},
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
) -> FastAPI:
    config = config or Config()
    docs = config.api.docs_enabled
    app = FastAPI(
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
    app.state.system = {**system_facts(config), "processes_enabled": processes is not None}

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status, exc.code, exc.message, exc.details)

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
    async def _cache_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        if request.url.path.startswith("/static/vendor/"):
            response.headers["Cache-Control"] = "public, max-age=86400"
        else:
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    app.add_middleware(GZipMiddleware, minimum_size=500)
    app.include_router(router)

    assets = Path(static_dir) if static_dir else STATIC_DIR
    if assets.is_dir():
        app.mount("/static", StaticFiles(directory=str(assets)), name="static")

        @app.get("/", include_in_schema=False)
        def landing() -> FileResponse:
            return FileResponse(assets / "landing.html", media_type="text/html")

        @app.get("/dashboard", include_in_schema=False)
        def dashboard() -> FileResponse:
            return FileResponse(assets / "index.html", media_type="text/html")

        @app.get("/docs", include_in_schema=False)
        def documentation() -> FileResponse:
            return FileResponse(assets / "docs.html", media_type="text/html")

    return app
