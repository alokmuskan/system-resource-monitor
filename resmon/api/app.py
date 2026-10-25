"""FastAPI application factory, static mount and error envelope (Phase 4).

Provides the ``FastAPI`` app instance, exception handlers for the error
envelope format, and the static mount of the dashboard assets. The seven
JSON endpoints live in ``resmon.api.routes`` and are included here.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.exceptions import HTTPException as FastAPIHTTPException
from fastapi.requests import Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from resmon.api.routes import router as api_router

# -------------------------------------------------------------------------
# Error envelope (API_SPECIFICATION.md §3.4)
# -------------------------------------------------------------------------

def error_envelope(
    detail: str,
    code: str = "error",
    status: int = 500,
) -> JSONResponse:
    """Return a JSON API error envelope.

    All API errors follow the same shape so that the dashboard UI can
    reliably parse them without trying to guess the structure.
    """
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "detail": detail}},
    )


# -------------------------------------------------------------------------
# Exception handlers
# -------------------------------------------------------------------------


async def _http_exception_handler(
    request: Request, exc: FastAPIHTTPException
) -> JSONResponse:
    return error_envelope(exc.detail, code="http_error", status=exc.status_code)


async def _request_validation_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    # FastAPI validation errors: turn into a generic envelope
    body = getattr(exc, "body", None)
    detail = str(exc) if body is None else "invalid request body"
    return error_envelope(detail, code="validation_error", status=422)


# -------------------------------------------------------------------------
# App factory
# -------------------------------------------------------------------------


def create_app(static_dir: str | None = None) -> FastAPI:
    """Create and configure the FastAPI application.

    Keyword arguments:
    - static_dir: path to the ``resmon/api/static/`` directory.
      If ``None``, the ``data/`` sibling of the project root is used
      (for development; the packaged wheel bundles its own static files).

    Returns:
        A configured ``FastAPI`` instance ready to be mounted by the
        resmon ``serve`` command (Phase 5) or run directly with
        ``uvicorn resmon.api.app:app``.
    """
    app = FastAPI(
        title="resmon — Real-Time System Resource Monitoring",
        version="0.1.0",
        description="API for the resmon system-resource-monitor project",
        # OpenAPI schema will be generated; /openapi.json must match
        # the contract in API_SPECIFICATION.md §1.
    )

    # Add global exception handlers
    app.add_exception_handler(FastAPIHTTPException, _http_exception_handler)
    app.add_exception_handler(
        Exception, _request_validation_exception_handler
    )

    # Include the API routes
    app.include_router(api_router)

    # Mount static assets (dashboard) if a directory is provided
    if static_dir and Path(static_dir).is_dir():
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
    else:
        # In development, try to mount relative to the project root
        project_static = Path(__file__).parent.parent / "api" / "static"
        if project_static.is_dir():
            app.mount(
                "/", StaticFiles(directory=str(project_static), html=True), name="static"
            )

    return app